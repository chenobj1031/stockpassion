"""价投 v2 验收判定（R2-60 / R2-60A / R2-61~R2-64 / R2-07 / R2-08）。"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from stockpassion.value_v2 import config as C


def _item(rule_id: str, name: str, threshold: str, actual: Any,
          passed: bool | None, note: str | None = None) -> dict[str, Any]:
    return {
        "rule_id": rule_id, "name": name, "threshold": threshold,
        "actual": actual, "passed": passed, "note": note,
    }


def evaluate_acceptance(
    metrics: Mapping[str, Any],
    segments: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """按规则卡第 6 节逐条判定；任一硬判据失败即 overall_passed=False。"""
    segs = list(segments if segments is not None else (metrics.get("rolling_3y") or []))
    seg_rows = []
    for seg in segs:
        excess = seg.get("excess_annual_pp")
        seg_rows.append({
            "start": seg.get("start"), "end": seg.get("end"),
            "portfolio_annual_return": seg.get("portfolio_annual_return"),
            "h00300_annual_return": seg.get("h00300_annual_return"),
            "excess_annual_pp": excess,
            "passed": bool(excess is not None and excess >= C.ROLLING_EXCESS_MIN * 100.0),
        })
    r2_60_pass = bool(seg_rows) and all(s["passed"] for s in seg_rows)
    annual = metrics.get("annual_return")
    r2_60a_pass = bool(annual is not None and annual >= C.ABSOLUTE_ANNUAL_MIN)
    dd = metrics.get("max_drawdown")
    r2_61_pass = bool(dd is not None and dd <= C.MAX_DRAWDOWN_MAX)
    pos = metrics.get("avg_stock_position")
    r2_62_pass = bool(pos is not None and pos >= C.AVG_POSITION_MIN)
    top3 = metrics.get("top3_contribution")
    single = metrics.get("single_contribution")
    if top3 is None or single is None:
        r2_63_pass: bool | None = None
        r2_63_note = "总收益<=0，集中度贡献占比不适用；R2-60A 已判失败"
    else:
        r2_63_pass = bool(top3 <= C.TOP3_CONTRIBUTION_MAX
                          and single <= C.SINGLE_CONTRIBUTION_MAX)
        r2_63_note = None
    h00922 = (metrics.get("benchmark_h00922") or {}).get("annual_return")
    r2_64_pass = bool(annual is not None and h00922 is not None and annual > h00922)
    mechanical = (metrics.get("mechanical_36div_64cash") or {}).get("annual_return")
    ref_warning = bool(
        annual is not None and mechanical is not None and annual <= mechanical)

    items = [
        _item("R2-01", "基准 H00300 全收益", "官方序列可用",
              (metrics.get("benchmark_h00300") or {}).get("total_return") is not None,
              (metrics.get("benchmark_h00300") or {}).get("total_return") is not None),
        _item("R2-60", "3 年滚动年化超额（vs H00300）",
              "3 段全部 >= +3.00pp",
              [s["excess_annual_pp"] for s in seg_rows], r2_60_pass,
              "N=3 < 30，不可用于调参" if len(seg_rows) == 3 else f"N={len(seg_rows)}"),
        _item("R2-60A", "全区间绝对年化收益", ">= 0.00%",
              annual, r2_60a_pass),
        _item("R2-61", "全区间日频最大回撤", "<= 35.00%",
              dd, r2_61_pass),
        _item("R2-62", "全区间日均股票仓位", ">= 80.00%",
              pos, r2_62_pass),
        _item("R2-63", "收益集中度（前三只/单只）", "前三只 <= 70% 且单只 <= 50%",
              {"top3": top3, "single": single}, r2_63_pass, r2_63_note),
        _item("R2-64", "跑赢 H00922 中证红利全收益（硬失败）",
              "全区间年化 > H00922 同期年化",
              {"portfolio_annual": annual, "h00922_annual": h00922}, r2_64_pass),
        _item("R2-08", "机械对照 36% 红利 + 64% 现金（参照，不停机）",
              "年化 > 机械对照；否则报告首页警示",
              {"portfolio_annual": annual, "mechanical_annual": mechanical},
              None, "未跑赢机械对照：主动选股相对简单配置无增量价值；是否改为指数化由使用者拍板"
              if ref_warning else None),
    ]
    hard_items = [it for it in items if it["rule_id"] in (
        "R2-60", "R2-60A", "R2-61", "R2-62", "R2-63", "R2-64")]
    failed = [it["rule_id"] for it in hard_items if it["passed"] is not True]
    overall = not failed
    return {
        "items": items,
        "rolling_segments": seg_rows,
        "segment_n": len(seg_rows),
        "segment_note": "N=3 < 30，不可用于调参" if len(seg_rows) == 3 else f"N={len(seg_rows)}",
        "mechanical_reference_warning": ref_warning,
        "overall_passed": overall,
        "failed_rules": failed,
        "stop_rule": None if overall else "R2-65：未通过验收，不上线、不调参、不换样本；原样存档",
    }
