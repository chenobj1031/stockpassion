"""A 50% 防守腿数据加载与便宜度/分位计算（v0.4 口径，只读 CSV）。

数据来源（来自分支 trae/agent-64eb732ecfa27282 / commit 776492f 的四份原始 CSV）：
- raw_levels.csv：H00300/H00852/H00922 全收益、000300/000852/000922 价格、
  成长组合（399673+000688 等权日再平衡）、周期组合（4 个中证行业等权日再平衡）、
  国债合成总回报；
- raw_valuation_pe_ttm.csv：中证 PE_TTM（H00300/H00852/H00922/000688/周期 4 行业调和）；
- raw_valuation_period_composite_sw.csv：申万 4 行业周期组合 PB/DP；
- raw_yield_10y.csv：10 年国债收益率。

口径写死：分位窗口过去 5 个自然年，最少 3 个自然年且窗口内有效观测 >= 500；
不插值、不回填、不估算；缺失标“查不到”。
"""

from __future__ import annotations

import bisect
import csv
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Mapping, Sequence

from stockpassion import judgment_gate as JG

from . import config as C
from .common import parse_day, sha256_file, shift_years

ASSET_SPECS: dict[str, dict[str, Any]] = {
    "hs300": {
        "name": "沪深300", "code_order": 0,
        "return_col": "H00300_total_return", "price_col": "000300_price",
        "return_basis": "total_return", "return_basis_label": "全收益（H00300_total_return）",
        "understates_return": False,
        "pe_col": "H00300_PE_TTM", "pb_col": None,
        "main_name": "PE_TTM 5年分位",
    },
    "zz1000": {
        "name": "中证1000", "code_order": 1,
        "return_col": "H00852_total_return", "price_col": "000852_price",
        "return_basis": "total_return", "return_basis_label": "全收益（H00852_total_return）",
        "understates_return": False,
        "pe_col": "H00852_PE_TTM", "pb_col": None,
        "main_name": "PE_TTM 5年分位",
    },
    "hongli": {
        "name": "红利", "code_order": 2,
        "return_col": "H00922_total_return", "price_col": "000922_price",
        "return_basis": "total_return", "return_basis_label": "全收益（H00922_total_return）",
        "understates_return": False,
        "pe_col": "H00922_PE_TTM", "pb_col": None,
        "main_name": "股息率分位（高=便宜）",
    },
    "growth": {
        "name": "成长", "code_order": 3,
        "return_col": "growth_composite_price", "price_col": "growth_composite_price",
        "return_basis": "price_index", "return_basis_label": "价格指数（全收益序列查不到）",
        "understates_return": True,
        "understatement_note": "不含分红、收益被低估",
        "pe_col": None, "pb_col": None,
        "main_name": "PS/估值分位",
    },
    "cycle": {
        "name": "周期", "code_order": 4,
        "return_col": "period_composite_price", "price_col": "period_composite_price",
        "return_basis": "price_index", "return_basis_label": "价格指数（全收益序列查不到）",
        "understates_return": True,
        "understatement_note": "不含分红、收益被低估",
        "pe_col": "period_composite_PE_TTM", "pb_col": "period_composite_PB",
        "main_name": "PB 5年分位",
    },
    "bond": {
        "name": "国债", "code_order": 5,
        "return_col": "bond_synthetic_tr", "price_col": "bond_synthetic_tr",
        "return_basis": "synthetic_total_return", "return_basis_label": "国债合成总回报（bond_synthetic_tr）",
        "understates_return": False,
        "pe_col": None, "pb_col": None,
        "main_name": "10年国债收益率5年分位（高=便宜）",
    },
}

