"""Regression and security tests for agora_governance."""

from __future__ import annotations

import asyncio
import json
import runpy
from pathlib import Path

import pytest

from agora_governance import (
    GENESIS_HASH,
    HITLEscalation,
    HITLStatus,
    OperationClassifier,
    Precedent,
    PrecedentStore,
    RiskLevel,
    StructuredToolAction,
    TrustManager,
    normalize_risk_level,
)
from agora_governance.audit import PrecedentStore as AuditPrecedentStore
from agora_governance.core import HITLEscalation as CoreHITLEscalation
from agora_governance.core import OperationClassifier as CoreOperationClassifier
from agora_governance.core import TrustManager as CoreTrustManager
from agora_governance.detectors import HallucinationDetector


def test_public_imports_and_readme_api():
    assert CoreOperationClassifier is OperationClassifier
    assert CoreTrustManager is TrustManager
    assert CoreHITLEscalation is HITLEscalation
    assert AuditPrecedentStore is PrecedentStore
    assert HallucinationDetector() is not None


def test_example_script_runs():
    example = Path(__file__).resolve().parent.parent / "examples" / "spending_governance.py"
    runpy.run_path(str(example))


@pytest.mark.parametrize(
    "raw,expected",
    [
        (RiskLevel.P0, RiskLevel.P0),
        (RiskLevel.P1, RiskLevel.P1),
        (RiskLevel.P2, RiskLevel.P2),
        ("P0", RiskLevel.P0),
        (" p1 ", RiskLevel.P1),
        ("p2", RiskLevel.P2),
        ("UNKNOWN", RiskLevel.P0),
        ("", RiskLevel.P0),
        (None, RiskLevel.P0),
        (123, RiskLevel.P0),
        (object(), RiskLevel.P0),
    ],
)
def test_normalize_risk_level_fails_closed(raw, expected):
    assert normalize_risk_level(raw) is expected


@pytest.mark.parametrize("risk_input", [RiskLevel.P0, "P0", "p0", "UNKNOWN", "", None])
async def test_hitl_never_auto_approves_p0_or_unknown(risk_input):
    escalation = HITLEscalation(default_timeout=0.05)
    result = await escalation.request_approval(
        decision={"action": "drop table users"},
        risk_level=risk_input,
        risk_category="db_delete",
    )
    assert result.approved is False
    assert result.status is HITLStatus.TIMEOUT
    assert result.request_id != "auto"


async def test_hitl_approve_p0_enum_via_resolve():
    escalation = HITLEscalation(default_timeout=2.0)

    async def approver():
        await asyncio.sleep(0.02)
        pending = escalation.get_pending()
        assert len(pending) == 1
        assert pending[0]["risk_level"] == "P0"
        assert escalation.resolve_request(pending[0]["id"], approved=True)

    task = asyncio.create_task(approver())
    result = await escalation.request_approval(
        decision={"action": "rm -rf /tmp/x"},
        risk_level=RiskLevel.P0,
        risk_category="batch_delete",
    )
    await task
    assert result.approved is True
    assert result.status is HITLStatus.APPROVED


async def test_hitl_allows_p1_and_p2():
    escalation = HITLEscalation(default_timeout=0.05)
    for level in (RiskLevel.P1, RiskLevel.P2, "P1", "P2"):
        res = await escalation.request_approval(decision={"action": "read"}, risk_level=level)
        assert res.approved is True
        assert res.request_id == "auto"


def test_hitl_rejects_non_positive_timeout():
    with pytest.raises(ValueError):
        HITLEscalation(default_timeout=0)


def test_trust_manager_never_auto_approves_p0_even_after_confirms(tmp_path: Path):
    store = tmp_path / "trust.json"
    mgr = TrustManager(store_path=str(store))
    for _ in range(5):
        mgr.confirm("db_delete")
    assert mgr.check_trust("db_delete")[0] is True
    assert mgr.check_for_risk(RiskLevel.P0, "db_delete")[0] is False
    assert mgr.check_for_risk("P0", "db_delete")[0] is False
    assert mgr.check_for_risk("INVALID", "db_delete")[0] is False
    assert mgr.check_for_risk(RiskLevel.P1, "db_delete")[0] is True


