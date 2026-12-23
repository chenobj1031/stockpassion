"""模拟盘两腿前向跟踪的固定配置（只读规则参数，不得调参）。

- v2 进攻腿：rules/value_investing_v2.md（approved/frozen corrected，2026-12-22）
- A 50% 防守腿：docs/a_simulation_50_draft_v1.md v0.4（分支 trae/agent-3013e471a53ba114，commit 05f3dd4）
- 全部为模拟记账：不接实盘、不下单、不产生真实委托。
"""

from __future__ import annotations

import os
from pathlib import Path

# ---------- 总账户与两条腿（使用者 2026-12-23 指定） ----------
TOTAL_CAPITAL = 100_000_000.0
V2_LEG_CAPITAL = 50_000_000.0
A_LEG_BUDGET = 50_000_000.0
A_SEAT_COUNT = 4
A_FULL_SEAT_TARGET = 12_500_000.0  # 满档单席 12.5% × 总资金 1 亿元
START_DATE = "2026-12-24"
INITIAL_BUILD_DATE = "2026-12-24"       # 使用者拍板：2026-12-24 一次性初始化建仓（一次性例外）
V2_FIRST_REBALANCE_DATE = "2026-12-31"
A_FIRST_EVAL_DATE = "2027-01-04"

# 两条腿分开记账：A 腿阶梯按 A 自身预算净值计。
# 初始 A 预算 5,000 万时，单席累计 10%/17.5%/25% ↔ 总资金 5%/8.75%/12.5%（即 500/875/1250 万）。
A_CUM_SEAT_WEIGHT_OF_A_BUDGET = {0: 0.0, 1: 0.10, 2: 0.175, 3: 0.25}
A_LADDER_TIERS = ((40.0, 1), (30.0, 2), (20.0, 3))  # 平均分位 <= 阈值 -> 档位
A_MAX_TIER = 3

# A 牛市卖出阶梯（v0.4 §5.3，全部按 T-1 信号、T 收盘虚拟成交）
A_BULL_SELL_GAIN_MULT = 2.0          # 收盘价 >= 成本价×2 -> 卖一半
A_ADDON_WINDOW_DAYS = 15             # 卖出后 15 个交易日内
A_ADDON_MA_WINDOW = 60               # 收盘跌破 60 日线
A_ADDON_FRACTION = 0.20              # 加仓当前持仓 20%
A_POST_ADDON_WINDOW_DAYS = 30        # 加仓后 30 个交易日内
A_POST_ADDON_MA_WINDOW = 99          # 收盘跌破 99 日线 -> 全卖
A_POST_ADDON_GAIN_MULT = 1.35        # 相对加仓价涨 35% -> 卖 50%
A_POST_ADDON_PARTIAL_FRACTION = 0.50
A_EXTRA_MA_WINDOW = 60               # 剩余仓位破 60 日线卖完

# A 分位窗口（v0.4 / S L28 事前口径）
A_PERCENTILE_MAX_YEARS = 5
A_PERCENTILE_MIN_YEARS = 3
A_PERCENTILE_MIN_OBS = 500
A_DRAWDOWN_YEARS = 3

# A 腿成本口径（使用者 2026-12-23 拍板：按场内 ETF 实际交易规则）
# 佣金万三、单笔最低 5 元、买卖双边；印花税 0；过户费 0；不计滑点；现金不计息。
A_COMMISSION_RATE = 0.0003
A_COMMISSION_MIN = 5.0
A_STAMP_DUTY_RATE = 0.0
A_TRANSFER_FEE_RATE = 0.0
A_SLIPPAGE = 0.0
A_CASH_YIELD = 0.0
A_CASH_INTEREST_NOTE = "空仓现金不计利息（现金收益 0%）"
A_COST_SCHEDULE_NOTE = (
    "A 腿按场内 ETF 实际交易规则：佣金万三（0.03%）、单笔最低 5 元、买卖双边；"
    "印花税 0；过户费 0；不计滑点；现金不计息。"
)

# ---------- 规则文件与版本 ----------
V2_RULE_PATH = "rules/value_investing_v2.md"
V2_RULE_SHA256 = "22df12c929ee2aec06ae98ccf5d3dfc502ab75d6d2b147e12ed163d3112d77a0"
V2_RULE_APPROVED_DATE = "2026-12-22"
A_RULE_PATH = "docs/a_simulation_50_draft_v1.md"
A_RULE_VERSION = "v0.4"
A_RULE_BRANCH = "trae/agent-3013e471a53ba114"
A_RULE_COMMIT = "05f3dd43b251ba1620947b3bb5a0a8264cf3e2b2"
A_RULE_SHA256 = "8f1264599a44bb86f6bb7136b6ffcc41e9aec79ef6049547a68d7472fd95788b"