# 主指标名称与“主指标缺失时”的说明。区分两类替代：
# - 规则批准的主动替代（成长/周期/红利有已拍板替代顺序）照旧，结果 basis 以“替代:”标注；
# - 主指标数据缺失时不得静默降级到未批准替代（尤其沪深300/中证1000 的 3 年回撤只是候选未批准），
#   整档标记“数据不全、不能判”、不建仓，并把缺失指标/日期/退出排名品种写进账本与报告。
PRIMARY_INDICATOR_LABELS: dict[str, str] = {
    "hs300": "PE_TTM 5年分位",
    "zz1000": "PE_TTM 5年分位",
    "hongli": "股息率分位（主指标历史查不到；已批准替代顺序：PE/PB→3年回撤）",
    "growth": "PS/估值分位（主指标历史查不到；已批准替代：3年回撤）",
    "cycle": "PB 5年分位（已批准替代顺序：PE_TTM→3年回撤）",
    "bond": "10年国债收益率5年分位",
}
MISSING_POLICY_NOTES: dict[str, str] = {
    "hs300": "主指标 PE_TTM 缺失；3 年回撤只是候选备选、未获批准，不做静默降级",
    "zz1000": "主指标 PE_TTM 缺失；3 年回撤只是候选备选、未获批准，不做静默降级",
    "hongli": "已批准替代链（PE_TTM→3年回撤）均缺失，退出排名",
    "growth": "已批准替代（3年回撤）缺失，退出排名",
    "cycle": "主指标 PB 及已批准替代链（PE_TTM→3年回撤）均缺失，退出排名",
    "bond": "主指标 10 年国债收益率分位缺失；无替代指标，退出排名",
}


BENCHMARK_RETURN_AUDIT: dict[str, dict[str, Any]] = {
    "H00300": {
        "name": "沪深300全收益", "current_usage": "A 腿唯一基准 + v2 主基准",
        "total_return_available": True, "total_return_series": "H00300_total_return",
        "used_basis": "total_return", "note": "当前基准使用全收益序列，不是价格指数",
    },
    "H00922": {
        "name": "中证红利全收益", "current_usage": "v2 硬失败对照（R2-64）",
        "total_return_available": True, "total_return_series": "H00922_total_return",
        "used_basis": "total_return", "note": "当前使用全收益序列，不是价格指数",
    },
    "H00985": {
        "name": "中证全指全收益", "current_usage": "当前 A/v2 模拟盘基准配置未使用（H00985 为 v1 旧基准）",
        "total_return_available": None, "total_return_series": None,
        "used_basis": "查不到",
        "note": "当前 paper 数据 raw_levels.csv 无 H00985 序列；官方中证指数全收益接口历史可得（docs 记录 2023-2026 共 960 行），但 2021-2026 全序列未加载，按查不到处理，不估算",
        "status": "查不到",
    },
}


def _clean_float(x: Any) -> float | None:
    if x is None:
        return None
    text = str(x).strip()
    if text == "":
        return None
    try:
        return float(text)
    except ValueError:
        return None


def percentile_series(
    values: Mapping[str, float],
    *,
    invert: bool = False,
    min_years: int = C.A_PERCENTILE_MIN_YEARS,
    min_obs: int = C.A_PERCENTILE_MIN_OBS,
    max_years: int = C.A_PERCENTILE_MAX_YEARS,
) -> dict[str, float]:
    """日度分位：窗口内 <= 当日值观测数 / 窗口观测总数 × 100%；invert 后统一为低=便宜。"""
    dates = sorted(values)
    out: dict[str, float] = {}
    if not dates:
        return out
    first = parse_day(dates[0])
    if first is None:
        return out
    for i, d in enumerate(dates):
        t = parse_day(d)
        if t is None or t < shift_years(first, min_years):
            continue
        start = shift_years(t, -max_years)
        lo = bisect.bisect_left(dates, start.isoformat())
        window = [values[dates[j]] for j in range(lo, i + 1) if values.get(dates[j]) is not None]
        if len(window) < min_obs:
            continue
        cur = values[d]
        cnt = sum(1 for v in window if v <= cur)
        pct = 100.0 * cnt / len(window)
        out[d] = 100.0 - pct if invert else pct
    return out


def drawdown_3y_series(prices: Mapping[str, float], years: int = C.A_DRAWDOWN_YEARS) -> dict[str, float]:
    """回撤_t = 1 - 价格_t / 过去 3 个自然年最高价_t；至少需要 3 年价格历史。"""
    dates = sorted(prices)
    out: dict[str, float] = {}
    if not dates:
        return out
    first = parse_day(dates[0])
    if first is None:
        return out
    for i, d in enumerate(dates):
        t = parse_day(d)
        if t is None or t < shift_years(first, years):
            continue
        start = shift_years(t, -years)
        lo = bisect.bisect_left(dates, start.isoformat())
        window = [prices[dates[j]] for j in range(lo, i + 1) if prices.get(dates[j]) is not None]
        if not window:
            continue
        mx = max(window)
        if mx <= 0:
            continue
        out[d] = 1.0 - prices[d] / mx
    return out


