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
from .reserve import (
    MODE_CAUSE,
    MODE_PRORATA,
    PaymentRequest,
    PressureReport,
    PressureSourceService,
    Position,
    PositionBook,
    SchoolReserveCabinet,
    determine_causing_seat,
    allocate_pro_rata,
)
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
    # 准备金柜 / 实际仓位压力源
    "SchoolReserveCabinet",
    "PositionBook",
    "Position",
    "PressureSourceService",
    "PressureReport",
    "PaymentRequest",
    "determine_causing_seat",
    "allocate_pro_rata",
    "MODE_CAUSE",
    "MODE_PRORATA",
]

__version__ = "1.0.0"