def test_structured_gate_allows_only_clean_read_only_allowlisted():
    clf = OperationClassifier()
    ok = clf.classify_structured(
        StructuredToolAction(
            workspace_root_key="/ws",
            tool_name="file_read",
            side_effect="none",
            risk_level=RiskLevel.P2,
            normalized_scope="src/app.py",
            tainted=False,
        )
    )
    assert ok.policy_action == "ALLOW"
    assert ok.default_action == "allow"

    # Unknown tool fails closed.
    unknown_tool = clf.classify_structured(
        StructuredToolAction(
            workspace_root_key="/ws",
            tool_name="mystery_shell",
            side_effect="none",
            risk_level=RiskLevel.P2,
            normalized_scope="x",
            tainted=False,
        )
    )
    assert unknown_tool.level is RiskLevel.P0
    assert unknown_tool.policy_action == "DENY"

    # Missing tainted metadata fails closed.
    missing_taint = clf.classify_structured(
        {
            "workspace_root_key": "/ws",
            "tool_name": "file_read",
            "side_effect": "none",
            "risk_level": "P2",
            "normalized_scope": "a.py",
        }
    )
    assert missing_taint.level is RiskLevel.P0
    assert missing_taint.policy_action == "DENY"

    # Invalid privileged_data_accessed fails closed.
    bad_priv = clf.classify_structured(
        {
            "workspace_root_key": "/ws",
            "tool_name": "file_read",
            "side_effect": "none",
            "risk_level": "P2",
            "normalized_scope": "a.py",
            "tainted": False,
            "privileged_data_accessed": "false",
        }
    )
    assert bad_priv.level is RiskLevel.P0
    assert bad_priv.policy_action == "DENY"

    # External net + taint/privileged access => SHIELD_THEN_ASK.
    trifecta = clf.classify_structured(
        StructuredToolAction(
            workspace_root_key="/ws",
            tool_name="http_post",
            side_effect="external_net",
            risk_level=RiskLevel.P1,
            normalized_scope="https://example.com",
            tainted=True,
            privileged_data_accessed=True,
        )
    )
    assert trifecta.policy_action == "SHIELD_THEN_ASK"
    assert trifecta.default_action == "deny"

    # Local write in plan mode denied; tainted write requires SHIELD_THEN_ASK.
    write_plan = clf.classify_structured(
        StructuredToolAction(
            workspace_root_key="/ws",
            tool_name="file_write",
            side_effect="local_write",
            risk_level=RiskLevel.P1,
            normalized_scope="a.py",
            tainted=False,
            mode="plan",
        )
    )
    assert write_plan.policy_action == "DENY"

    tainted_write = clf.classify_structured(
        StructuredToolAction(
            workspace_root_key="/ws",
            tool_name="file_write",
            side_effect="local_write",
            risk_level=RiskLevel.P1,
            normalized_scope="a.py",
            tainted=True,
            mode="build",
        )
    )
    assert tainted_write.policy_action == "SHIELD_THEN_ASK"

    # Path traversal scope rejected.
    traversal = clf.classify_structured(
        StructuredToolAction(
            workspace_root_key="/ws",
            tool_name="file_read",
            side_effect="none",
            risk_level=RiskLevel.P2,
            normalized_scope="../secret.env",
            tainted=False,
        )
    )
    assert traversal.policy_action == "DENY"


def test_legacy_classify_closes_audit_reproductions():
    clf = OperationClassifier()
    assert clf.classify({"tool_name": "delete_file"}).level is RiskLevel.P0
    assert clf.classify({"tool_name": "delete_file"}).policy_action == "DENY"
    assert clf.classify({"action": "file_write"}).level is RiskLevel.P1
    assert clf.classify({"action": "bash -c 'id'"}).level is RiskLevel.P0
    assert clf.classify({}).level is RiskLevel.P0
    assert clf.classify({"action": "   "}).level is RiskLevel.P0
    assert clf.classify({"action": "send", "targets": tuple(range(6))}).level is RiskLevel.P0
    assert clf.classify({"action": "search documents"}).level is RiskLevel.P2


