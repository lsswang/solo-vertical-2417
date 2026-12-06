"""学校准备金柜兼容入口。

实现位于 :mod:`paperfund.reserve`（``SchoolReserveCabinet`` 等）；本模块仅提供
一个更贴近“准备金柜 / cabinet”命名的再导出，便于按柜方术语直接引用：

    from paperfund.cabinet import SchoolReserveCabinet, PressureSourceService
"""
from .reserve import (  # noqa: F401
    ACCT_BUDGET_POOL,
    ACCT_RESERVE,
    ACCT_TRAIN_JIA,
    ACCT_TRAIN_YI,
    CATEGORY_RED,
    CONTRACT_Q3_OLD,
    CONTRACT_Q4,
    DEBIT,
    CREDIT,
    MaterialsIncomplete,
    MODE_CAUSE,
    MODE_PRORATA,
    PAY_Q3_OLD,
    PAY_Q4,
    Payment,
    PaymentRequest,
    PressureReport,
    PressureSourceService,
    Position,
    PositionBook,
    SchoolReserveCabinet,
    SEAT_JIA,
    SEAT_YI,
    VCH_Q3_OLD,
    VCH_Q4,
    allocate_pro_rata,
    determine_causing_seat,
    load_seed,
)

__all__ = [
    "SchoolReserveCabinet", "PositionBook", "Position", "PressureSourceService",
    "PressureReport", "Payment", "PaymentRequest", "MaterialsIncomplete",
    "determine_causing_seat", "allocate_pro_rata", "load_seed",
    "MODE_CAUSE", "MODE_PRORATA", "CATEGORY_RED",
    "SEAT_JIA", "SEAT_YI", "ACCT_TRAIN_JIA", "ACCT_TRAIN_YI",
    "ACCT_RESERVE", "ACCT_BUDGET_POOL", "DEBIT", "CREDIT",
    "CONTRACT_Q4", "CONTRACT_Q3_OLD", "PAY_Q4", "VCH_Q4", "PAY_Q3_OLD", "VCH_Q3_OLD",
]