def sma_series(prices: Mapping[str, float], window: int) -> dict[str, float]:
    dates = sorted(d for d in prices if prices.get(d) is not None)
    out: dict[str, float] = {}
    for i in range(window - 1, len(dates)):
        vals = [prices[dates[j]] for j in range(i - window + 1, i + 1)]
        out[dates[i]] = sum(vals) / window
    return out


@dataclass
class AMarketData:
    calendar: list[str]
    levels: dict[str, dict[str, float]]
    prices: dict[str, dict[str, float]]
    cheapness: dict[str, dict[str, float]]
    ma60: dict[str, dict[str, float]]
    ma99: dict[str, dict[str, float]]
    data_notes: dict[str, Any] = field(default_factory=dict)
    data_gaps: list[dict[str, str]] = field(default_factory=list)
    file_hashes: dict[str, str] = field(default_factory=dict)
    data_as_of: str | None = None

    # ---------- 指标/排名 ----------
    def indicator(self, asset: str, day: str) -> dict[str, Any] | None:
        """返回某品种当日便宜度（统一低=便宜）及口径标注。

        只有规则批准的替代顺序（红利 PE/PB→3年回撤、成长 3年回撤、周期 PE→3年回撤）才回退；
        沪深300/中证1000 主指标 PE_TTM 缺失时返回 None（不静默退回未批准的 3 年回撤），
        由 snapshot()/ALeg 标记为“数据不全、不能判”。
        """
        # 落在估值字段起始日之前：不能判，不用任何序列/默认值顶替
        if JG.check_field_start("valuation", day).cannot_judge:
            return None
        if asset == "hs300":
            v = self.cheapness.get("hs300", {}).get(day)
            if v is not None:
                return {"cheapness": v, "basis": "PE_TTM 5年分位", "substitute": False, "main": True}
            return None
        if asset == "zz1000":
            v = self.cheapness.get("zz1000", {}).get(day)
            if v is not None:
                return {"cheapness": v, "basis": "PE_TTM 5年分位", "substitute": False, "main": True}
            return None
        if asset == "hongli":
            # 主指标股息率历史查不到；替代顺序 PE/PB（PB 缺，实际 PE_TTM）→ 3 年回撤
            v = self.cheapness.get("hongli", {}).get(day)
            if v is not None:
                return {"cheapness": v, "basis": "替代:PE_TTM 5年分位", "substitute": True, "main": False}
            v = self.cheapness.get("hongli_dd", {}).get(day)
            if v is not None:
                return {"cheapness": v, "basis": "替代:3年回撤5年分位", "substitute": True, "main": False}
            return None
        if asset == "growth":
            v = self.cheapness.get("growth_dd", {}).get(day)
            if v is not None:
                return {"cheapness": v, "basis": "替代:3年回撤5年分位", "substitute": True, "main": False}
            return None
        if asset == "cycle":
            v = self.cheapness.get("cycle_pb", {}).get(day)
            if v is not None:
                return {"cheapness": v, "basis": "PB 5年分位", "substitute": False, "main": True}
            v = self.cheapness.get("cycle", {}).get(day)
            if v is not None:
                return {"cheapness": v, "basis": "替代:PE_TTM 5年分位", "substitute": True, "main": False}
            v = self.cheapness.get("cycle_dd", {}).get(day)
            if v is not None:
                return {"cheapness": v, "basis": "替代:3年回撤5年分位", "substitute": True, "main": False}
            return None
        if asset == "bond":
            v = self.cheapness.get("bond", {}).get(day)
            if v is not None:
                return {"cheapness": v, "basis": "10年收益率5年分位(高=便宜)", "substitute": False, "main": True}
            return None
        raise KeyError(asset)

    def ranking(self, day: str, held: set[str] | None = None) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for asset, spec in ASSET_SPECS.items():
            ind = self.indicator(asset, day)
            if ind is None:
                continue
            rows.append({
                "asset": asset, "name": spec["name"], "code_order": spec["code_order"],
                "cheapness": ind["cheapness"], "basis": ind["basis"],
                "substitute": ind["substitute"], "main": ind["main"],
                "held": bool(held and asset in held),
            })
        # v0.4 §5.2.4：分位低优先；主指标优先；维持原持有；代码顺序
        rows.sort(key=lambda r: (
            r["cheapness"],
            0 if r["main"] else 1,
            0 if r["held"] else 1,
            r["code_order"],
        ))
        return rows

    def missing_primary_detail(self, asset: str, day: str) -> dict[str, Any]:
        """主指标（或已批准替代链）缺失时的明细：指标、日期、退出排名、规则依据。"""
        spec = ASSET_SPECS[asset]
        return {
            "asset": asset, "name": spec["name"], "status": "数据不全、不能判",
            "reason_code": JG.REASON_PRIMARY_INDICATOR_MISSING,
            "missing_indicator": PRIMARY_INDICATOR_LABELS[asset],
            "missing_date": day,
            "exit_ranking": True,
            "note": MISSING_POLICY_NOTES[asset],
        }

    def snapshot(self, day: str, held: set[str] | None = None) -> dict[str, Any]:
        # 闸门 1：落在估值字段起始日之前 -> 统一不能判（不得用替代/默认值顶替）
        before_gate = JG.check_field_start("valuation", day, scope="a_leg_snapshot")
        if before_gate.cannot_judge:
            missing_primary = []
            for a in ASSET_SPECS:
                detail = self.missing_primary_detail(a, day)
                detail.update({
                    "status": "数据不全、不能判",
                    "reason_code": before_gate.reason_code,
                    "field": before_gate.field,
                    "field_start": before_gate.field_start,
                    "note": before_gate.reason,
                })
                missing_primary.append(detail)
            return {
                "signal_date": day,
                "can_judge": False,
                "judgment": "数据不全、不能判",
                "reason_code": before_gate.reason_code,
                "reason": before_gate.reason,
                "gate": before_gate.to_dict(),
                "rankable": [],
                "rankable_count": 0,
                "top4": [],
                "avg_cheapness": None,
                "mixed_basis": False,
                "basis_label": "数据不全、不能判",
                "triggered_tier": None,
                "missing_primary": missing_primary,
                "exited_ranking": [m["asset"] for m in missing_primary],
                "missing_assets": [
                    {"asset": m["asset"], "name": m["name"], "status": m["status"],
                     "missing_indicator": m["missing_indicator"], "missing_date": m["missing_date"]}
                    for m in missing_primary
                ],
            }
        rank = self.ranking(day, held)
        missing_primary = [
            self.missing_primary_detail(a, day)
            for a in ASSET_SPECS if self.indicator(a, day) is None
        ]
        if not missing_primary:
            top4 = rank[:4]
            avg = sum(x["cheapness"] for x in top4) / len(top4) if top4 else None
            mixed = any(x["substitute"] for x in top4) if top4 else False
            triggered: int | None = 0
            if avg is not None:
                for threshold, tier in sorted(C.A_LADDER_TIERS, key=lambda x: x[0]):
                    if avg <= threshold + 1e-9:
                        triggered = tier
                        break
            judgment = "ok"
            basis_label = "混合口径（含替代，非主指标）" if mixed else "主指标平均分位"
            gate = JG.ok()
            reason_code = None
            reason = None
        else:
            # 闸门 2：主指标缺失 -> 统一不能判；不产出档位、不产出数量
            reason = "主指标缺失：" + "；".join(
                f"{m['name']}缺{m['missing_indicator']}（{m['missing_date']}）"
                for m in missing_primary
            )
            gate = JG.gate_primary_missing(
                reason, scope="a_leg_snapshot",
                missing_assets=[m["asset"] for m in missing_primary],
            )
            top4 = []
            avg = None
            mixed = False
            triggered = None
            judgment = "数据不全、不能判"
            basis_label = "数据不全、不能判"
            reason_code = gate.reason_code
        return {
            "signal_date": day,
            "can_judge": gate.can_judge,
            "judgment": judgment,
            "reason_code": reason_code,
            "reason": reason,
            "gate": gate.to_dict(),
            "rankable": rank,
            "rankable_count": len(rank),
            "top4": top4,
            "avg_cheapness": avg,
            "mixed_basis": mixed,
            "basis_label": basis_label,
            "triggered_tier": triggered,
            "missing_primary": missing_primary,
            "exited_ranking": [m["asset"] for m in missing_primary],
            "missing_assets": [
                {"asset": m["asset"], "name": m["name"], "status": m["status"],
                 "missing_indicator": m["missing_indicator"], "missing_date": m["missing_date"]}
                for m in missing_primary
            ],
        }

    def return_basis_report(self, start: str = "2021-01-04", end: str | None = None) -> dict[str, Any]:
        """各品种收益口径、全收益/价格差额；拿不到全收益的显式标注“不含分红、收益被低估”。"""
        end = end or (self.calendar[-1] if self.calendar else None)
        assets: dict[str, Any] = {}
        for asset, spec in ASSET_SPECS.items():
            lv = self.levels.get(asset, {})
            pr = self.prices.get(asset, {})
            dates = [d for d in sorted(lv) if (start <= d) and (end is None or d <= end) and d in pr]
            total_available = spec["return_basis"] in ("total_return", "synthetic_total_return")
            price_available = spec["price_col"] != spec["return_col"]
            diff_pp = None
            tr_pct = pv_pct = None
            diff_status = "查不到"
            if dates:
                a, b = dates[0], dates[-1]
                if total_available and lv.get(a) and lv.get(b):
                    tr_pct = round((lv[b] / lv[a] - 1.0) * 100.0, 2)
                if spec["return_basis"] == "price_index" and lv.get(a) and lv.get(b):
                    pv_pct = round((lv[b] / lv[a] - 1.0) * 100.0, 2)
                elif price_available and pr.get(a) and pr.get(b):
                    pv_pct = round((pr[b] / pr[a] - 1.0) * 100.0, 2)
                if tr_pct is not None and pv_pct is not None:
                    diff_pp = round(tr_pct - pv_pct, 2)
                    diff_status = "ok"
            entry: dict[str, Any] = {
                "name": spec["name"],
                "used_return_col": spec["return_col"],
                "price_col": spec["price_col"],
                "return_basis": spec["return_basis"],
                "return_basis_label": spec["return_basis_label"],
                "understates_return": bool(spec["understates_return"]),
                "period": [start, dates[-1] if dates else None],
                "total_return_pct": tr_pct,
                "price_return_pct": pv_pct,
                "total_minus_price_pp": diff_pp,
                "diff_status": diff_status,
                "note": "",
            }
            if spec["understates_return"]:
                entry["warning"] = "不含分红、收益被低估"
                entry["note"] = "全收益序列查不到；全收益与价格差额查不到；不估算、不用股息率硬凑。"
            elif spec["return_basis"] == "total_return":
                entry["note"] = "持仓与基准统一用全收益；均线/回撤仍按规则用价格指数。"
            else:
                entry["note"] = "国债使用合成总回报；无独立价格指数序列，差额查不到。"
            assets[asset] = entry
        return {
            "period_start": start,
            "period_end": end,
            "assets": assets,
            "benchmarks": BENCHMARK_RETURN_AUDIT,
            "warning_phrase": "不含分红、收益被低估",
        }

    def month_first_dates(self, start: str, end: str | None = None) -> list[str]:
        months: dict[str, str] = {}
        for d in self.calendar:
            if d < start or (end is not None and d > end):
                continue
            months.setdefault(d[:7], d)
        return [months[m] for m in sorted(months)]

    def month_end_dates(self, start: str, end: str | None = None) -> list[str]:
        months: dict[str, str] = {}
        for d in self.calendar:
            if d < start or (end is not None and d > end):
                continue
            months[d[:7]] = d
        return [months[m] for m in sorted(months)]

    # ---------- 加载 ----------
    @classmethod
    def from_raw_dir(cls, raw_dir: Path | str) -> "AMarketData":
        raw_path = Path(raw_dir)
        def read_csv(name: str) -> list[dict[str, str]]:
            with (raw_path / name).open("r", encoding="utf-8-sig", newline="") as f:
                return list(csv.DictReader(f))

        levels_rows = read_csv("raw_levels.csv")
        calendar = sorted(
            r["date"] for r in levels_rows
            if _clean_float(r.get("H00300_total_return")) is not None
        )
        cal_set = set(calendar)
        levels: dict[str, dict[str, float]] = {a: {} for a in ASSET_SPECS}
        prices: dict[str, dict[str, float]] = {a: {} for a in ASSET_SPECS}
        for asset, spec in ASSET_SPECS.items():
            rc, pc = spec["return_col"], spec["price_col"]
            for r in levels_rows:
                d = r["date"]
                if d not in cal_set:
                    continue
                rv = _clean_float(r.get(rc))
                if rv is not None:
                    levels[asset][d] = rv
                pv = _clean_float(r.get(pc))
                if pv is not None:
                    prices[asset][d] = pv

        gaps: list[dict[str, str]] = []
        pe_rows = read_csv("raw_valuation_pe_ttm.csv")
        pe: dict[str, dict[str, float]] = {a: {} for a in ASSET_SPECS}
        non_trading = 0
        pe_dates: set[str] = set()
        for r in pe_rows:
            d = r["date"]
            pe_dates.add(d)
            if d not in cal_set:
                non_trading += 1
                continue
            for asset, spec in ASSET_SPECS.items():
                col = spec.get("pe_col")
                if not col:
                    continue
                v = _clean_float(r.get(col))
                if v is not None:
                    pe[asset][d] = v
        if non_trading:
            gaps.append({
                "item": "中证 PE_TTM 非交易日行", "status": "已剔除不插值",
                "detail": f"原始 {len(pe_rows)} 行含 {non_trading} 个非交易日行，已按 H00300 日历剔除。",
            })

        pb_rows = read_csv("raw_valuation_period_composite_sw.csv")
        pb_cycle: dict[str, float] = {}
        for r in pb_rows:
            d = r["date"]
            if d in cal_set:
                v = _clean_float(r.get("period_composite_PB"))
                if v is not None:
                    pb_cycle[d] = v

        yield_rows = read_csv("raw_yield_10y.csv")
        yield_10y: dict[str, float] = {}
        for r in yield_rows:
            d = r["date"]
            if d in cal_set:
                v = _clean_float(r.get("china_10y_yield_pct"))
                if v is not None:
                    yield_10y[d] = v

        drawdowns = {a: drawdown_3y_series(prices[a]) for a in ASSET_SPECS}
        ma60 = {a: sma_series(prices[a], 60) for a in ASSET_SPECS}
        ma99 = {a: sma_series(prices[a], 99) for a in ASSET_SPECS}
        cheapness: dict[str, dict[str, float]] = {
            "hs300": percentile_series(pe["hs300"]),
            "zz1000": percentile_series(pe["zz1000"]),
            "hongli": percentile_series(pe["hongli"]),
            "cycle": percentile_series(pe["cycle"]),
            "cycle_pb": percentile_series(pb_cycle),
            "bond": percentile_series(yield_10y, invert=True),
            "growth_dd": percentile_series(drawdowns["growth"], invert=True),
            "hongli_dd": percentile_series(drawdowns["hongli"], invert=True),
            "cycle_dd": percentile_series(drawdowns["cycle"], invert=True),
            "hs300_dd": percentile_series(drawdowns["hs300"], invert=True),
            "zz1000_dd": percentile_series(drawdowns["zz1000"], invert=True),
        }
        hashes = {
            name: sha256_file(raw_path / name)
            for name in ("raw_levels.csv", "raw_valuation_pe_ttm.csv",
                         "raw_valuation_period_composite_sw.csv", "raw_yield_10y.csv")
        }
        data_as_of = calendar[-1] if calendar else None
        notes = {
            "source_branch": "trae/agent-64eb732ecfa27282",
            "source_commit": "776492f3390e89f84817670cbdbbc504331d6bf5",
            "calendar_days": len(calendar),
            "data_start": calendar[0] if calendar else None,
            "data_as_of": data_as_of,
            "pe_raw_rows": len(pe_rows),
            "pe_non_trading_rows_removed": non_trading,
            "percentile_window": "过去5个自然年，最少3个自然年且窗口内有效观测>=500",
            "no_interpolation": True,
        }
        basis_audit = cls(
            calendar=calendar, levels=levels, prices=prices, cheapness=cheapness,
            ma60=ma60, ma99=ma99, data_notes=notes, data_gaps=gaps,
            file_hashes=hashes, data_as_of=data_as_of,
        ).return_basis_report(start="2021-01-04", end=data_as_of)
        notes["return_basis"] = basis_audit
        for asset, entry in basis_audit["assets"].items():
            if entry["understates_return"]:
                gaps.append({
                    "item": f"{entry['name']}收益口径（价格指数）",
                    "status": "不含分红、收益被低估",
                    "detail": "全收益序列查不到；全收益与价格差额查不到；不估算、不用股息率硬凑。",
                })
            elif entry["return_basis"] == "total_return":
                gaps.append({
                    "item": f"{entry['name']}全收益/价格差额",
                    "status": "全收益可用（已采用全收益）",
                    "detail": f"{entry['period'][0]}~{entry['period'][1]}：全收益 {entry['total_return_pct']}% vs 价格指数 {entry['price_return_pct']}%，差额 +{entry['total_minus_price_pp']}pp。",
                })
            else:
                gaps.append({
                    "item": f"{entry['name']}全收益/价格差额",
                    "status": "查不到（国债合成总回报，无独立价格指数）",
                    "detail": entry["note"],
                })
        gaps.extend([
            {"item": "基准 H00300 口径", "status": "全收益（已采用）",
             "detail": "raw_levels.csv H00300_total_return；不是价格指数 000300_price。"},
            {"item": "基准 H00922 口径", "status": "全收益（已采用）",
             "detail": "raw_levels.csv H00922_total_return；不是价格指数 000922_price。"},
            {"item": "基准 H00985 口径", "status": "查不到",
             "detail": "当前 A/v2 基准配置不使用 H00985（v1 旧基准）；paper raw_levels 无 H00985 序列，2021-2026 全序列查不到，不估算。"},
            {"item": "红利股息率", "status": "查不到",
             "detail": "2018-2026 全缺；按已拍板替代顺序用 PE_TTM 5年分位（替代，非主指标）。"},
            {"item": "成长 PS/组合估值", "status": "查不到",
             "detail": "创业板50/组合估值历史查不到；按已拍板顺序用 3 年价格回撤（替代，非主指标）。"},
            {"item": "周期 PB", "status": "2024-12-13 前不足 3 年",
             "detail": "申万四行业 PB 2021-12-13 起；此前用 PE_TTM 5年分位、再不行用 3 年回撤（替代，非主指标）。"},
            {"item": "A 交易成本/现金收益", "status": "已按使用者拍板口径",
             "detail": C.A_COST_SCHEDULE_NOTE + "；" + C.A_CASH_INTEREST_NOTE},
        ])
        return cls(
            calendar=calendar, levels=levels, prices=prices, cheapness=cheapness,
            ma60=ma60, ma99=ma99, data_notes=notes, data_gaps=gaps,
            file_hashes=hashes, data_as_of=data_as_of,
        )

    @classmethod
    def from_parts(
        cls,
        *,
        calendar: Sequence[str],
        levels: Mapping[str, Mapping[str, float]],
        prices: Mapping[str, Mapping[str, float]] | None = None,
        cheapness: Mapping[str, Mapping[str, float]] | None = None,
        ma60: Mapping[str, Mapping[str, float]] | None = None,
        ma99: Mapping[str, Mapping[str, float]] | None = None,
    ) -> "AMarketData":
        """测试用构造器：直接传入已算好的序列，不伪造外部报文解析。"""
        prices_full = {a: dict((prices or {}).get(a, levels.get(a, {}))) for a in ASSET_SPECS}
        return cls(
            calendar=list(calendar),
            levels={a: dict(v) for a, v in levels.items()},
            prices=prices_full,
            cheapness={k: dict(v) for k, v in (cheapness or {}).items()},
            ma60={a: dict((ma60 or {}).get(a, {})) for a in ASSET_SPECS},
            ma99={a: dict((ma99 or {}).get(a, {})) for a in ASSET_SPECS},
            data_as_of=calendar[-1] if calendar else None,
        )