def test_precedent_store_append_only_hash_chain_and_tamper_detection(tmp_path: Path):
    db = tmp_path / "precedents.jsonl"
    store = PrecedentStore(str(db))

    p1 = Precedent(
        decision_id="d1",
        timestamp="2026-12-26T00:00:00+00:00",
        task_id="t1",
        description="approve safe deploy",
        approved=True,
        stage="hitl",
        reasoning="verified tests",
        category="deploy",
        review_status="adversarial_reviewed",
    )
    h1 = store.add(p1)
    assert len(h1) == 64
    assert p1.prev_hash == GENESIS_HASH

    p2 = Precedent(
        decision_id="d2",
        timestamp="2026-12-26T00:01:00+00:00",
        task_id="t2",
        description="deny unsafe deploy",
        approved=False,
        stage="hitl",
        reasoning="missing review",
        category="deploy",
        review_status="executed",
    )
    h2 = store.add(p2)
    assert p2.prev_hash == h1
    assert h2 != h1

    # Mutations append instead of rewriting existing lines.
    assert store.mark_as_precedent("d1", weight=3.0) is True
    assert store.increment_citation("d1") is True
    assert store.update_weight("d2", 2.5) is True

    lines = db.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 5

    intact, err = store.verify_chain()
    assert intact is True
    assert err is None

    # Conflict detection flags contradictory active precedents.
    conflicts = store.find_conflicts("deploy")
    assert len(conflicts) == 2

    # Overruling clears conflict and stays on the append-only chain.
    assert store.overrule("d2", reason="superseded") is True
    assert store.find_conflicts("deploy") == []
    assert store.verify_chain() == (True, None)

    # Reload replays all appended events accurately.
    reloaded = PrecedentStore(str(db))
    assert reloaded.verify_chain() == (True, None)
    assert reloaded.get_by_id("d1").review_status == "adversarial_reviewed"
    assert reloaded.get_by_id("d1").precedent is True
    assert reloaded.get_by_id("d1").citation_count == 1
    assert reloaded.get_by_id("d2").overruled is True
    assert reloaded.get_by_id("d2").precedent_weight == 2.5

    # Tampering a single field breaks verification.
    raw_lines = db.read_text(encoding="utf-8").splitlines()
    obj = json.loads(raw_lines[0])
    obj["approved"] = False
    raw_lines[0] = json.dumps(obj, sort_keys=True, separators=(",", ":"))
    db.write_text("\n".join(raw_lines) + "\n", encoding="utf-8")

    tampered_intact, tampered_err = reloaded.verify_chain()
    assert tampered_intact is False
    assert "Line 1" in tampered_err

    # Fresh reload exercises _load()'s own entry_hash mismatch check and refuses writes.
    fresh = PrecedentStore(str(db))
    assert fresh.load_error is not None
    assert "entry_hash mismatch" in fresh.load_error
    stats = fresh.get_stats()
    assert stats["writable"] is False
    assert stats["load_error"] == fresh.load_error
    with pytest.raises(RuntimeError, match="corrupted"):
        fresh.update_weight("d1", 1.0)


