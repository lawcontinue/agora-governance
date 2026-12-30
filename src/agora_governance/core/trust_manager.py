"""
Trust Manager - Graduated trust scoring for non-P0 operations.

职责:
1. Manage trust scores per operation category
2. Graduated trust for non-P0 categories (first 3 require confirmation, then auto-approve)
3. P0 (and any unknown/unrecognized risk level) NEVER auto-approves via trust counters
4. 24-hour natural decay (trust_score *= 0.8)
5. Denial resets to 0
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import ClassVar, Dict, Optional, Tuple

from .operation_classifier import RiskLevel, normalize_risk_level

logger = logging.getLogger(__name__)


@dataclass
class TrustRecord:
    """Trust record for a single category."""

    category: str
    trust_score: int = 0
    last_updated: float = 0.0  # timestamp
    total_confirmed: int = 0
    total_denied: int = 0
    total_auto_approved: int = 0

    DECAY_FACTOR: ClassVar[float] = 0.8
    DECAY_INTERVAL_SECONDS: ClassVar[float] = 86400.0  # 24 hours
    AUTO_APPROVE_THRESHOLD: ClassVar[int] = 3

    def maybe_decay(self) -> None:
        """自然衰减（每 24 小时衰减一次）."""
        now = time.time()
        intervals = int((now - self.last_updated) / self.DECAY_INTERVAL_SECONDS)
        if intervals > 0 and self.trust_score > 0:
            self.trust_score = max(0, int(self.trust_score * (self.DECAY_FACTOR**intervals)))
            self.last_updated = now
            logger.debug("Trust decayed for %s: score=%d", self.category, self.trust_score)

    def confirm(self) -> int:
        """Human confirmation -> trust +1."""
        self.maybe_decay()
        self.trust_score = min(self.trust_score + 1, 10)  # Cap at 10
        self.total_confirmed += 1
        self.last_updated = time.time()
        return self.trust_score

    def deny(self) -> None:
        """Human denial -> reset to 0."""
        self.trust_score = 0
        self.total_denied += 1
        self.last_updated = time.time()

    def record_auto_approve(self) -> None:
        """Record auto-approval."""
        self.total_auto_approved += 1
        self.last_updated = time.time()

    @property
    def can_auto_approve(self) -> bool:
        """Whether auto-approval is allowed for non-P0 operations."""
        self.maybe_decay()
        return self.trust_score >= self.AUTO_APPROVE_THRESHOLD


class TrustManager:
    """
    Graduated trust manager.

    规则:
    - P0 or unknown risk level: NEVER auto-approved, regardless of trust score.
    - Non-P0 new category: trust_score = 0, requires human confirmation.
    - Each confirmation: trust_score += 1.
    - trust_score >= 3: eligible for auto-approve on non-P0 categories only.
    - Every 24h: trust_score *= 0.8 (natural decay).
    - Human denial: trust_score = 0 (reset).
    """

    def __init__(self, store_path: Optional[str] = None):
        self.logger = logging.getLogger("agora.governance.trust")
        self.records: Dict[str, TrustRecord] = {}
        self.store_path = Path(store_path) if store_path else None

        if self.store_path and self.store_path.exists():
            self._load()

        self.logger.info("TrustManager initialized with %d categories", len(self.records))

    def check_trust(self, category: str) -> Tuple[bool, int]:
        """
        Check if a non-P0 category can be auto-approved.

        Returns:
            (can_auto_approve, trust_score)
        """
        if category not in self.records:
            return False, 0

        record = self.records[category]
        return record.can_auto_approve, record.trust_score

    def check_for_risk(self, risk_level: RiskLevel | str, category: str) -> Tuple[bool, int]:
        """
        Risk-aware trust check.

        P0 (and any unrecognized risk level, normalized fail-closed to P0) can
        NEVER be auto-approved via accumulated confirmation counts.
        """
        level = normalize_risk_level(risk_level)
        if level == RiskLevel.P0:
            score = self.records[category].trust_score if category in self.records else 0
            return False, score
        return self.check_trust(category)

    def confirm(self, category: str) -> int:
        """Record human confirmation."""
        if category not in self.records:
            self.records[category] = TrustRecord(category=category)

        score = self.records[category].confirm()
        self.logger.info("Trust confirmed for %s: score=%d", category, score)
        self._persist()
        return score

    def deny(self, category: str) -> None:
        """Record human denial (reset trust)."""
        if category not in self.records:
            self.records[category] = TrustRecord(category=category)

        self.records[category].deny()
        self.logger.info("Trust reset for %s: score=0", category)
        self._persist()

    def record_auto_approve(self, category: str) -> None:
        """Record auto-approval event."""
        if category not in self.records:
            self.records[category] = TrustRecord(category=category)

        self.records[category].record_auto_approve()
        self._persist()

    def get_stats(self) -> Dict:
        """Get trust statistics."""
        stats = {}
        for cat, record in self.records.items():
            stats[cat] = {
                "trust_score": record.trust_score,
                "can_auto_approve": record.can_auto_approve,
                "total_confirmed": record.total_confirmed,
                "total_denied": record.total_denied,
                "total_auto_approved": record.total_auto_approved,
            }
        return stats

    def _persist(self) -> None:
        """Persist to disk."""
        if not self.store_path:
            return
        try:
            self.store_path.parent.mkdir(parents=True, exist_ok=True)
            data = {cat: asdict(r) for cat, r in self.records.items()}
            with open(self.store_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception as e:
            self.logger.error("Failed to persist trust data: %s", e)

    def _load(self) -> None:
        """Load from disk."""
        try:
            with open(self.store_path, "r", encoding="utf-8") as f:
                data = json.load(f)

            for cat, record_data in data.items():
                record = TrustRecord(category=cat)
                record.trust_score = record_data.get("trust_score", 0)
                record.last_updated = record_data.get("last_updated", 0.0)
                record.total_confirmed = record_data.get("total_confirmed", 0)
                record.total_denied = record_data.get("total_denied", 0)
                record.total_auto_approved = record_data.get("total_auto_approved", 0)
                self.records[cat] = record

            self.logger.info("Loaded %d trust records", len(self.records))
        except Exception as e:
            self.logger.error("Failed to load trust data: %s", e)
