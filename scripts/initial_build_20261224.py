"""2026-12-24 一次性初始化建仓：内存试算校验 + 按 runbook §5.1 写入 state.json。

- v2 进攻腿：T-1=2026-12-23 信号、T=2026-12-24 收盘虚拟成交，复用冻结引擎；
- A 50% 防守腿：2026-12-23 分位判档，够档才建、不够档 0 建仓不报错；
- 全程只读数据库/CSV；默认只做内存试算并打印摘要，只有显式 --apply 才写账本。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from paper_trading import config as C  # noqa: E402
from paper_trading.a_leg import ALeg  # noqa: E402
from paper_trading.common import to_jsonable  # noqa: E402
from paper_trading.data_a import AMarketData  # noqa: E402
from paper_trading.data_v2 import load_paper_v2_market_data  # noqa: E402
from paper_trading.store import save_state  # noqa: E402
from paper_trading.v2_leg import V2PaperLeg  # noqa: E402
from stockpassion.value_v2 import config as _V2C  # noqa: E402

C2_COMMISSION_RATE = _V2C.COMMISSION_RATE
C2_COMMISSION_MIN = _V2C.COMMISSION_MIN
C2_STAMP_RATE = _V2C.STAMP_DUTY_RATE_AFTER
C2_TRANSFER_RATE = _V2C.TRANSFER_FEE_RATE_AFTER
C2_SLIPPAGE = _V2C.SLIPPAGE
C2_SINGLE_CAP = _V2C.SINGLE_WEIGHT_CAP
C2_INDUSTRY_CAP = _V2C.INDUSTRY_WEIGHT_CAP

DAY = "2026-12-24"
SIGNAL_DAY = "2026-12-23"
RAW_DIR = ROOT / "tests" / "fixtures" / "paper_trading" / "raw"
H00300_JSON = ROOT / "docs" / "v2_data" / "H00300_2021_2026.json"
H00922_JSON = ROOT / "docs" / "v2_data" / "H00922_2021_2026.json"
EXCLUSIONS = ROOT / "paper_trading" / "v2_exclusions_versioned.json"


def _pct(numer: float, denom: float) -> float:
    return numer / denom * 100.0 if denom else 0.0


def build() -> dict[str, Any]:
    # ---------- v2 进攻腿 ----------
    v2_data = load_paper_v2_market_data(
        value_db=C.VALUE_MARKET_DB_PATH,
        inputs_db=C.V2_INPUTS_DB_PATH,
        h00300_json=H00300_JSON,
        h00922_json=H00922_JSON,
        exclusions_csv=EXCLUSIONS,
        start_date=C.START_DATE,
        end_date=DAY,
        initial_build_date=C.INITIAL_BUILD_DATE,
    )
    assert DAY in v2_data.calendar and SIGNAL_DAY in v2_data.calendar, "v2 日历未覆盖 T-1/T"
    v2 = V2PaperLeg(
        v2_data, start_date=C.START_DATE, initial_cash=C.V2_LEG_CAPITAL,
        initial_build_date=C.INITIAL_BUILD_DATE,
    ).run()
    v2_stats = v2.rebalance_stats[-1]
    assert v2_stats["kind"] == "initial_build"
    assert v2_stats["signal_date"] == SIGNAL_DAY and v2_stats["trade_date"] == DAY
    assert all(t["date"] == DAY and t["side"] == "buy" for t in v2.trades), "v2 首日不应有卖出"
    assert len(v2.trades) == len({t["code"] for t in v2.trades}), "同一代码重复成交"
    assert 20 <= len(v2.final_positions) <= 30, f"v2 持仓只数越界：{len(v2.final_positions)}"
    assert not v2_stats["blocked"], f"v2 存在被拦截成交：{v2_stats['blocked']}"
    selected = set(v2_stats["selected_codes"])
    traded = {t["code"] for t in v2.trades}
    unfilled = sorted(selected - traded)
    assert not unfilled, f"v2 目标未全部成交：{unfilled}"
    assert all(t["shares"] % 100 == 0 for t in v2.trades), "v2 存在非 100 股整手"
    for t in v2.trades:
        expect_commission = round(max(C2_COMMISSION_MIN, t["amount"] * C2_COMMISSION_RATE), 2)
        if abs(t["commission"] - expect_commission) > 0.02:
            raise AssertionError(f"v2 佣金与冻结规则不符：{t}")
        assert abs(t["transfer"] - round(t["amount"] * C2_TRANSFER_RATE, 2)) <= 0.02, t
    v2_day = v2.daily[-1]
    v2_equity = float(v2_day["equity"])
    v2_cash = float(v2_day["cash"])
    v2_mv = float(v2_day["stock_value"])
    assert abs(v2_cash + v2_mv - v2_equity) < 0.01
    assert abs(sum(t["amount"] + t["total_cost"] for t in v2.trades)
               - (C.V2_LEG_CAPITAL - v2_cash)) < 0.01
    assert max(v2_stats["industry_weights"].values()) <= C2_INDUSTRY_CAP + 1e-9
    assert v2_stats["target_weight"] * len(v2.final_positions) <= 1.0 + 1e-9
    assert v2_stats["target_weight"] <= C2_SINGLE_CAP + 1e-9
    assert v2_stats["actual_holdings"] == len(v2.final_positions)

    # ---------- A 50% 防守腿 ----------
    a_data = AMarketData.from_raw_dir(RAW_DIR)
    a_snap = a_data.snapshot(SIGNAL_DAY)
    a_leg = ALeg(
        a_data, start_date=C.START_DATE, initial_budget=C.A_LEG_BUDGET,
        initial_build_date=C.INITIAL_BUILD_DATE,
    ).run()
    a_day = a_leg.daily[-1]
    assert a_leg.data_as_of == DAY, f"A 数据截止不是 {DAY}：{a_leg.data_as_of}"
    assert a_day["signal_date"] == SIGNAL_DAY and a_day["date"] == DAY
    a_build_event = next(e for e in a_leg.events if e.get("type") == "initial_build")
    if a_snap["can_judge"]:
        assert abs(a_snap["avg_cheapness"] - a_build_event["avg_cheapness"]) < 1e-5
    else:
        assert a_build_event["status"] == "cannot_judge"
        assert a_build_event["triggered_tier"] is None
        assert a_build_event["reason_code"] == a_snap["reason_code"]
    if (not a_snap["can_judge"]) or a_snap["triggered_tier"] == 0:
        assert a_leg.trades == [] and a_leg.final_positions == []
        assert float(a_day["a_leg"]) == 0.0 and float(a_day["a_cash"]) == C.A_LEG_BUDGET
    else:
        assert a_leg.trades and len(a_leg.final_positions) == C.A_SEAT_COUNT
    assert abs(float(a_day["a_leg"]) + float(a_day["a_cash"]) - float(a_day["a_budget"])) < 0.01

    # ---------- 名称与持仓明细 ----------
    v2_positions = []
    for pos in sorted(v2.final_positions, key=lambda p: p["code"]):
        info = v2_data.stocks[pos["code"]]
        mv = float(pos["market_value"])
        v2_positions.append({
            "code": pos["code"], "name": info.name, "industry": info.industry or "未分类",
            "shares": int(pos["shares"]), "last_price": float(pos["last_price"]),
            "price": float(pos["last_price"]), "market_value": mv, "mv": mv,
            "weight": mv / v2_equity if v2_equity else 0.0,
            "target_weight": v2_stats["target_weight"],
        })
    assert all(p["name"] for p in v2_positions), "v2 持仓存在查不到名称的代码"

    h00300_close = float(v2_data.benchmark_h00300[DAY])
    h00922_close = float(v2_data.benchmark_h00922[DAY])
    assert abs(h00300_close - float(a_data.levels["hs300"][DAY])) < 1e-9
    v2_bench = {
        "H00300": {"baseline_date": DAY, "baseline_value": h00300_close, "value": h00300_close,
                   "close": h00300_close, "return_pct": 0.0, "cumulative_return_pct": 0.0},
        "H00922": {"baseline_date": DAY, "baseline_value": h00922_close, "value": h00922_close,
                   "close": h00922_close, "return_pct": 0.0, "cumulative_return_pct": 0.0},
    }
    a_bench = {
        "H00300": {"baseline_date": DAY, "baseline_value": h00300_close, "value": h00300_close,
                   "close": h00300_close, "return_pct": 0.0, "cumulative_return_pct": 0.0},
    }

    v2_ret = _pct(v2_equity - C.V2_LEG_CAPITAL, C.V2_LEG_CAPITAL)
    a_budget = float(a_day["a_budget"])
    a_ret = _pct(a_budget - C.A_LEG_BUDGET, C.A_LEG_BUDGET)
    total_mv = v2_mv + float(a_day["a_leg"])
    total_cash = v2_cash + float(a_day["a_cash"])
    total_nav = total_mv + total_cash
    total_ret = _pct(total_nav - C.TOTAL_CAPITAL, C.TOTAL_CAPITAL)
    assert abs(total_nav - (v2_equity + a_budget)) < 0.01

    a_top4 = [
        {"asset": x["asset"], "name": x["name"], "cheapness": x["cheapness"],
         "basis": x["basis"], "substitute": x["substitute"], "main": x["main"],
         "held": False}
        for x in a_snap["top4"]
    ]
    a_rankable = [
        {"asset": x["asset"], "name": x["name"], "cheapness": x["cheapness"],
         "basis": x["basis"], "substitute": x["substitute"], "main": x["main"],
         "held": False}
        for x in a_snap["rankable"]
    ]
    a_gap = None
    if a_snap["can_judge"] and a_snap["triggered_tier"] == 0 and a_snap["avg_cheapness"] is not None:
        a_gap = float(a_snap["avg_cheapness"]) - 40.0

    rules = {
        "v2_rule_sha256": C.V2_RULE_SHA256,
        "v2_rule_approved_date": C.V2_RULE_APPROVED_DATE,
        "a_rule_version": C.A_RULE_VERSION,
        "a_rule_commit": C.A_RULE_COMMIT,
        "a_rule_sha256": C.A_RULE_SHA256,
    }
    v2_costs = {
        "rule": "冻结规则卡 R2-49",
        "commission_rate": C2_COMMISSION_RATE,
        "commission_min": C2_COMMISSION_MIN,
        "stamp_duty_rate_buy": 0.0,
        "stamp_duty_rate_sell": C2_STAMP_RATE,
        "transfer_fee_rate": C2_TRANSFER_RATE,
        "slippage": C2_SLIPPAGE,
        "note": ("本次按冻结规则卡 R2-49（佣金双边万 2.5、最低 5 元；印花税卖出万五；"
                 "过户费双边 0.001%；滑点单边 0.1%）执行。使用者 2026-12-25 消息写“佣金万三”，"
                 "与冻结规则卡不一致；未改冻结常量，按规则卡记账并在此披露。"),
    }
    v2_fee_diff_wan3 = round(sum(t["amount"] for t in v2.trades) * 0.0003
                             - sum(t["commission"] for t in v2.trades), 2)

    start_state = {
        "snapshot_type": "start",
        "snapshot_date": DAY,
        "disclaimer": C.DISCLAIMER,
        "not_real_order_note": C.NOT_REAL_ORDER_NOTE,
        "total_capital": C.TOTAL_CAPITAL,
        "v2_leg": {
            "initial_cash": C.V2_LEG_CAPITAL, "cash": C.V2_LEG_CAPITAL, "positions": {},
            "benchmarks": {
                "H00300": {"baseline_date": DAY, "baseline_value": h00300_close},
                "H00922": {"baseline_date": DAY, "baseline_value": h00922_close},
            },
        },
        "a_leg": {
            "a_budget": C.A_LEG_BUDGET, "a_budget_cash": C.A_LEG_BUDGET,
            "a_leg_value": 0.0, "tier": 0, "positions": [],
            "benchmarks": {"H00300": {"baseline_date": DAY, "baseline_value": h00300_close}},
            "ladder_cum_seat_weight_of_a_budget": {str(k): v for k, v in C.A_CUM_SEAT_WEIGHT_OF_A_BUDGET.items()},
        },
        "rules": rules,
        "data_as_of": DAY,
        "real_orders": 0,
        "simulated_trades": 0,
    }

    a_event = a_build_event
    v2_event = next(e for e in v2.events if e.get("type") == "initial_build")
    v2_unfilled_detail = [
        {"code": c, "reason": "无成交记录（停牌/涨跌停/数据缺失，按规则未买入）"} for c in unfilled
    ]
    initial_build = {
        "date": DAY, "signal_date": SIGNAL_DAY,
        "note": "2026-12-24 一次性初始化建仓（使用者拍板一次性例外，不改变后续规则）",
        "v2": {
            "kind": "initial_build",
            "rebalance_stats": v2_stats,
            "trades": v2.trades,
            "events": v2.events,
            "trades_executed": len(v2.trades),
            "selected_codes": v2_stats["selected_codes"],
            "traded_codes": sorted(traded),
            "unfilled": v2_unfilled_detail,
            "unfilled_note": ("30 只目标全部成交；无因停牌、涨跌停或数据缺失买不进的代码"
                              if not unfilled else f"{len(unfilled)} 只未成交，见 unfilled"),
            "cost_schedule": v2_costs,
            "commission_difference_if_wan3": v2_fee_diff_wan3,
            "cash": v2_cash, "positions_value": v2_mv, "total_nav": v2_equity,
            "cumulative_return_pct": v2_ret,
        },
        "a": {
            "snapshot": {k: a_snap[k] for k in (
                "signal_date", "can_judge", "judgment", "reason_code", "reason", "gate",
                "rankable_count", "avg_cheapness",
                "mixed_basis", "basis_label", "triggered_tier", "missing_assets",
                "missing_primary", "exited_ranking", "rankable", "top4",
            )},
            "event": a_event,
            "trades": a_leg.trades,
            "trades_executed": len(a_leg.trades),
            "gap_to_first_tier_pp": a_gap,
            "unfilled": [],
            "unfilled_note": "A 腿为指数口径、按档位整笔建仓；本次档位 0，无买卖、无未成交",
            "cost_schedule": {
                "commission_rate": C.A_COMMISSION_RATE, "commission_min": C.A_COMMISSION_MIN,
                "stamp_duty_rate": C.A_STAMP_DUTY_RATE,
                "transfer_fee_rate": C.A_TRANSFER_FEE_RATE,
                "slippage": C.A_SLIPPAGE, "cash_yield": C.A_CASH_YIELD,
                "note": C.A_COST_SCHEDULE_NOTE,
            },
        },
    }

    journal = [
        {"date": DAY, "leg": "v2", "action": "v2_initial_build",
         "status": "trades_executed" if v2.trades else "no_signal",
         "orders": len(v2.trades), "trades_executed": len(v2.trades), "real_orders": 0,
         "detail": (f"T-1={SIGNAL_DAY} 信号、T={DAY} 收盘虚拟成交；"
                    f"目标 {v2_stats['selected']} 只、成交 {len(v2.trades)} 笔；"
                    f"现金 {v2_cash:.2f}，持仓市值 {v2_mv:.2f}")},
        {"date": DAY, "leg": "a", "action": "a_initial_build",
         "status": ("cannot_judge" if not a_snap["can_judge"]
                    else ("no_signal" if a_snap["triggered_tier"] == 0 else "trades_executed")),
         "orders": len(a_leg.trades), "trades_executed": len(a_leg.trades), "real_orders": 0,
         "detail": (f"T-1={SIGNAL_DAY} 不能判（原因码 {a_snap.get('reason_code')}：{a_snap.get('reason')}）；"
                    f"缺 {a_snap['missing_primary']}；"
                    f"退出排名 {a_snap['exited_ranking']}；本档不产出档位/数量，0 建仓"
                    if not a_snap["can_judge"] else
                    f"T-1={SIGNAL_DAY} 最便宜 4 个平均分位 {a_snap['avg_cheapness']:.4f}%，"
                    f"档位 {a_snap['triggered_tier']}；"
                    + ("未达 40% 一档线，0 建仓" if a_snap["triggered_tier"] == 0
                       else f"按档位建 {len(a_leg.trades)} 笔"))},
        {"date": DAY, "leg": "combined", "action": "state_init", "status": "recorded",
         "orders": 0, "trades_executed": 0, "real_orders": 0,
         "detail": "起始快照 + 2026-12-24 初始化建仓日快照入库；组合层只记录不干预"},
    ]

    daily_row = {
        "date": DAY,
        "data_as_of": DAY,
        "signal_date": SIGNAL_DAY,
        "disclaimer": C.DISCLAIMER,
        "v2": {
            "signal_date": SIGNAL_DAY, "cash": v2_cash,
            "positions_value": v2_mv, "stock_value": v2_mv,
            "total_nav": v2_equity, "equity": v2_equity,
            "holdings": len(v2_positions),
            "cumulative_return_pct": v2_ret, "total_return_pct": v2_ret,
            "positions": v2_positions,
            "benchmarks": v2_bench,
            "trades": v2.trades, "events": v2.events, "rebalance_stats": [v2_stats],
            "unfilled": v2_unfilled_detail,
        },
        "a": {
            "signal_date": SIGNAL_DAY,
            "can_judge": a_snap["can_judge"], "judgment": a_snap["judgment"],
            "reason_code": a_snap.get("reason_code"),
            "reason": a_snap.get("reason"),
            "judgment_gate": a_snap.get("gate"),
            "missing_primary": a_snap["missing_primary"],
            "exited_ranking": a_snap["exited_ranking"],
            "tier": a_snap["triggered_tier"], "current_tier": a_snap["triggered_tier"],
            "avg_cheapness": a_snap["avg_cheapness"],
            "mixed_basis": a_snap["mixed_basis"], "basis_label": a_snap["basis_label"],
            "a_budget": a_budget, "a_budget_cash": float(a_day["a_cash"]),
            "a_cash": float(a_day["a_cash"]), "a_leg_value": float(a_day["a_leg"]),
            "a_leg": float(a_day["a_leg"]),
            "a_leg_util_a_budget": float(a_day["a_leg_util_a_budget"]),
            "a_budget_nav": a_budget, "total_nav": a_budget,
            "cumulative_return_pct": a_ret, "budget_return_pct": a_ret,
            "next_eval_date": C.A_FIRST_EVAL_DATE,
            "positions": [], "top4": a_top4, "rankable": a_rankable,
            "missing_assets": a_snap["missing_assets"],
            "gap_to_first_tier_pp": a_gap,
            "benchmarks": a_bench,
            "trades": a_leg.trades, "events": a_leg.events,
            "monthly_checks": a_leg.monthly_checks,
        },
        "combined": {
            "total_capital": C.TOTAL_CAPITAL,
            "total_positions_value": total_mv, "total_cash": total_cash,
            "total_nav": total_nav, "cumulative_return_pct": total_ret,
        },
        "journal": journal,
    }

    state = {
        **start_state,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "initial_build": initial_build,
        "daily": [daily_row],
        "journal": journal,
        "combined": {
            "total_capital": C.TOTAL_CAPITAL,
            "total_positions_value": total_mv,
            "total_cash": total_cash,
            "total_nav": total_nav,
            "cumulative_return_pct": total_ret,
            "real_orders": 0,
            "note": ("组合层只记录，不设总判据、不干预；两条腿各判各的失败。"
                     "全部为模拟记账，不接实盘、不下单、不产生真实委托；模拟盘、非实盘、不构成投资建议。"),
            "legs": [
                {"leg": "v2 进攻腿", "capital": C.V2_LEG_CAPITAL, "status": "已初始化建仓",
                 "positions_value": v2_mv, "cash": v2_cash, "nav": v2_equity,
                 "trades": len(v2.trades), "real_orders": 0, "cumulative_return_pct": v2_ret},
                {"leg": "A 50% 防守腿", "capital": C.A_LEG_BUDGET,
                 "status": ("数据不全、不能判" if not a_snap["can_judge"]
                            else ("档位0，未建仓" if a_snap["triggered_tier"] == 0 else "已初始化建仓")),
                 "positions_value": float(a_day["a_leg"]), "cash": float(a_day["a_cash"]),
                 "nav": a_budget, "trades": len(a_leg.trades), "real_orders": 0,
                 "cumulative_return_pct": a_ret},
            ],
        },
        "disclosures": [
            {"item": "v2 佣金口径差异",
             "detail": (f"冻结规则卡 R2-49 为双边 0.025%（万 2.5）；使用者 2026-12-25 消息写“佣金万三”。"
                        f"本次未改冻结常量，按 0.025% 记账；若按万三，本次买入佣金合计会多 "
                        f"{v2_fee_diff_wan3:.2f} 元。")},
            {"item": "A 12-23 PE/PB 数据",
             "detail": ("raw_valuation_pe_ttm.csv 原截至 2026-12-22；已按中证官网 index-perf 的 peg 字段"
                        "补齐 2026-12-23、2026-12-24 的 H00300/H00852/H00922/000688 PE_TTM 及周期 4 行业"
                        "调和平均 PE_TTM。申万周期 PB 表仍截至 2026-12-22，12-23 周期按规则用 PE_TTM 替代；"
                        "成长 PS 查不到，按规则用 3 年回撤替代；红利按规则用 PE_TTM 替代。")},
            {"item": "数据来源",
             "detail": ("v2 信号/成交来自 value_market.db（只读）12-23 估值与 12-24 日线；"
                        "基准 H00300/H00922 的 12-21~12-24 由中证官网 index-perf 补齐到 "
                        "docs/v2_data/*.json；A 价格/收益率来自 tests/fixtures/paper_trading/raw。")},
            {"item": "全模拟记账", "detail": C.NOT_REAL_ORDER_NOTE},
        ],
    }
    return {
        "state": state,
        "summary": {
            "v2": {
                "selected": v2_stats["selected"], "trades": len(v2.trades),
                "cash": v2_cash, "positions_value": v2_mv, "nav": v2_equity,
                "costs": v2_stats["costs"], "return_pct": v2_ret,
                "unfilled": v2_unfilled_detail,
                "industry_weights": v2_stats["industry_weights"],
                "target_weight": v2_stats["target_weight"],
                "fee_diff_if_wan3": v2_fee_diff_wan3,
            },
            "a": {
                "signal_date": SIGNAL_DAY, "can_judge": a_snap["can_judge"],
                "judgment": a_snap["judgment"],
                "reason_code": a_snap.get("reason_code"),
                "reason": a_snap.get("reason"),
                "judgment_gate": a_snap.get("gate"),
                "missing_primary": a_snap["missing_primary"],
                "exited_ranking": a_snap["exited_ranking"],
                "avg_cheapness": a_snap["avg_cheapness"],
                "tier": a_snap["triggered_tier"], "mixed_basis": a_snap["mixed_basis"],
                "basis_label": a_snap["basis_label"], "gap_to_first_tier_pp": a_gap,
                "trades": len(a_leg.trades), "cash": float(a_day["a_cash"]),
                "leg_value": float(a_day["a_leg"]), "budget": a_budget,
                "top4": a_top4, "rankable": a_rankable,
            },
            "combined": {
                "total_capital": C.TOTAL_CAPITAL, "total_positions_value": total_mv,
                "total_cash": total_cash, "total_nav": total_nav,
                "cumulative_return_pct": total_ret,
            },
        },
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="2026-12-24 初始化建仓（默认只试算不写账本）")
    ap.add_argument("--apply", action="store_true", help="写入持久账本 state.json")
    ap.add_argument("--out", default=None, help="非 --apply 时输出试算 JSON 的路径")
    ap.add_argument("--state", default=str(C.PAPER_STATE_PATH), help="账本路径（默认 config）")
    ap.add_argument("--report-json", default=None, help="摘要报告 JSON 输出路径")
    args = ap.parse_args(argv)

    result = build()
    summary = result["summary"]
    print(json.dumps(to_jsonable(summary), ensure_ascii=False, indent=2))
    if args.report_json:
        p = Path(args.report_json)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(to_jsonable(result), ensure_ascii=False, indent=2) + "\n",
                     encoding="utf-8")
        print(f"report_json={p}")
    if args.apply:
        target = Path(args.state)
        if target.exists():
            raise SystemExit(f"账本已存在，拒绝覆盖：{target}")
        saved = save_state(result["state"], target)
        print(f"state_saved={saved}")
    elif args.out:
        p = Path(args.out)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(to_jsonable(result["state"]), ensure_ascii=False, indent=2) + "\n",
                     encoding="utf-8")
        print(f"dry_run_state={p}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