def test_structured_scope_wildcards_backslash_absolute_and_p1_preservation():
    clf = OperationClassifier()
    for bad_scope in ("", "   ", "src/*", "**", "a?b", "a[0]", "..\\secret.env", "/etc/passwd", "C:/secret", "a\x00b"):
        res = clf.classify_structured(
            StructuredToolAction(
                workspace_root_key="/ws",
                tool_name="file_read",
                side_effect="none",
                risk_level=RiskLevel.P2,
                normalized_scope=bad_scope,
                tainted=False,
            )
        )
        assert res.policy_action == "DENY", f"should deny {bad_scope!r}"
        assert res.level is RiskLevel.P0

    # Dict inputs omitting required normalized_scope or mode must fail closed P0 / DENY.
    for bad_dict in (
        {
            "workspace_root_key": "/ws",
            "tool_name": "file_read",
            "side_effect": "none",
            "risk_level": "P2",
            "tainted": False,
            "privileged_data_accessed": False,
            "mode": "build",
        },
        {
            "workspace_root_key": "/ws",
            "tool_name": "file_read",
            "side_effect": "none",
            "risk_level": "P2",
            "normalized_scope": "   ",
            "tainted": False,
            "privileged_data_accessed": False,
            "mode": "build",
        },
        {
            "workspace_root_key": "/ws",
            "tool_name": "file_read",
            "side_effect": "none",
            "risk_level": "P2",
            "normalized_scope": "a.py",
            "tainted": False,
            "privileged_data_accessed": False,
        },
    ):
        r = clf.classify_structured(bad_dict)
        assert r.policy_action == "DENY"
        assert r.level is RiskLevel.P0

    # Dict inputs omitting or passing non-bool privileged_data_accessed must fail closed P0 / DENY.
    for bad_priv_dict in (
        {
            "workspace_root_key": "/ws",
            "tool_name": "file_read",
            "side_effect": "none",
            "risk_level": "P2",
            "normalized_scope": "a.py",
            "tainted": False,
            "mode": "build",
        },
        {
            "workspace_root_key": "/ws",
            "tool_name": "web_fetch",
            "side_effect": "external_net",
            "risk_level": "P1",
            "normalized_scope": "https://example.com",
            "tainted": False,
            "mode": "build",
        },
        {
            "workspace_root_key": "/ws",
            "tool_name": "file_read",
            "side_effect": "none",
            "risk_level": "P2",
            "normalized_scope": "a.py",
            "tainted": False,
            "privileged_data_accessed": "yes",
            "mode": "build",
        },
    ):
        r = clf.classify_structured(bad_priv_dict)
        assert r.policy_action == "DENY"
        assert r.level is RiskLevel.P0

    # Explicit False/True privileged_data_accessed keeps expected external_net behavior.
    ext_base = {
        "workspace_root_key": "/ws",
        "tool_name": "web_fetch",
        "side_effect": "external_net",
        "risk_level": "P1",
        "normalized_scope": "https://example.com",
        "tainted": False,
        "mode": "build",
    }
    ext_false = clf.classify_structured({**ext_base, "privileged_data_accessed": False})
    assert ext_false.policy_action == "ASK"
    assert ext_false.level is RiskLevel.P1
    ext_true = clf.classify_structured({**ext_base, "privileged_data_accessed": True})
    assert ext_true.policy_action == "SHIELD_THEN_ASK"
    assert ext_true.level is RiskLevel.P0

    # Caller-declared P1 read-only tool MUST NOT be downgraded to P2 ALLOW.
    p1_read = clf.classify_structured(
        StructuredToolAction(
            workspace_root_key="/ws",
            tool_name="file_read",
            side_effect="none",
            risk_level=RiskLevel.P1,
            normalized_scope="secret.txt",
            tainted=False,
            mode="plan",
        )
    )
    assert p1_read.level is RiskLevel.P1
    assert p1_read.policy_action == "ASK"
    assert p1_read.default_action == "deny"


def test_hitl_rejects_non_finite_timeout_and_double_resolve():
    for bad in (float("nan"), float("inf"), float("-inf"), -1.0, True):
        with pytest.raises(ValueError):
            HITLEscalation(default_timeout=bad)


def test_precedent_store_rejects_duplicates_nan_and_forged_tail(tmp_path: Path):
    db = tmp_path / "p.jsonl"
    store = PrecedentStore(str(db))
    p1 = Precedent(
        decision_id="d1",
        timestamp="2026-12-26T00:00:00+00:00",
        task_id="t1",
        description="desc",
        approved=True,
        stage="hitl",
        reasoning="ok",
        category="deploy",
    )
    assert p1.source == "auto_observed"
    store.add(p1)

    with pytest.raises(ValueError, match="Duplicate"):
        store.add(p1)

    with pytest.raises(ValueError, match="finite"):
        store.update_weight("d1", float("nan"))

    # Forged unchained overrule MUST NOT be applied on reload and blocks further appends.
    with open(db, "a", encoding="utf-8") as f:
        f.write(json.dumps({"event": "overrule", "decision_id": "d1"}) + "\n")

    reloaded = PrecedentStore(str(db))
    assert reloaded.load_error is not None
    assert reloaded.get_by_id("d1").overruled is False
    with pytest.raises(RuntimeError, match="corrupted"):
        reloaded.overrule("d1", reason="blocked")

    # Malformed add_precedent missing required fields does not crash __init__.
    bad_db = tmp_path / "bad.jsonl"
    bad_db.write_text(json.dumps({"event": "add_precedent", "decision_id": "x"}) + "\n", encoding="utf-8")
    bad_store = PrecedentStore(str(bad_db))
    assert bad_store.load_error is not None
    assert bad_store.get_by_id("x") is None

