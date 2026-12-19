"""50 只试点日线研究/回测底座（基线冒烟，不是策略结论）。"""

from .config import (
    BASELINE_ID,
    BASELINE_NAME,
    DEFAULT_CONFIG,
    DISCLAIMER,
    BacktestConfig,
)
from .data import MarketData, load_market_data, load_universe
from .engine import BacktestResult, RebalanceRecord, run_engine, select_targets
from .metrics import (
    compute_metrics,
    compute_sample_sizes,
    compute_sample_warnings,
    compute_yearly,
)
from .portfolio import (
    CorporateActionEntry,
    DailySnapshot,
    Fill,
    OpenPosition,
    Portfolio,
    RejectedOrder,
)
from .report import build_report, write_outputs

__all__ = [
    "BASELINE_ID",
    "BASELINE_NAME",
    "DEFAULT_CONFIG",
    "DISCLAIMER",
    "BacktestConfig",
    "MarketData",
    "load_market_data",
    "load_universe",
    "BacktestResult",
    "RebalanceRecord",
    "run_engine",
    "select_targets",
    "compute_metrics",
    "compute_sample_sizes",
    "compute_sample_warnings",
    "compute_yearly",
    "CorporateActionEntry",
    "DailySnapshot",
    "Fill",
    "OpenPosition",
    "Portfolio",
    "RejectedOrder",
    "build_report",
    "write_outputs",
]
