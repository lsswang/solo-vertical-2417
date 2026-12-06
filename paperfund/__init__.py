"""Paper-fund penetration desk (纸面基金穿透台).

Offline, exact-rational fund look-through, closed-loop detection and
industry-cap risk approval.
"""
from .engine import ENGINE_VERSION, LookThroughEngine, NecessaryReportMissing
from .model import (
    APPROVED,
    BLOCKED,
    LIMIT_EXCEEDED,
    OK,
    REJECTED,
    Account,
    IndustryMapping,
    Limits,
    QuarterReport,
    RiskOrder,
)
from .platform import BatchIncomplete, Platform
from .risk import RiskDesk

__all__ = [
    "ENGINE_VERSION",
    "LookThroughEngine",
    "NecessaryReportMissing",
    "APPROVED",
    "BLOCKED",
    "LIMIT_EXCEEDED",
    "OK",
    "REJECTED",
    "Account",
    "IndustryMapping",
    "Limits",
    "QuarterReport",
    "RiskOrder",
    "BatchIncomplete",
    "Platform",
    "RiskDesk",
]

__version__ = "1.0.0"
