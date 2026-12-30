"""Agora Governance — deterministic policy gating, trust management, HITL, and tamper-evident precedents."""

from .audit import GENESIS_HASH, Precedent, PrecedentStore
from .core import (
    EscalationTier,
    HITLEscalation,
    HITLRequest,
    HITLResult,
    HITLStatus,
    OperationClassifier,
    OperationRisk,
    PolicyAction,
    RiskLevel,
    RiskPattern,
    SideEffect,
    StructuredToolAction,
    TrustManager,
    TrustRecord,
    Vote,
    VoteDecision,
    VotingMechanism,
    VotingResult,
    normalize_risk_level,
)
from .detectors import HallucinationDetector, HallucinationSignal, HallucinationType

__version__ = "0.1.0"

__all__ = [
    "GENESIS_HASH",
    "EscalationTier",
    "HITLEscalation",
    "HITLRequest",
    "HITLResult",
    "HITLStatus",
    "HallucinationDetector",
    "HallucinationSignal",
    "HallucinationType",
    "OperationClassifier",
    "OperationRisk",
    "PolicyAction",
    "Precedent",
    "PrecedentStore",
    "RiskLevel",
    "RiskPattern",
    "SideEffect",
    "StructuredToolAction",
    "TrustManager",
    "TrustRecord",
    "Vote",
    "VoteDecision",
    "VotingMechanism",
    "VotingResult",
    "__version__",
    "normalize_risk_level",
]
