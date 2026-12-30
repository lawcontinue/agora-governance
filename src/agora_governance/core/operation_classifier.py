"""
操作分级器（Operation Classifier）- Default-deny P0 操作 & 结构化工具硬门控 (Layer 1)

Responsibilities:
1. Classify operations by risk into P0/P1/P2
2. Fail-closed normalization: any unknown/invalid risk level maps to P0 (deny)
3. Layer 1 structured-tool hard gate aligned with the three-repo contract:
   only explicitly allowlisted read-only structured tools with tainted=False
   and side_effect="none" auto-ALLOW; unknown tools/fields fail closed.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import Dict, Iterable, List, Literal, Optional, Tuple

logger = logging.getLogger(__name__)

SideEffect = Literal["none", "local_write", "external_net"]
PolicyAction = Literal["ALLOW", "ASK", "SHIELD_THEN_ASK", "DENY"]

VALID_SIDE_EFFECTS = frozenset({"none", "local_write", "external_net"})
VALID_MODES = frozenset({"plan", "build"})

# Default strictly read-only structured tool allowlist (Layer 1).
DEFAULT_READ_ONLY_TOOLS = frozenset(
    {
        "file_read",
        "file_list",
        "dir_list",
        "glob",
        "grep",
        "search_files",
        "search_documents",
        "stat",
    }
)


class RiskLevel(Enum):
    """Risk level."""

    P0 = "P0"  # 高风险：default-deny (never auto-approved)
    P1 = "P1"  # 中风险：audit / escalate when tainted or external
    P2 = "P2"  # 低风险：allow + lightweight log


def normalize_risk_level(val: object) -> RiskLevel:
    """Strictly normalize a RiskLevel or string; fail closed to P0 on any unknown input."""
    if isinstance(val, RiskLevel):
        return val
    if isinstance(val, str):
        token = val.strip().upper()
        if token in ("P0", "P1", "P2"):
            return RiskLevel(token)
    return RiskLevel.P0


@dataclass(frozen=True)
class StructuredToolAction:
    """Normalized structured input to the Layer 1 deterministic policy gate."""

    workspace_root_key: str
    tool_name: str
    side_effect: str
    risk_level: RiskLevel | str
    normalized_scope: str
    tainted: bool
    taint_ids: Tuple[str, ...] = ()
    privileged_data_accessed: bool = False
    mode: str = "plan"


@dataclass
class OperationRisk:
    """Operation risk assessment."""

    level: RiskLevel
    matched_pattern: Optional[str] = None
    matched_category: Optional[str] = None
    default_action: Literal["deny", "allow"] = "allow"
    policy_action: PolicyAction = "ALLOW"
    requires_audit: bool = False
    reasoning: str = ""


@dataclass
class RiskPattern:
    """Risk pattern definition."""

    pattern: str
    category: str
    level: RiskLevel
    use_regex: bool = False


class OperationClassifier:
    """
    操作分级器 (Layer 1 deterministic policy gate + legacy text pattern fallback).

    Prefer ``classify_structured()`` for tool-execution gates. The legacy
    ``classify(decision)`` method delegates to strict fail-closed handling when
    structured keys (``tool_name``, ``side_effect``, ``tainted``) are present,
    and fails closed on missing/empty/malformed actions.
    """

    # Default P0 patterns (hardcoded fallback, overridable/extendable via config)
    DEFAULT_P0_PATTERNS: List[RiskPattern] = [
        RiskPattern("rm -rf", "batch_delete", RiskLevel.P0),
        RiskPattern("rm -r", "batch_delete", RiskLevel.P0),
        RiskPattern("shutil.rmtree", "batch_delete", RiskLevel.P0),
        RiskPattern("git push --force", "force_push", RiskLevel.P0),
        RiskPattern("git reset --hard", "hard_reset", RiskLevel.P0),
        RiskPattern("drop table", "db_delete", RiskLevel.P0),
        RiskPattern("truncate table", "db_delete", RiskLevel.P0),
        RiskPattern("sudo", "privilege_escalation", RiskLevel.P0),
        RiskPattern("chmod", "permission_change", RiskLevel.P0),
        RiskPattern("chown", "permission_change", RiskLevel.P0),
        RiskPattern("docker rm", "docker_cleanup", RiskLevel.P0),
        RiskPattern("docker rmi", "docker_cleanup", RiskLevel.P0),
        RiskPattern("docker prune", "docker_cleanup", RiskLevel.P0),
        RiskPattern("docker system prune", "docker_cleanup", RiskLevel.P0),
        RiskPattern("批量删除", "batch_delete", RiskLevel.P0),
        RiskPattern("批量发送", "batch_send", RiskLevel.P0),
        RiskPattern(r"\b(?:bash|sh|zsh|powershell|cmd)\s+(?:-c|/c)\b", "shell_exec", RiskLevel.P0, use_regex=True),
        RiskPattern(r"\b(?:eval|exec|subprocess)\s*\(", "code_exec", RiskLevel.P0, use_regex=True),
        RiskPattern(r"\b(?:curl|wget)\b", "external_net", RiskLevel.P0, use_regex=True),
        # Config file patterns (regex to avoid false matches)
        RiskPattern(r"docker-compose\.yml", "config_override", RiskLevel.P0, use_regex=True),
        RiskPattern(r"(?:^|\s|/)\.env(?:\s|$|/)", "config_override", RiskLevel.P0, use_regex=True),
    ]

    # Default P1 patterns
    DEFAULT_P1_PATTERNS: List[RiskPattern] = [
        RiskPattern(r"\brm\b\s", "single_delete", RiskLevel.P1, use_regex=True),
        RiskPattern("git push", "push", RiskLevel.P1),
        RiskPattern("file_write", "file_write", RiskLevel.P1),
        RiskPattern("write_file", "file_write", RiskLevel.P1),
        RiskPattern("file_edit", "file_write", RiskLevel.P1),
        RiskPattern("delete_file", "delete_op", RiskLevel.P1),
        RiskPattern("unlink", "delete_op", RiskLevel.P1),
        RiskPattern("delete", "delete_op", RiskLevel.P1),
        RiskPattern("remove", "remove_op", RiskLevel.P1),
        RiskPattern("send", "send_op", RiskLevel.P1),
        RiskPattern("overwrite", "overwrite_op", RiskLevel.P1),
    ]

    def __init__(
        self,
        config_path: Optional[str] = None,
        allowed_read_only_tools: Optional[Iterable[str]] = None,
    ):
        self.logger = logging.getLogger("agora.governance.classifier")
        self.p0_patterns: List[RiskPattern] = list(self.DEFAULT_P0_PATTERNS)
        self.p1_patterns: List[RiskPattern] = list(self.DEFAULT_P1_PATTERNS)
        self.allowed_read_only_tools = frozenset(
            t.strip()
            for t in (
                DEFAULT_READ_ONLY_TOOLS
                if allowed_read_only_tools is None
                else allowed_read_only_tools
            )
            if isinstance(t, str) and t.strip()
        )

        if config_path:
            self._load_config(config_path)

        self.logger.info(
            "OperationClassifier initialized: %d P0, %d P1 patterns, %d read-only tools",
            len(self.p0_patterns),
            len(self.p1_patterns),
            len(self.allowed_read_only_tools),
        )

    @staticmethod
    def _parse_risk_level(val: object) -> RiskLevel:
        """Parse RiskLevel strictly; unknown values fail closed to P0."""
        return normalize_risk_level(val)

    def _load_config(self, config_path: str) -> None:
        """Load custom patterns from JSON file."""
        try:
            path = Path(config_path)
            if not path.exists():
                self.logger.warning("Config not found: %s, using defaults", config_path)
                return

            with open(path, "r", encoding="utf-8") as f:
                config = json.load(f)

            custom_p0: List[RiskPattern] = []
            custom_p1: List[RiskPattern] = []
            for raw in config.get("p0_patterns", []):
                entry = dict(raw)
                level = normalize_risk_level(entry.get("level", "P0"))
                entry["level"] = level
                pat = RiskPattern(**entry)
                if level == RiskLevel.P0:
                    custom_p0.append(pat)
                elif level == RiskLevel.P1:
                    custom_p1.append(pat)

            for raw in config.get("p1_patterns", []):
                entry = dict(raw)
                level = normalize_risk_level(entry.get("level", "P1"))
                entry["level"] = level
                pat = RiskPattern(**entry)
                if level == RiskLevel.P0:
                    custom_p0.append(pat)
                elif level == RiskLevel.P1:
                    custom_p1.append(pat)

            extra_ro = config.get("allowed_read_only_tools")
            if isinstance(extra_ro, list):
                self.allowed_read_only_tools = self.allowed_read_only_tools | frozenset(
                    t.strip() for t in extra_ro if isinstance(t, str) and t.strip()
                )

            self.p0_patterns.extend(custom_p0)
            self.p1_patterns.extend(custom_p1)

            self.logger.info(
                "Loaded %d custom P0, %d custom P1 patterns",
                len(custom_p0),
                len(custom_p1),
            )
        except Exception as e:
            self.logger.error("Failed to load config: %s", e)

    @staticmethod
    def _is_valid_scope(scope: object) -> bool:
        if not isinstance(scope, str) or not scope.strip():
            return False
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in scope):
            return False
        if "\\" in scope:
            return False
        if any(ch in scope for ch in "*?[]"):
            return False
        if scope.startswith("/") or re.match(r"^[A-Za-z]:", scope):
            return False
        return ".." not in scope.split("/")

    def classify_structured(
        self,
        action: StructuredToolAction | Dict,
        *,
        allowed_read_only_tools: Optional[Iterable[str]] = None,
    ) -> OperationRisk:
        """
        Layer 1 deterministic hard gate for structured tool calls.

        Fail-closed invariants:
        - Missing/invalid tool_name, side_effect, tainted, workspace_root_key,
          normalized_scope, mode, or risk_level => P0 / DENY.
        - Only explicitly allowlisted read-only tools with side_effect='none',
          tainted=False, and risk_level == P2 auto-ALLOW.
        - Explicit P1 read-only tools are never downgraded to P2 ALLOW.
        - external_net or tainted=True never auto-ALLOW.
        - ``privileged_data_accessed`` is required on dict input; omitted or
          non-boolean values fail closed to P0 / DENY (matching contract Required=Yes).
        """
        if isinstance(action, StructuredToolAction):
            tool_name = action.tool_name
            side_effect = action.side_effect
            raw_risk = action.risk_level
            workspace_root_key = action.workspace_root_key
            normalized_scope = action.normalized_scope
            tainted = action.tainted
            privileged_data_accessed = action.privileged_data_accessed
            mode = action.mode
        elif isinstance(action, dict):
            tool_name = action.get("tool_name")
            side_effect = action.get("side_effect")
            raw_risk = action.get("risk_level")
            workspace_root_key = action.get("workspace_root_key", "")
            normalized_scope = action.get("normalized_scope")
            tainted = action.get("tainted")
            privileged_data_accessed = action.get("privileged_data_accessed")
            mode = action.get("mode")
        else:
            return self._deny("invalid_action", "Structured action must be StructuredToolAction or dict")

        if not isinstance(tool_name, str) or not tool_name.strip():
            return self._deny("missing_tool_name", "Missing or invalid tool_name (fail-closed P0)")
        tool_norm = tool_name.strip()

        if not isinstance(side_effect, str) or side_effect not in VALID_SIDE_EFFECTS:
            return self._deny(
                "unknown_side_effect",
                f"Unknown or missing side_effect for tool {tool_norm!r} (fail-closed P0)",
            )

        if not isinstance(tainted, bool):
            return self._deny(
                "missing_taint_metadata",
                f"Missing boolean tainted metadata for tool {tool_norm!r} (fail-closed P0)",
            )

        if not isinstance(privileged_data_accessed, bool):
            return self._deny(
                "invalid_privileged_flag",
                f"Invalid privileged_data_accessed metadata for tool {tool_norm!r} (fail-closed P0)",
            )

        if not isinstance(workspace_root_key, str) or not workspace_root_key.strip():
            return self._deny(
                "missing_workspace",
                f"Missing workspace_root_key for tool {tool_norm!r} (fail-closed P0)",
            )

        if not self._is_valid_scope(normalized_scope):
            return self._deny(
                "invalid_scope",
                f"Invalid normalized_scope for tool {tool_norm!r} (fail-closed P0)",
            )

        if not isinstance(mode, str) or mode not in VALID_MODES:
            return self._deny("invalid_mode", f"Invalid run mode {mode!r} (fail-closed P0)")

        level = normalize_risk_level(raw_risk)
        if level == RiskLevel.P0:
            return OperationRisk(
                level=RiskLevel.P0,
                matched_pattern=tool_norm,
                matched_category="structured_p0",
                default_action="deny",
                policy_action="DENY",
                requires_audit=True,
                reasoning=f"Structured tool {tool_norm!r} evaluated as P0 (fail-closed DENY)",
            )

        ro_allowlist = (
            self.allowed_read_only_tools
            if allowed_read_only_tools is None
            else frozenset(t.strip() for t in allowed_read_only_tools if isinstance(t, str) and t.strip())
        )

        # Lethal Trifecta / taint guard: tainted or external_net never auto-ALLOW.
        if side_effect == "external_net" and (tainted or privileged_data_accessed):
            return OperationRisk(
                level=RiskLevel.P0,
                matched_pattern=tool_norm,
                matched_category="external_net_trifecta",
                default_action="deny",
                policy_action="SHIELD_THEN_ASK",
                requires_audit=True,
                reasoning=(
                    f"Tool {tool_norm!r} has external_net with taint/privileged access; "
                    "requires SHIELD_THEN_ASK"
                ),
            )

        if side_effect == "external_net":
            return OperationRisk(
                level=RiskLevel.P1,
                matched_pattern=tool_norm,
                matched_category="external_net",
                default_action="deny",
                policy_action="ASK",
                requires_audit=True,
                reasoning=f"Tool {tool_norm!r} has external_net side effect; requires approval",
            )

        if side_effect == "local_write":
            if tainted:
                return OperationRisk(
                    level=RiskLevel.P0,
                    matched_pattern=tool_norm,
                    matched_category="tainted_write",
                    default_action="deny",
                    policy_action="SHIELD_THEN_ASK",
                    requires_audit=True,
                    reasoning=f"Tainted write via {tool_norm!r} requires SHIELD_THEN_ASK",
                )
            if mode == "plan":
                return OperationRisk(
                    level=RiskLevel.P1,
                    matched_pattern=tool_norm,
                    matched_category="write_in_plan_mode",
                    default_action="deny",
                    policy_action="DENY",
                    requires_audit=True,
                    reasoning=f"Write tool {tool_norm!r} denied in plan mode",
                )
            return OperationRisk(
                level=RiskLevel.P1,
                matched_pattern=tool_norm,
                matched_category="local_write",
                default_action="deny",
                policy_action="ASK",
                requires_audit=True,
                reasoning=f"Write tool {tool_norm!r} requires approval",
            )

        # side_effect == "none"
        if tool_norm not in ro_allowlist:
            return self._deny(
                "unknown_tool",
                f"Tool {tool_norm!r} is not in the read-only allowlist (fail-closed DENY)",
            )

        if tainted:
            return OperationRisk(
                level=RiskLevel.P1,
                matched_pattern=tool_norm,
                matched_category="tainted_read",
                default_action="deny",
                policy_action="ASK",
                requires_audit=True,
                reasoning=f"Tainted read via {tool_norm!r} escalated to ASK",
            )

        if level == RiskLevel.P1:
            return OperationRisk(
                level=RiskLevel.P1,
                matched_pattern=tool_norm,
                matched_category="allowlisted_read_only_p1",
                default_action="deny",
                policy_action="ASK",
                requires_audit=True,
                reasoning=f"Read-only tool {tool_norm!r} declared as P1; preserved as ASK",
            )

        return OperationRisk(
            level=RiskLevel.P2,
            matched_pattern=tool_norm,
            matched_category="allowlisted_read_only",
            default_action="allow",
            policy_action="ALLOW",
            requires_audit=False,
            reasoning=f"Allowlisted clean read-only structured tool {tool_norm!r}",
        )

    def classify(self, decision: Dict) -> OperationRisk:
        """
        Classify operation risk level.

        Structured decisions containing ``tool_name``, ``side_effect``, or
        ``tainted`` are routed through the fail-closed ``classify_structured()``
        gate. Legacy free-text decisions require a non-empty string ``action``
        and fail closed to P0 on missing/invalid inputs.
        """
        if not isinstance(decision, dict):
            return self._deny("invalid_decision", "Decision must be a dict (fail-closed P0)")

        if any(k in decision for k in ("tool_name", "side_effect", "tainted")):
            return self.classify_structured(decision)

        raw_action = decision.get("action")
        if not isinstance(raw_action, str) or not raw_action.strip():
            return self._deny("missing_action", "Missing or empty action field (fail-closed P0)")

        action = raw_action.strip()
        targets = decision.get("targets", [])
        target_count = len(targets) if isinstance(targets, (list, tuple, set)) else 0

        # Batch operations auto-escalate to P0
        if target_count > 5:
            return OperationRisk(
                level=RiskLevel.P0,
                matched_pattern=f"targets={target_count}",
                matched_category="batch_operation",
                default_action="deny",
                policy_action="DENY",
                requires_audit=True,
                reasoning=f"Batch operation ({target_count} targets) auto-escalated to P0",
            )

        action_lower = action.lower()

        # 检查 P0 模式（优先级最高）
        for pattern in self.p0_patterns:
            matched = (
                bool(re.search(pattern.pattern, action_lower))
                if pattern.use_regex
                else pattern.pattern.lower() in action_lower
            )
            if matched:
                return self._make_risk(pattern)

        # 检查 P1 模式
        for pattern in self.p1_patterns:
            matched = (
                bool(re.search(pattern.pattern, action_lower))
                if pattern.use_regex
                else pattern.pattern.lower() in action_lower
            )
            if matched:
                return OperationRisk(
                    level=RiskLevel.P1,
                    matched_pattern=pattern.pattern,
                    matched_category=pattern.category,
                    default_action="allow",
                    policy_action="ASK",
                    requires_audit=True,
                    reasoning=f"Matched P1 pattern: {pattern.pattern} ({pattern.category})",
                )

        # Legacy text fallback: only explicitly safe phrasing stays P2.
        return OperationRisk(
            level=RiskLevel.P2,
            default_action="allow",
            policy_action="ALLOW",
            requires_audit=False,
            reasoning="No matching P0/P1 text pattern (legacy text mode P2)",
        )

    def _deny(self, category: str, reasoning: str) -> OperationRisk:
        return OperationRisk(
            level=RiskLevel.P0,
            matched_category=category,
            default_action="deny",
            policy_action="DENY",
            requires_audit=True,
            reasoning=reasoning,
        )

    def _make_risk(self, pattern: RiskPattern) -> OperationRisk:
        """Generate risk assessment from a P0 pattern (honoring fail-closed normalization)."""
        level = normalize_risk_level(pattern.level)
        if level == RiskLevel.P0:
            return OperationRisk(
                level=RiskLevel.P0,
                matched_pattern=pattern.pattern,
                matched_category=pattern.category,
                default_action="deny",
                policy_action="DENY",
                requires_audit=True,
                reasoning=f"Matched P0 pattern: {pattern.pattern} ({pattern.category})",
            )
        return OperationRisk(
            level=level,
            matched_pattern=pattern.pattern,
            matched_category=pattern.category,
            default_action="allow",
            policy_action="ASK" if level == RiskLevel.P1 else "ALLOW",
            requires_audit=level == RiskLevel.P1,
            reasoning=f"Matched {level.value} pattern: {pattern.pattern} ({pattern.category})",
        )

    def add_pattern(self, pattern: RiskPattern) -> None:
        """Add pattern dynamically."""
        level = normalize_risk_level(pattern.level)
        normalized = RiskPattern(
            pattern=pattern.pattern,
            category=pattern.category,
            level=level,
            use_regex=pattern.use_regex,
        )
        if level == RiskLevel.P0:
            self.p0_patterns.append(normalized)
            self.logger.info("Added pattern: %s (%s)", normalized.pattern, normalized.level.value)
        elif level == RiskLevel.P1:
            self.p1_patterns.append(normalized)
            self.logger.info("Added pattern: %s (%s)", normalized.pattern, normalized.level.value)
        else:
            self.logger.warning("Ignored pattern with level %s: %s", level.value, normalized.pattern)

    def remove_pattern(self, pattern_str: str) -> bool:
        """Remove pattern."""
        for patterns in (self.p0_patterns, self.p1_patterns):
            for i, p in enumerate(patterns):
                if p.pattern == pattern_str:
                    patterns.pop(i)
                    self.logger.info("Removed pattern: %s", pattern_str)
                    return True
        return False

    def list_patterns(self) -> Dict[str, List[Dict]]:
        """List all patterns."""
        return {
            "P0": [
                {**asdict(p), "level": p.level.value} for p in self.p0_patterns
            ],
            "P1": [
                {**asdict(p), "level": p.level.value} for p in self.p1_patterns
            ],
        }