# ---------- 基准 ----------
V2_BENCHMARKS = ("H00300", "H00922")
A_BENCHMARKS = ("H00300",)
V2_EXCLUSIONS_CSV = "v2_exclusions.csv"
V2_EXCLUSIONS_VERSIONED_PATH = "paper_trading/v2_exclusions_versioned.json"

# ---------- 前向跟踪失败判据 ----------
# v2：R2-60 / R2-60A / R2-61 / R2-62 / R2-63 / R2-64（阈值全部引用 value_v2.config，不在此改写）
V2_MIN_FULL_EVAL_YEARS = 3.0  # 全区间类判据前 3 年只观测，不判通过也不判失败
# A：5 年滚动年化 vs H00300（月末观察，只判失败不判成功）
A_FAIL_ROLLING_MONTHS = 60
A_FAIL_ROLLING_YEARS = 5

DISCLAIMER = "模拟盘、非实盘、不构成投资建议"
NOT_REAL_ORDER_NOTE = "全部为模拟记账，不接实盘、不下单、不产生真实委托；模拟盘、非实盘、不构成投资建议。"
# ---------- 持久化数据与账本路径（唯一配置项：STOCKPASSION_DATA_ROOT） ----------
PERSISTENT_ROOT_ENV = "STOCKPASSION_DATA_ROOT"
PERSISTENT_ROOT = Path(os.environ.get(PERSISTENT_ROOT_ENV, "/home/trae/stockpassion")).expanduser()
DATA_DIR = PERSISTENT_ROOT / "data"
PAPER_STATE_DIR = PERSISTENT_ROOT / "paper_trading"
VALUE_MARKET_DB_PATH = DATA_DIR / "value_market.db"
V2_INPUTS_DB_PATH = DATA_DIR / "v2_inputs.db"
PAPER_STATE_PATH = PAPER_STATE_DIR / "state.json"
STATE_DIR_DEFAULT = str(PAPER_STATE_DIR)

# 披露清单（设计文档与试运行报告共用）
DATA_GAPS = [
    {
        "item": "v2 个股级原始库（value_market.db / v2_inputs.db）",
        "status": "查不到",
        "detail": "工作区无该库文件；按约定 data/ 不入库，试运行日 2026-12-22 距 v2 首个信号日 2027-03-30 尚早，未据此估算任何个股信号。",
    },
    {
        "item": "A 交易成本口径（ETF 实际规则）",
        "status": "已按使用者拍板口径",
        "detail": "佣金万三（0.03%）、单笔最低 5 元、买卖双边；印花税 0；过户费 0；不计滑点；现金不计息。",
    },
    {
        "item": "A 现金/短债收益",
        "status": "查不到（v0.4 未定义）",
        "detail": "v0.4 §7.2 / §9 #43 明确现金/短债收益序列底稿未提供；按 0% 记账并披露，影响 A 预算口径收益的绝对水平。",
    },
    {
        "item": "A 红利现金流单列",
        "status": "查不到",
        "detail": "A 使用指数序列：全收益指数分红已内含再投资，无法拆出单列现金流转入 A 外现金；成长/周期为价格指数不含分红。不做估算拆分。",
    },
    {
        "item": "A 红利股息率、成长 PS/估值、周期 2024-12-13 前 PB",
        "status": "查不到",
        "detail": "按 v0.4 已拍板同品种内替代顺序处理并逐条标“替代，非主指标”；替代不恢复主指标，也不跨品种拼。",
    },
    {
        "item": "A 2027-01-04 首次评估的 T-1 信号（2026-12-31）",
        "status": "查不到",
        "detail": "试运行数据截止 2026-12-22；2026-12-31 数据不在当前数据内，不用 2026-12-22 快照冒充 2026-12-31 信号，不估算不回填。",
    },
    {
        "item": "v2 非 PIT 项",
        "status": "规则卡 R2-70~R2-78 披露",
        "detail": "行业分类为当前分类非 PIT；ST/退市整理期历史状态、退市股财务/分红/公告完整性、过户费历史费率等按规则卡披露清单执行。",
    },
    {
        "item": "v2 现金收益、冲击成本、容量",
        "status": "规则卡 R2-77 未建模",
        "detail": "现金按 0%、滑点固定单边 0.1%、不模拟容量；结论只适用于中小资金固定成本假设。",
    },
]


def repo_root() -> Path:
    return Path(__file__).resolve().parents[1]
