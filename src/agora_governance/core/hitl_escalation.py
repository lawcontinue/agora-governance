"""
HITL Escalation Tier - Human-in-the-Loop escalation mechanism.

Version: v1.2
License: Apache-2.0
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
import uuid
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Awaitable, Callable, Dict, List, Optional, Union

from .operation_classifier import RiskLevel, normalize_risk_level

logger = logging.getLogger(__name__)


class EscalationTier(Enum):
    AUTO = "auto"
    NOTIFY = "notify"
    PAUSE = "pause"
    ABORT = "abort"


class HITLStatus(Enum):
    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    TIMEOUT = "timeout"
    ABORTED = "aborted"


@dataclass
class HITLRequest:
    """HITL approval request."""

    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    decision: Dict = field(default_factory=dict)
    risk_level: str = ""
    risk_category: str = ""
    status: HITLStatus = HITLStatus.PENDING
    created_at: float = field(default_factory=time.time)
    resolved_at: Optional[float] = None
    tier: EscalationTier = EscalationTier.NOTIFY
    reminders_sent: int = 0
    timeout_seconds: float = 300.0
    reasoning: str = ""

    @property
    def elapsed_seconds(self) -> float:
        return time.time() - self.created_at

    def to_dict(self) -> Dict:
        d = {}
        for k, v in asdict(self).items():
            if isinstance(v, Enum):
                d[k] = v.value
            else:
                try:
                    json.dumps(v)
                    d[k] = v
                except (TypeError, ValueError):
                    d[k] = str(v)
        return d


@dataclass
class HITLResult:
    """HITL processing result."""

    approved: bool
    request_id: str
    status: HITLStatus
    tier_reached: EscalationTier
    elapsed_seconds: float
    reasoning: str


ApprovalCallback = Callable[[HITLRequest], Awaitable[bool]]


class HITLEscalation:
    """
    Human-in-the-Loop escalation mechanism.

    Fail-closed contract:
    - ``risk_level`` is normalized via ``normalize_risk_level()`` at entry.
    - Both ``RiskLevel.P0`` and ``"P0"`` (and ANY unrecognized/invalid value)
      normalize to ``RiskLevel.P0`` and require human approval (timeout = deny).
    """

    NOTIFY_THRESHOLD = 5
    PAUSE_THRESHOLD = 300
    ABORT_THRESHOLD = 1800
    REMINDER_INTERVAL = 300

    def __init__(
        self,
        default_timeout: float = 300.0,
        store_path: Optional[str] = None,
        notify_callback: Optional[ApprovalCallback] = None,
    ):
        if isinstance(default_timeout, bool) or not math.isfinite(default_timeout) or default_timeout <= 0:
            raise ValueError("default_timeout must be a finite positive number")
        self.logger = logging.getLogger("agora.governance.hitl")
        self.default_timeout = float(default_timeout)
        self.store_path = Path(store_path) if store_path else None
        self.notify_callback = notify_callback

        self.pending: Dict[str, HITLRequest] = {}
        self._lock = asyncio.Lock()
        self.history: List[HITLRequest] = []
        self.history_limit = 100
        self._events: Dict[str, asyncio.Event] = {}

        self.stats = {
            "total_requests": 0,
            "approved": 0,
            "denied": 0,
            "timeout_denied": 0,
            "aborted": 0,
        }

        self.logger.info("HITLEscalation initialized (timeout=%ss)", self.default_timeout)

    async def request_approval(
        self,
        decision: Dict,
        risk_level: Union[RiskLevel, str],
        risk_category: str = "",
        reasoning: str = "",
    ) -> HITLResult:
        self.stats["total_requests"] += 1

        # Fail-closed normalization: RiskLevel.P0, "P0", "p0", and ANY unknown
        # value all normalize to RiskLevel.P0 and MUST go through HITL.
        level = normalize_risk_level(risk_level)

        if level in (RiskLevel.P1, RiskLevel.P2):
            return HITLResult(
                approved=True,
                request_id="auto",
                status=HITLStatus.APPROVED,
                tier_reached=EscalationTier.AUTO,
                elapsed_seconds=0.0,
                reasoning=f"Non-P0 operation ({level.value}), auto-approved",
            )

        request = HITLRequest(
            decision=decision,
            risk_level=level.value,
            risk_category=risk_category,
            timeout_seconds=self.default_timeout,
            reasoning=reasoning or f"P0/fail-closed approval required (input={risk_level!r})",
        )

        self._events[request.id] = asyncio.Event()
        self.pending[request.id] = request
        self._persist_request(request)

        if self.notify_callback:
            try:
                await self.notify_callback(request)
            except Exception as e:
                self.logger.error("Notify callback failed: %s", e)

        self.logger.warning(
            "[HITL] P0 approval request: %s (%s), awaiting human response (%ss timeout)",
            request.id,
            risk_category,
            self.default_timeout,
        )

        result = await self._wait_with_escalation(request)

        self.pending.pop(request.id, None)
        self._events.pop(request.id, None)
        async with self._lock:
            self.history.append(request)
            if len(self.history) > self.history_limit:
                self.history = self.history[-self.history_limit:]

        return result

    def resolve_request(self, request_id: str, approved: bool) -> bool:
        """Resolve a pending HITL request (call from human-facing endpoint)."""
        request = self.pending.get(request_id)
        if not request:
            self.logger.warning("Request not found: %s", request_id)
            return False
        if request.status != HITLStatus.PENDING:
            return False

        request.status = HITLStatus.APPROVED if approved else HITLStatus.DENIED
        request.resolved_at = time.time()

        if approved:
            self.stats["approved"] += 1
        else:
            self.stats["denied"] += 1

        event = self._events.get(request_id)
        if event:
            event.set()

        self.logger.info(
            "[HITL] Request %s resolved: %s (%.1fs)",
            request_id,
            "APPROVED" if approved else "DENIED",
            request.elapsed_seconds,
        )
        return True

    async def _wait_with_escalation(self, request: HITLRequest) -> HITLResult:
        event = self._events.get(request.id)
        if not event:
            event = asyncio.Event()
            self._events[request.id] = event

        deadline = request.created_at + self.ABORT_THRESHOLD

        while time.time() < deadline:
            if request.status in (HITLStatus.APPROVED, HITLStatus.DENIED):
                return HITLResult(
                    approved=request.status == HITLStatus.APPROVED,
                    request_id=request.id,
                    status=request.status,
                    tier_reached=request.tier,
                    elapsed_seconds=request.elapsed_seconds,
                    reasoning=request.reasoning,
                )

            elapsed = request.elapsed_seconds

            # Timeout default-deny (applies even if request escalated to PAUSE)
            if elapsed >= request.timeout_seconds:
                request.status = HITLStatus.TIMEOUT
                request.resolved_at = time.time()
                self.stats["timeout_denied"] += 1
                self.logger.warning(
                    "[HITL] Timeout default-deny: %s (%.1fs)",
                    request.id,
                    elapsed,
                )
                return HITLResult(
                    approved=False,
                    request_id=request.id,
                    status=HITLStatus.TIMEOUT,
                    tier_reached=request.tier,
                    elapsed_seconds=elapsed,
                    reasoning=f"Timeout default-deny ({elapsed:.2f}s)",
                )

            # PAUSE stage escalation
            if elapsed >= self.PAUSE_THRESHOLD:
                request.tier = EscalationTier.PAUSE
                reminders_due = int((elapsed - self.PAUSE_THRESHOLD) / self.REMINDER_INTERVAL)
                if reminders_due > request.reminders_sent:
                    request.reminders_sent = reminders_due
                    if self.notify_callback:
                        try:
                            await self.notify_callback(request)
                        except Exception as exc:
                            self.logger.error("Reminder notify callback failed: %s", exc)

            remaining = max(0.01, min(2.0, request.timeout_seconds - elapsed))
            try:
                await asyncio.wait_for(event.wait(), timeout=remaining)
                event.clear()
            except asyncio.TimeoutError:
                pass

        request.status = HITLStatus.ABORTED
        request.resolved_at = time.time()
        self.stats["aborted"] += 1
        self.logger.error("[HITL] Aborted: %s (> 30min)", request.id)

        return HITLResult(
            approved=False,
            request_id=request.id,
            status=HITLStatus.ABORTED,
            tier_reached=EscalationTier.ABORT,
            elapsed_seconds=request.elapsed_seconds,
            reasoning="No response after 30 minutes, operation aborted",
        )

    def get_pending(self) -> List[Dict]:
        return [r.to_dict() for r in self.pending.values()]

    def get_stats(self) -> Dict:
        return {**self.stats, "pending_count": len(self.pending)}

    def _persist_request(self, request: HITLRequest) -> None:
        if not self.store_path:
            return
        try:
            self.store_path.parent.mkdir(parents=True, exist_ok=True)
            data = {rid: r.to_dict() for rid, r in self.pending.items()}
            with open(self.store_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception as e:
            self.logger.error("Failed to persist HITL data: %s", e)
