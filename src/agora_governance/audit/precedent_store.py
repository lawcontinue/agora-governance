"""
Precedent Store - Append-only tamper-evident SHA-256 hash-chain precedent library (Layer 2).

Honest security boundary:
The local SHA-256 hash chain is **tamper-evident** (detects accidental corruption,
truncation, or single-line modification), NOT cryptographically immutable against
a malicious same-UID process that can rewrite the file and recompute every hash.

Version: v2.1
License: Apache-2.0
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

GENESIS_HASH = "0" * 64
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_REQUIRED_PRECEDENT_FIELDS = (
    "decision_id",
    "timestamp",
    "task_id",
    "description",
    "approved",
    "stage",
    "reasoning",
)


@dataclass
class Precedent:
    """Precedent data structure."""

    decision_id: str
    timestamp: str
    task_id: str
    description: str
    approved: bool
    stage: str
    reasoning: str
    local_reviews: Dict = field(default_factory=dict)
    global_votes: Optional[Dict] = None
    tmind_decision: Optional[Dict] = None
    precedent: bool = False
    precedent_weight: float = 0.0
    citation_count: int = 0
    tags: List[str] = field(default_factory=list)
    category: str = ""
    # Distinguishes 'executed' vs 'adversarial_reviewed' vs 'human_approved'.
    review_status: str = "executed"
    # Default to auto_observed so automated records are never misattributed as human_approved.
    source: str = "auto_observed"
    overruled: bool = False
    prev_hash: str = ""
    entry_hash: str = ""


def _canonical_json(payload: Dict) -> str:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _compute_entry_hash(payload: Dict) -> str:
    body = {k: v for k, v in payload.items() if k != "entry_hash"}
    return hashlib.sha256(_canonical_json(body).encode("utf-8")).hexdigest()


def _validate_finite_weight(weight: float) -> float:
    if isinstance(weight, bool) or not isinstance(weight, (int, float)) or not math.isfinite(weight):
        raise ValueError("weight must be a finite number")
    return float(max(0.0, min(float(weight), 5.0)))


def _tokenize(text: str) -> List[str]:
    text = text.lower()
    text = re.sub(r"[^\w\s]", " ", text)
    return text.split()


def _compute_tf(tokens: List[str]) -> Dict[str, float]:
    if not tokens:
        return {}
    counts: Dict[str, int] = {}
    for t in tokens:
        counts[t] = counts.get(t, 0) + 1
    total = len(tokens)
    return {t: c / total for t, c in counts.items()}


def _compute_idf(docs: List[List[str]]) -> Dict[str, float]:
    n = len(docs)
    if n == 0:
        return {}
    df: Dict[str, int] = {}
    for doc in docs:
        for t in set(doc):
            df[t] = df.get(t, 0) + 1
    return {t: math.log((n + 1) / (c + 1)) + 1 for t, c in df.items()}


def _tfidf_vector(tf: Dict[str, float], idf: Dict[str, float]) -> Dict[str, float]:
    return {t: tf.get(t, 0) * idf.get(t, 0) for t in idf}


def _cosine_sim(a: Dict[str, float], b: Dict[str, float]) -> float:
    common = set(a.keys()) & set(b.keys())
    if not common:
        return 0.0
    dot = sum(a[k] * b[k] for k in common)
    norm_a = math.sqrt(sum(v * v for v in a.values()))
    norm_b = math.sqrt(sum(v * v for v in b.values()))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


class PrecedentStore:
    """
    Append-only, SHA-256 hash-chained precedent storage with TF-IDF search.

    Every mutation (``add``, ``update_weight``, ``increment_citation``,
    ``mark_as_precedent``, ``overrule``) appends a chained JSONL event without
    rewriting existing lines. ``_load()`` verifies the hash chain before
    applying events, refusing to apply tampered or unverified tail entries.
    """

    def __init__(self, db_path: str = "precedents.jsonl"):
        self.db_path = db_path
        self.precedents: List[Precedent] = []
        self._by_id: Dict[str, Precedent] = {}
        self._idf: Dict[str, float] = {}
        self._doc_vectors: List[Dict[str, float]] = []
        self._last_hash: str = GENESIS_HASH
        self.load_error: Optional[str] = None

        db_dir = os.path.dirname(db_path)
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)

        self._load()

    def _ensure_chain_healthy_for_write(self) -> None:
        if self.load_error is not None:
            raise RuntimeError(f"Refusing to append to corrupted precedent chain: {self.load_error}")

    def _append_event(self, payload: Dict) -> str:
        """Append a single hash-chained JSONL event without rewriting history."""
        self._ensure_chain_healthy_for_write()
        entry = dict(payload)
        entry["prev_hash"] = self._last_hash
        entry["entry_hash"] = _compute_entry_hash(entry)
        with open(self.db_path, "a", encoding="utf-8") as f:
            f.write(_canonical_json(entry) + "\n")
        self._last_hash = entry["entry_hash"]
        return self._last_hash

    def _apply_record(self, data: Dict) -> None:
        event = data.get("event", "add_precedent")
        if event == "add_precedent":
            if any(k not in data for k in _REQUIRED_PRECEDENT_FIELDS):
                raise ValueError("add_precedent missing required fields")
            known_fields = set(Precedent.__dataclass_fields__.keys())
            clean = {k: v for k, v in data.items() if k in known_fields}
            did = clean["decision_id"]
            if did in self._by_id:
                raise ValueError(f"duplicate decision_id: {did!r}")
            p = Precedent(**clean)
            self.precedents.append(p)
            self._by_id[p.decision_id] = p
        elif event == "update_weight":
            p = self._by_id.get(data.get("decision_id", ""))
            if p is not None:
                p.precedent_weight = _validate_finite_weight(data["precedent_weight"])
        elif event == "increment_citation":
            p = self._by_id.get(data.get("decision_id", ""))
            if p is not None:
                p.citation_count = int(data["citation_count"])
                p.precedent_weight = _validate_finite_weight(data["precedent_weight"])
        elif event == "mark_as_precedent":
            p = self._by_id.get(data.get("decision_id", ""))
            if p is not None:
                p.precedent = True
                p.precedent_weight = _validate_finite_weight(data["precedent_weight"])
        elif event == "overrule":
            p = self._by_id.get(data.get("decision_id", ""))
            if p is not None:
                p.overruled = True

    def _load(self) -> None:
        if not os.path.exists(self.db_path):
            return
        expected_prev = GENESIS_HASH
        try:
            with open(self.db_path, "r", encoding="utf-8") as f:
                for line_no, raw in enumerate(f, start=1):
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        data = json.loads(line)
                    except json.JSONDecodeError as exc:
                        self.load_error = f"Line {line_no}: invalid JSON ({exc})"
                        break
                    if not isinstance(data, dict):
                        self.load_error = f"Line {line_no}: entry must be a JSON object"
                        break
                    prev_hash = data.get("prev_hash")
                    entry_hash = data.get("entry_hash")
                    if not isinstance(prev_hash, str) or not _HEX64_RE.match(prev_hash):
                        self.load_error = f"Line {line_no}: missing or invalid prev_hash"
                        break
                    if prev_hash != expected_prev:
                        self.load_error = f"Line {line_no}: prev_hash mismatch (chain broken)"
                        break
                    if not isinstance(entry_hash, str) or not _HEX64_RE.match(entry_hash):
                        self.load_error = f"Line {line_no}: missing or invalid entry_hash"
                        break
                    try:
                        recomputed = _compute_entry_hash(data)
                    except ValueError as exc:
                        self.load_error = f"Line {line_no}: non-canonical payload ({exc})"
                        break
                    if entry_hash != recomputed:
                        self.load_error = f"Line {line_no}: entry_hash mismatch (content tampered)"
                        break
                    try:
                        self._apply_record(data)
                    except (TypeError, ValueError, KeyError) as exc:
                        self.load_error = f"Line {line_no}: malformed event ({exc})"
                        break
                    expected_prev = entry_hash
        except (OSError, UnicodeDecodeError) as exc:
            self.load_error = f"Failed to read precedent store: {exc}"
        self._last_hash = expected_prev
        self._build_index()

    def verify_chain(self) -> Tuple[bool, Optional[str]]:
        """
        Verify the full append-only SHA-256 hash chain from disk.

        Returns:
            (True, None) if intact (or file does not exist yet), else
            (False, reason_string) describing the first broken entry.
        """
        if not os.path.exists(self.db_path):
            return True, None
        expected_prev = GENESIS_HASH
        try:
            with open(self.db_path, "r", encoding="utf-8") as f:
                for line_no, raw in enumerate(f, start=1):
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        data = json.loads(line)
                    except json.JSONDecodeError as exc:
                        return False, f"Line {line_no}: invalid JSON ({exc})"
                    if not isinstance(data, dict):
                        return False, f"Line {line_no}: entry must be a JSON object"
                    prev_hash = data.get("prev_hash")
                    entry_hash = data.get("entry_hash")
                    if not isinstance(prev_hash, str) or not _HEX64_RE.match(prev_hash):
                        return False, f"Line {line_no}: missing or invalid prev_hash"
                    if prev_hash != expected_prev:
                        return False, f"Line {line_no}: prev_hash mismatch (chain broken)"
                    if not isinstance(entry_hash, str) or not _HEX64_RE.match(entry_hash):
                        return False, f"Line {line_no}: missing or invalid entry_hash"
                    try:
                        recomputed = _compute_entry_hash(data)
                    except ValueError as exc:
                        return False, f"Line {line_no}: non-canonical payload ({exc})"
                    if entry_hash != recomputed:
                        return False, f"Line {line_no}: entry_hash mismatch (content tampered)"
                    expected_prev = entry_hash
        except (OSError, UnicodeDecodeError) as exc:
            return False, f"Failed to read precedent store: {exc}"
        return True, None

    def _build_index(self) -> None:
        if not self.precedents:
            self._idf = {}
            self._doc_vectors = []
            return

        docs = []
        for p in self.precedents:
            text = f"{p.reasoning} {' '.join(p.tags)} {p.description}"
            docs.append(_tokenize(text))

        if len(docs) < 2:
            self._idf = {}
            self._doc_vectors = []
            return

        self._idf = _compute_idf(docs)
        self._doc_vectors = [_tfidf_vector(_compute_tf(d), self._idf) for d in docs]

    def add(self, precedent: Precedent) -> str:
        """Append a precedent onto the hash chain and update the in-memory index."""
        if precedent.decision_id in self._by_id:
            raise ValueError(f"Duplicate decision_id: {precedent.decision_id!r}")
        payload = asdict(precedent)
        payload["event"] = "add_precedent"
        payload.pop("prev_hash", None)
        payload.pop("entry_hash", None)

        prev_hash = self._last_hash
        entry_hash = self._append_event(payload)
        precedent.prev_hash = prev_hash
        precedent.entry_hash = entry_hash

        self.precedents.append(precedent)
        self._by_id[precedent.decision_id] = precedent
        self._build_index()
        return entry_hash

    def find_conflicts(self, category: str) -> List[Precedent]:
        """
        Return active (non-overruled) precedents in ``category`` when both
        approved=True and approved=False exist, signaling mandatory escalation.
        """
        active = [p for p in self._by_id.values() if p.category == category and not p.overruled]
        outcomes = {bool(p.approved) for p in active}
        if len(outcomes) > 1:
            return active
        return []

    def search(
        self,
        query: str,
        threshold: float = 0.3,
        top_k: int = 10,
        *,
        include_overruled: bool = False,
    ) -> List[Dict]:
        if not self.precedents:
            return []

        query_tokens = _tokenize(query)

        if not self._idf:
            results = []
            query_lower = query.lower()
            for p in self.precedents:
                if p.overruled and not include_overruled:
                    continue
                text = f"{p.reasoning} {' '.join(p.tags)} {p.description}".lower()
                if query_lower in text or any(t in text for t in query_tokens):
                    results.append(
                        {
                            "precedent": p,
                            "similarity": 0.5,
                            "weight": p.precedent_weight,
                        }
                    )
            results.sort(key=lambda x: x["weight"], reverse=True)
            return results[:top_k]

        query_tf = _compute_tf(query_tokens)
        query_vec = _tfidf_vector(query_tf, self._idf)

        results = []
        for idx, doc_vec in enumerate(self._doc_vectors):
            p = self.precedents[idx]
            if p.overruled and not include_overruled:
                continue
            sim = _cosine_sim(query_vec, doc_vec)
            if sim >= threshold:
                results.append(
                    {
                        "precedent": p,
                        "similarity": float(sim),
                        "weight": p.precedent_weight,
                    }
                )

        results.sort(key=lambda x: (x["similarity"], x["weight"]), reverse=True)
        return results[:top_k]

    def get_by_id(self, decision_id: str) -> Optional[Precedent]:
        return self._by_id.get(decision_id)

    def update_weight(self, decision_id: str, weight: float) -> bool:
        self._ensure_chain_healthy_for_write()
        p = self.get_by_id(decision_id)
        if not p:
            return False
        clamped = _validate_finite_weight(weight)
        self._append_event(
            {
                "event": "update_weight",
                "decision_id": decision_id,
                "precedent_weight": clamped,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )
        p.precedent_weight = clamped
        return True

    def increment_citation(self, decision_id: str) -> bool:
        p = self.get_by_id(decision_id)
        if not p:
            return False
        next_count = p.citation_count + 1
        old_count = p.citation_count
        p.citation_count = next_count
        next_weight = _validate_finite_weight(_calculate_weight(p))
        try:
            self._append_event(
                {
                    "event": "increment_citation",
                    "decision_id": decision_id,
                    "citation_count": next_count,
                    "precedent_weight": next_weight,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
            )
        except Exception:
            p.citation_count = old_count
            raise
        p.precedent_weight = next_weight
        return True

    def mark_as_precedent(self, decision_id: str, weight: float = 1.0) -> bool:
        p = self.get_by_id(decision_id)
        if not p:
            return False
        clamped = _validate_finite_weight(weight)
        self._append_event(
            {
                "event": "mark_as_precedent",
                "decision_id": decision_id,
                "precedent_weight": clamped,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )
        p.precedent = True
        p.precedent_weight = clamped
        return True

    def overrule(self, decision_id: str, reason: str = "") -> bool:
        p = self.get_by_id(decision_id)
        if not p:
            return False
        self._append_event(
            {
                "event": "overrule",
                "decision_id": decision_id,
                "reason": reason,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )
        p.overruled = True
        return True

    def get_stats(self) -> Dict:
        total = len(self.precedents)
        marked = sum(1 for p in self.precedents if p.precedent)
        overruled = sum(1 for p in self.precedents if p.overruled)
        avg_w = sum(p.precedent_weight for p in self.precedents) / total if total else 0
        intact, _ = self.verify_chain()
        return {
            "total_precedents": total,
            "marked_precedents": marked,
            "overruled_precedents": overruled,
            "avg_weight": round(avg_w, 2),
            "chain_intact": intact,
            "load_error": self.load_error,
            "writable": self.load_error is None,
        }


def _calculate_weight(precedent: Precedent) -> float:
    """Calculate precedent weight (0-5)."""
    if precedent.precedent:
        return float(precedent.precedent_weight)

    base = 1.0
    citation_bonus = precedent.citation_count * 0.5

    try:
        decision_time = datetime.fromisoformat(precedent.timestamp)
        now = datetime.now(decision_time.tzinfo) if decision_time.tzinfo else datetime.now()
        age_months = (now - decision_time).days / 30
        age_decay = min(age_months * 0.1, 2.0)
    except (ValueError, TypeError):
        age_decay = 0

    outcome_modifier = 1
    if precedent.global_votes:
        approve_count = sum(
            1
            for v in precedent.global_votes.values()
            if isinstance(v, dict) and v.get("vote") == "approve"
        )
        outcome_modifier = 2 if approve_count >= 2 else 0

    return max(0, min(base + citation_bonus - age_decay + outcome_modifier, 5))
