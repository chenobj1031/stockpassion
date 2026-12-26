"""模拟盘两条腿持仓市值重估（mark-to-market）。

只改市值与净值口径：
- 持仓数量、成本、成交记录、现金一律不动；
- 不产生任何模拟成交，也不触发任何买卖判定（本模块不调用规则引擎）；
- 估值日取“不晚于请求日的最近一个交易日”（周末/休市不拿当天没有的价格硬算）；
- 某只持仓取不到当日收盘价：按系统级“不能判”闸门处理（原因码
  primary_indicator_missing），标出哪只、哪一天缺，不用旧价或估算顶替；
  其他持仓照常重估，该腿与组合的总市值/总净值标查不到，并给出缺口只数。

价格来源（全部只读）：
- v2 进攻腿个股持仓：value_market.db 的 raw_bars.close（mode=ro）；
- A 防守腿品种持仓：tests/fixtures/paper_trading/raw/raw_levels.csv 中
  ASSET_SPECS 对应的 levels 序列（与 A 腿引擎 _position_value 同口径）。

账本只做加法：写入顶层 valuation_date / last_trade_date、valuation 明细块，
并更新顶层 combined 的市值/净值口径；历史 daily 行、initial_build、journal、
trades、现金、持仓数量与成本均不改。
"""

from __future__ import annotations

import argparse
import copy
import csv
import datetime as dt
import json
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(_ROOT / "src"), str(_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from stockpassion import judgment_gate as JG

from . import config as C
from .common import dec, money
from .data_a import ASSET_SPECS
from .store import load_state, save_state

METHOD = "mark_to_market_close"
DEFAULT_RAW_DIR = C.repo_root() / "tests" / "fixtures" / "paper_trading" / "raw"


def _calendar_files(calendar_dir: Path | None = None) -> list[Path]:
    base = Path(calendar_dir) if calendar_dir is not None else Path(__file__).resolve().parent
    return sorted(base.glob("trading_calendar_*.json"))


def _load_calendar_days(calendar_dir: Path | None = None) -> tuple[list[str], set[int]]:
    days: set[str] = set()
    years: set[int] = set()
    for path in _calendar_files(calendar_dir):
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        year = doc.get("calendar_year")
        if year is None:
            stem = path.stem.split("_")[-1]
            year = int(stem) if stem.isdigit() else None
        if year is not None:
            years.add(int(year))
        for item in doc.get("trading_days", []):
            day = item.get("date") if isinstance(item, dict) else item
            if day:
                days.add(str(day)[:10])
    return sorted(days), years


def _db_latest_day(db_path: Path | None, requested_day: str) -> str | None:
    if db_path is None or not Path(db_path).exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT MAX(trade_date) FROM raw_bars WHERE trade_date <= ?",
                (requested_day,),
            ).fetchone()
        finally:
            conn.close()
        return row[0] if row and row[0] else None
    except sqlite3.Error:
        return None


def resolve_valuation_date(
    requested_day: str,
    *,
    db_path: Path | None = None,
    calendar_dir: Path | None = None,
) -> dict[str, Any]:
    """把请求日解析为最近一个交易日；非交易日不拿当天没有的价格硬算。

    优先使用官方交易日历（paper_trading/trading_calendar_*.json）；
    日历未覆盖或取不到时回退到库内 raw_bars 中 <= 请求日的最大日期；
    仍取不到则 valuation_date=None（查不到，不猜）。
    """
    day = dt.date.fromisoformat(str(requested_day)[:10]).isoformat()
    trading_days, covered_years = _load_calendar_days(calendar_dir)
    requested_year = int(day[:4])
    is_trading_day: bool | None
    if requested_year in covered_years:
        is_trading_day = day in set(trading_days)
    else:
        is_trading_day = None

    candidates = [d for d in trading_days if d <= day]
    valuation_date = max(candidates) if candidates else None
    source = "paper_trading/trading_calendar_*.json"
    if valuation_date is None:
        valuation_date = _db_latest_day(db_path, day)
        if valuation_date is not None:
            source = "value_market.db raw_bars 最近交易日"
    next_trading_day = None
    if valuation_date is not None:
        later = [d for d in trading_days if d > valuation_date]
        next_trading_day = min(later) if later else None
    return {
        "requested_date": day,
        "valuation_date": valuation_date,
        "is_trading_day": is_trading_day,
        "is_non_trading_day": (is_trading_day is False) if is_trading_day is not None else None,
        "next_trading_day": next_trading_day,
        "source": source,
    }


def find_last_trade_date(state: dict[str, Any]) -> str | None:
    """从账本里已记录的成交明细找最后成交日；没有成交记录就返回 None（不猜）。"""
    dates: list[str] = []

    def _collect(trades: Any, date_hint: Any = None) -> None:
        if not isinstance(trades, list):
            return
        for trade in trades:
            if not isinstance(trade, dict):
                continue
            d = trade.get("date") or trade.get("trade_date") or date_hint
            if d:
                dates.append(str(d)[:10])

    initial = state.get("initial_build") if isinstance(state.get("initial_build"), dict) else {}
    if isinstance(initial.get("v2"), dict):
        _collect(initial["v2"].get("trades"), initial.get("date"))
    if isinstance(initial.get("a"), dict):
        _collect(initial["a"].get("trades"), initial.get("date"))
    daily = state.get("daily") if isinstance(state.get("daily"), list) else []
    for row in daily:
        if not isinstance(row, dict):
            continue
        for leg_key in ("v2", "v2_leg", "a", "a_leg"):
            leg = row.get(leg_key)
            if isinstance(leg, dict):
                _collect(leg.get("trades"), row.get("date"))
    journal = state.get("journal") if isinstance(state.get("journal"), list) else []
    for entry in journal:
        if not isinstance(entry, dict):
            continue
        try:
            executed = int(entry.get("trades_executed") or 0)
        except (TypeError, ValueError):
            executed = 0
        if executed > 0 and entry.get("date"):
            dates.append(str(entry["date"])[:10])
    return max(dates) if dates else None


def load_v2_closes(db_path: Path | str | None, day: str, codes: list[str]) -> dict[str, float]:
    """只读 value_market.db raw_bars，取指定交易日收盘价。缺失/空值不入结果。"""
    if not codes:
        return {}
    path = Path(db_path) if db_path is not None else C.VALUE_MARKET_DB_PATH
    if not path.exists():
        return {}
    placeholders = ",".join("?" for _ in codes)
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                f"SELECT code, close FROM raw_bars WHERE trade_date = ? AND code IN ({placeholders})",
                [day, *codes],
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return {}
    out: dict[str, float] = {}
    for code, close in rows:
        try:
            if close is not None and float(close) > 0:
                out[str(code)] = float(close)
        except (TypeError, ValueError):
            continue
    return out


def load_a_levels(raw_dir: Path | str | None, day: str) -> dict[str, float]:
    """只读 raw_levels.csv 中指定交易日的 A 腿品种 levels 序列值。"""
    path = (Path(raw_dir) if raw_dir is not None else DEFAULT_RAW_DIR) / "raw_levels.csv"
    if not path.exists():
        return {}
    out: dict[str, float] = {}
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                if row.get("date") != day:
                    continue
                for asset, spec in ASSET_SPECS.items():
                    raw = (row.get(spec["return_col"]) or "").strip()
                    if not raw:
                        continue
                    try:
                        out[asset] = float(raw)
                    except ValueError:
                        continue
                break
    except OSError:
        return {}
    return out


def _first_present(mapping: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _first_key_present(mapping: dict[str, Any], keys: tuple[str, ...],
                       default: Any = None) -> tuple[bool, Any]:
    for key in keys:
        if key in mapping:
            return True, mapping[key]
    return False, default


def _as_positions(raw: Any, key_field: str = "code") -> list[dict[str, Any]]:
    if isinstance(raw, dict):
        out: list[dict[str, Any]] = []
        for key, pos in raw.items():
            if isinstance(pos, dict):
                item = dict(pos)
                item.setdefault(key_field, key)
                out.append(item)
        return out
    if isinstance(raw, list):
        return [dict(p) for p in raw if isinstance(p, dict)]
    return []


def _shares_of(pos: dict[str, Any]) -> Any:
    for key in ("shares", "units", "quantity"):
        if key in pos and pos[key] is not None:
            return pos[key]
    return None


def _prev_market_value(pos: dict[str, Any]) -> float | None:
    for key in ("market_value", "mv", "value", "position_value"):
        if key in pos and pos[key] is not None:
            try:
                return float(pos[key])
            except (TypeError, ValueError):
                return None
    return None


def _prev_price(pos: dict[str, Any]) -> float | None:
    for key in ("price", "last_price", "close"):
        if key in pos and pos[key] is not None:
            try:
                return float(pos[key])
            except (TypeError, ValueError):
                return None
    return None


def _mark_value(shares: Any, price: float) -> float:
    return float(money(dec(shares) * dec(price)))


def _base_v2(state: dict[str, Any]) -> dict[str, Any]:
    val = state.get("valuation") if isinstance(state.get("valuation"), dict) else None
    vv = val.get("v2") if val and isinstance(val.get("v2"), dict) else {}
    daily = state.get("daily") if isinstance(state.get("daily"), list) else []
    last = daily[-1] if daily and isinstance(daily[-1], dict) else {}
    lv = last.get("v2") if isinstance(last.get("v2"), dict) else (
        last.get("v2_leg") if isinstance(last.get("v2_leg"), dict) else {})
    root = state.get("v2_leg") if isinstance(state.get("v2_leg"), dict) else {}
    positions_src = None
    for container in (vv, lv, root):
        if "positions" in container or "holdings" in container:
            positions_src = container.get("positions", container.get("holdings"))
            break
    positions = _as_positions(positions_src, "code")
    cash = _first_present(vv, ("cash",)) if "cash" in vv else _first_present(
        lv, ("cash", "cash_value")) if ("cash" in lv or "cash_value" in lv) else _first_present(
        root, ("cash", "cash_value"))
    has_mv, prev_mv = _first_key_present(vv, ("positions_value", "stock_value", "market_value",
                                              "positions_market_value", "holdings_value"))
    if not has_mv:
        has_mv, prev_mv = _first_key_present(lv, ("positions_value", "stock_value", "market_value",
                                                  "positions_market_value", "holdings_value"))
    if not has_mv:
        has_mv, prev_mv = _first_key_present(root, ("positions_value", "stock_value", "market_value",
                                                    "positions_market_value", "holdings_value"))
    has_nav, prev_nav = _first_key_present(vv, ("total_nav", "nav", "equity", "total_value"))
    if not has_nav:
        has_nav, prev_nav = _first_key_present(lv, ("total_nav", "nav", "equity", "total_value"))
    if not has_nav:
        has_nav, prev_nav = _first_key_present(root, ("total_nav", "nav", "equity", "total_value"))
    has_ret, prev_ret = _first_key_present(vv, ("cumulative_return_pct", "total_return_pct", "return_pct"))
    if not has_ret:
        has_ret, prev_ret = _first_key_present(lv, ("cumulative_return_pct", "total_return_pct", "return_pct"))
    if not has_ret:
        has_ret, prev_ret = _first_key_present(root, ("cumulative_return_pct", "total_return_pct", "return_pct"))
    initial_cash = root.get("initial_cash")
    if initial_cash is None:
        initial_cash = C.V2_LEG_CAPITAL
    previous_date = (
        (val or {}).get("valuation_date")
        or state.get("valuation_date")
        or state.get("snapshot_date")
        or state.get("data_as_of")
    )
    return {
        "positions": positions, "cash": cash,
        "prev_positions_value": prev_mv if has_mv else None,
        "prev_total_nav": prev_nav if has_nav else None,
        "prev_return_pct": prev_ret if has_ret else None,
        "initial_cash": float(initial_cash),
        "previous_date": previous_date,
    }


def _base_a(state: dict[str, Any]) -> dict[str, Any]:
    val = state.get("valuation") if isinstance(state.get("valuation"), dict) else None
    av = val.get("a") if val and isinstance(val.get("a"), dict) else {}
    daily = state.get("daily") if isinstance(state.get("daily"), list) else []
    last = daily[-1] if daily and isinstance(daily[-1], dict) else {}
    la = last.get("a") if isinstance(last.get("a"), dict) else (
        last.get("a_leg") if isinstance(last.get("a_leg"), dict) else {})
    root = state.get("a_leg") if isinstance(state.get("a_leg"), dict) else {}
    positions_src = None
    for container in (av, la, root):
        if "positions" in container or "seats" in container or "holdings" in container:
            positions_src = container.get("positions", container.get("seats", container.get("holdings")))
            break
    positions = _as_positions(positions_src, "asset")
    for pos in positions:
        if "asset" not in pos:
            if "code" in pos:
                pos["asset"] = pos["code"]
            elif "name" in pos:
                pos["asset"] = pos["name"]
    def _pick(container: dict[str, Any], keys: tuple[str, ...]) -> tuple[bool, Any]:
        return _first_key_present(container, keys)
    has_cash, cash = _pick(av, ("cash",))
    if not has_cash:
        has_cash, cash = _pick(la, ("a_cash", "a_budget_cash", "cash"))
    if not has_cash:
        has_cash, cash = _pick(root, ("a_budget_cash", "cash"))
    has_mv, prev_mv = _pick(av, ("positions_value", "leg_value", "a_leg_value", "market_value"))
    if not has_mv:
        has_mv, prev_mv = _pick(la, ("a_leg_value", "positions_value", "leg_value", "market_value"))
    if not has_mv:
        has_mv, prev_mv = _pick(root, ("a_leg_value", "positions_value", "leg_value", "market_value"))
    has_nav, prev_nav = _pick(av, ("total_nav", "a_budget_nav", "nav"))
    if not has_nav:
        has_nav, prev_nav = _pick(la, ("a_budget_nav", "total_nav", "a_budget", "nav"))
    if not has_nav:
        has_nav, prev_nav = _pick(root, ("a_budget_nav", "total_nav", "nav"))
    has_ret, prev_ret = _pick(av, ("cumulative_return_pct", "budget_return_pct", "return_pct"))
    if not has_ret:
        has_ret, prev_ret = _pick(la, ("cumulative_return_pct", "budget_return_pct", "return_pct"))
    if not has_ret:
        has_ret, prev_ret = _pick(root, ("cumulative_return_pct", "budget_return_pct", "return_pct"))
    initial_budget = root.get("a_budget")
    if initial_budget is None:
        initial_budget = C.A_LEG_BUDGET
    previous_date = (
        (val or {}).get("valuation_date")
        or state.get("valuation_date")
        or state.get("snapshot_date")
        or state.get("data_as_of")
    )
    return {
        "positions": positions, "cash": cash if has_cash else None,
        "prev_positions_value": prev_mv if has_mv else None,
        "prev_total_nav": prev_nav if has_nav else None,
        "prev_return_pct": prev_ret if has_ret else None,
        "initial_budget": float(initial_budget),
        "previous_date": previous_date,
    }


def _missing_entry(leg: str, code: str, name: str, day: str, field: str,
                    detail: str) -> dict[str, Any]:
    return {
        "leg": leg,
        "code": code,
        "name": name or code,
        "missing_date": day,
        "missing_field": field,
        "reason_code": JG.REASON_PRIMARY_INDICATOR_MISSING,
        "reason_label": JG.REASON_LABELS[JG.REASON_PRIMARY_INDICATOR_MISSING],
        "reason": f"{day} 收盘价查不到：{code} {name or code}（{detail}）",
    }


def _gate_dict(gate: JG.JudgmentGate) -> dict[str, Any]:
    return gate.to_dict()


def revalue_state(
    state: dict[str, Any],
    *,
    valuation_date: str,
    db_path: Path | str | None = None,
    raw_dir: Path | str | None = None,
    requested_date: str | None = None,
    is_trading_day: bool | None = None,
    is_non_trading_day: bool | None = None,
    next_trading_day: str | None = None,
    date_source: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """纯函数：返回 (重估后的新账本副本, 重估报告)。不改入参、不写文件。"""
    new_state = copy.deepcopy(state)
    last_trade_date = find_last_trade_date(state)
    prev_valuation_date = (
        state.get("valuation_date")
        or (state.get("valuation", {}) or {}).get("valuation_date")
        or state.get("snapshot_date")
        or state.get("data_as_of")
    )

    # ---------- v2 进攻腿 ----------
    b2 = _base_v2(state)
    codes = [str(p.get("code")) for p in b2["positions"] if p.get("code")]
    closes2 = load_v2_closes(db_path, valuation_date, codes)
    v2_positions: list[dict[str, Any]] = []
    v2_missing: list[dict[str, Any]] = []
    v2_known_mv_sum = 0.0
    v2_known_change_sum = 0.0
    for pos in b2["positions"]:
        code = str(pos.get("code") or "")
        name = pos.get("name") or code
        shares = _shares_of(pos)
        prev_price = _prev_price(pos)
        prev_mv = _prev_market_value(pos)
        close = closes2.get(code)
        if close is None:
            new_pos = dict(pos)
            new_pos.update({
                "code": code,
                "shares": shares,
                "price": None,
                "last_price": None,
                "close": None,
                "market_value": None,
                "mv": None,
                "previous_price": prev_price,
                "previous_market_value": prev_mv,
                "price_change_amount": None,
                "price_unavailable": True,
                "missing_date": valuation_date,
                "missing_field": "close",
                "status": "cannot_judge",
                "reason_code": JG.REASON_PRIMARY_INDICATOR_MISSING,
            })
            v2_positions.append(new_pos)
            v2_missing.append(_missing_entry(
                "v2", code, name, valuation_date, "close",
                "value_market.db raw_bars 无该股当日收盘价",
            ))
            continue
        new_mv = _mark_value(shares, close) if shares is not None else 0.0
        change = round(new_mv - prev_mv, 2) if prev_mv is not None else None
        new_pos = dict(pos)
        new_pos.update({
            "code": code,
            "shares": shares,
            "price": close,
            "last_price": close,
            "market_value": new_mv,
            "mv": new_mv,
            "previous_price": prev_price,
            "previous_market_value": prev_mv,
            "price_change_amount": change,
            "price_unavailable": False,
        })
        if "close" in new_pos or "price" in pos:
            new_pos["close"] = close
        v2_positions.append(new_pos)
        v2_known_mv_sum = round(v2_known_mv_sum + new_mv, 2)
        if change is not None:
            v2_known_change_sum = round(v2_known_change_sum + change, 2)
    # 校验：数量必须原样保留（不交易、不拆股、不四舍五入改股数）
    for before, after in zip(b2["positions"], v2_positions):
        if _shares_of(before) != _shares_of(after):
            raise AssertionError(f"v2 重估不得改变持仓数量：{before.get('code')}")

    v2_cash = b2["cash"]
    if v2_missing:
        v2_positions_value = None
        v2_nav = None
        v2_ret = None
        v2_gate = JG.gate_primary_missing(
            f"{valuation_date} 有 {len(v2_missing)} 只持仓收盘价查不到，"
            f"不用旧价或估算顶替，其余持仓已按收盘价重估："
            + "、".join(f"{m['code']} {m['name']}" for m in v2_missing),
            scope="paper_trading_valuation:v2",
            missing=v2_missing, missing_count=len(v2_missing),
            valuation_date=valuation_date,
        )
    else:
        v2_positions_value = round(v2_known_mv_sum, 2) if b2["positions"] else 0.0
        v2_nav = round(float(v2_cash or 0.0) + v2_positions_value, 2) if v2_cash is not None else None
        v2_ret = (round((v2_nav - b2["initial_cash"]) / b2["initial_cash"] * 100.0, 6)
                  if v2_nav is not None and b2["initial_cash"] else None)
        v2_gate = JG.ok(scope="paper_trading_valuation:v2", n=len(v2_positions),
                        valuation_date=valuation_date)
    if v2_nav is not None:
        for pos in v2_positions:
            if pos.get("market_value") is not None:
                pos["weight"] = pos["market_value"] / v2_nav if v2_nav else 0.0
    else:
        for pos in v2_positions:
            pos["weight"] = None
    v2_prev_mv = b2["prev_positions_value"]
    v2_change = (round(v2_positions_value - float(v2_prev_mv), 2)
                 if v2_positions_value is not None and v2_prev_mv is not None else None)
    v2_explained = (v2_change is not None and not v2_missing
                    and abs(v2_change - v2_known_change_sum) <= 0.01)
    v2_block = {
        "valuation_date": valuation_date,
        "previous_valuation_date": b2["previous_date"],
        "last_trade_date": last_trade_date,
        "positions_value": v2_positions_value,
        "known_positions_value": round(v2_known_mv_sum, 2),
        "previous_positions_value": v2_prev_mv,
        "positions_value_change_amount": v2_change,
        "price_change_sum": round(v2_known_change_sum, 2),
        "explained_by_price_change": v2_explained,
        "cash": v2_cash,
        "total_nav": v2_nav,
        "previous_total_nav": b2["prev_total_nav"],
        "total_nav_change_amount": (round(v2_nav - float(b2["prev_total_nav"]), 2)
                                    if v2_nav is not None and b2["prev_total_nav"] is not None else None),
        "cumulative_return_pct": v2_ret,
        "previous_cumulative_return_pct": b2["prev_return_pct"],
        "positions": v2_positions,
        "missing": v2_missing,
        "missing_count": len(v2_missing),
        "judgment_gate": _gate_dict(v2_gate),
    }

    # ---------- A 50% 防守腿 ----------
    ba = _base_a(state)
    levels = load_a_levels(raw_dir, valuation_date)
    a_positions: list[dict[str, Any]] = []
    a_missing: list[dict[str, Any]] = []
    a_known_mv_sum = 0.0
    a_known_change_sum = 0.0
    for pos in ba["positions"]:
        asset = str(pos.get("asset") or pos.get("code") or "")
        name = pos.get("name") or (ASSET_SPECS.get(asset, {}).get("name")) or asset
        units = _shares_of(pos)
        prev_price = _prev_price(pos)
        prev_mv = _prev_market_value(pos)
        level = levels.get(asset) if asset in ASSET_SPECS else None
        if level is None:
            new_pos = dict(pos)
            new_pos.update({
                "asset": asset,
                "units": units,
                "price": None,
                "last_price": None,
                "market_value": None,
                "mv": None,
                "previous_price": prev_price,
                "previous_market_value": prev_mv,
                "price_change_amount": None,
                "price_unavailable": True,
                "missing_date": valuation_date,
                "missing_field": "level",
                "status": "cannot_judge",
                "reason_code": JG.REASON_PRIMARY_INDICATOR_MISSING,
            })
            a_positions.append(new_pos)
            a_missing.append(_missing_entry(
                "a", asset, str(name), valuation_date, "level",
                "raw_levels.csv 无该品种当日序列值",
            ))
            continue
        new_mv = _mark_value(units, level) if units is not None else 0.0
        change = round(new_mv - prev_mv, 2) if prev_mv is not None else None
        new_pos = dict(pos)
        new_pos.update({
            "asset": asset,
            "units": units,
            "price": level,
            "last_price": level,
            "market_value": new_mv,
            "mv": new_mv,
            "previous_price": prev_price,
            "previous_market_value": prev_mv,
            "price_change_amount": change,
            "price_unavailable": False,
        })
        a_positions.append(new_pos)
        a_known_mv_sum = round(a_known_mv_sum + new_mv, 2)
        if change is not None:
            a_known_change_sum = round(a_known_change_sum + change, 2)
    for before, after in zip(ba["positions"], a_positions):
        if _shares_of(before) != _shares_of(after):
            raise AssertionError(f"A 腿重估不得改变持仓数量：{before.get('asset')}")

    a_cash = ba["cash"]
    if a_missing:
        a_positions_value = None
        a_nav = None
        a_ret = None
        a_gate = JG.gate_primary_missing(
            f"{valuation_date} 有 {len(a_missing)} 只品种收盘价查不到，"
            f"不用旧价或估算顶替，其余持仓已按收盘价重估："
            + "、".join(f"{m['code']} {m['name']}" for m in a_missing),
            scope="paper_trading_valuation:a",
            missing=a_missing, missing_count=len(a_missing),
            valuation_date=valuation_date,
        )
    else:
        a_positions_value = round(a_known_mv_sum, 2) if ba["positions"] else 0.0
        a_nav = round(float(a_cash or 0.0) + a_positions_value, 2) if a_cash is not None else None
        a_ret = (round((a_nav - ba["initial_budget"]) / ba["initial_budget"] * 100.0, 6)
                 if a_nav is not None and ba["initial_budget"] else None)
        a_gate = JG.ok(scope="paper_trading_valuation:a", n=len(a_positions),
                       valuation_date=valuation_date)
    if a_nav is not None:
        for pos in a_positions:
            if pos.get("market_value") is not None:
                pos["weight"] = pos["market_value"] / a_nav if a_nav else 0.0
    else:
        for pos in a_positions:
            pos["weight"] = None
    a_prev_mv = ba["prev_positions_value"]
    a_change = (round(a_positions_value - float(a_prev_mv), 2)
                if a_positions_value is not None and a_prev_mv is not None else None)
    a_explained = (a_change is not None and not a_missing
                   and abs(a_change - a_known_change_sum) <= 0.01)
    a_block = {
        "valuation_date": valuation_date,
        "previous_valuation_date": ba["previous_date"],
        "last_trade_date": last_trade_date,
        "positions_value": a_positions_value,
        "leg_value": a_positions_value,
        "known_positions_value": round(a_known_mv_sum, 2),
        "previous_positions_value": a_prev_mv,
        "positions_value_change_amount": a_change,
        "price_change_sum": round(a_known_change_sum, 2),
        "explained_by_price_change": a_explained,
        "cash": a_cash,
        "total_nav": a_nav,
        "a_budget_nav": a_nav,
        "previous_total_nav": ba["prev_total_nav"],
        "total_nav_change_amount": (round(a_nav - float(ba["prev_total_nav"]), 2)
                                    if a_nav is not None and ba["prev_total_nav"] is not None else None),
        "cumulative_return_pct": a_ret,
        "budget_return_pct": a_ret,
        "previous_cumulative_return_pct": ba["prev_return_pct"],
        "positions": a_positions,
        "missing": a_missing,
        "missing_count": len(a_missing),
        "judgment_gate": _gate_dict(a_gate),
    }

    # ---------- 组合层 ----------
    total_capital = state.get("total_capital")
    if total_capital is None:
        total_capital = (state.get("combined") or {}).get("total_capital") or C.TOTAL_CAPITAL
    total_capital = float(total_capital)
    all_missing = [*v2_missing, *a_missing]
    total_cash = round(float(v2_cash or 0.0) + float(a_cash or 0.0), 2)
    if all_missing:
        combined_mv = None
        combined_nav = None
        combined_ret = None
        combined_gate = JG.gate_primary_missing(
            f"{valuation_date} 有 {len(all_missing)} 只持仓收盘价查不到，"
            f"组合总市值/总净值不能判（不用旧价或估算顶替，其他持仓已照常重估）",
            scope="paper_trading_valuation:combined",
            missing=all_missing, missing_count=len(all_missing),
            valuation_date=valuation_date,
        )
    else:
        combined_mv = round(float(v2_positions_value or 0.0) + float(a_positions_value or 0.0), 2)
        combined_nav = round(combined_mv + total_cash, 2)
        combined_ret = round((combined_nav - total_capital) / total_capital * 100.0, 7) if total_capital else None
        combined_gate = JG.ok(scope="paper_trading_valuation:combined",
                              n=len(v2_positions) + len(a_positions),
                              valuation_date=valuation_date)
    known_total_mv = round(round(v2_known_mv_sum, 2) + round(a_known_mv_sum, 2), 2)
    old_combined = state.get("combined") if isinstance(state.get("combined"), dict) else {}
    prev_combined_mv = old_combined.get("total_positions_value")
    prev_combined_nav = old_combined.get("total_nav")
    prev_combined_ret = old_combined.get("cumulative_return_pct")
    prev_combined_cash = old_combined.get("total_cash")
    combined_change = (round(combined_nav - float(prev_combined_nav), 2)
                       if combined_nav is not None and prev_combined_nav is not None else None)
    combined_price_change_sum = round(v2_known_change_sum + a_known_change_sum, 2)
    combined_explained = (combined_change is not None and not all_missing
                          and abs(combined_change - combined_price_change_sum) <= 0.01
                          and (prev_combined_cash is None or abs(total_cash - float(prev_combined_cash)) <= 0.01))
    combined_block = {
        "total_capital": total_capital,
        "total_positions_value": combined_mv,
        "known_total_positions_value": known_total_mv,
        "previous_total_positions_value": prev_combined_mv,
        "total_positions_value_change_amount": (round(combined_mv - float(prev_combined_mv), 2)
                                                if combined_mv is not None and prev_combined_mv is not None else None),
        "total_cash": total_cash,
        "previous_total_cash": prev_combined_cash,
        "total_nav": combined_nav,
        "previous_total_nav": prev_combined_nav,
        "total_nav_change_amount": combined_change,
        "price_change_sum": combined_price_change_sum,
        "explained_by_price_change": combined_explained,
        "cumulative_return_pct": combined_ret,
        "previous_cumulative_return_pct": prev_combined_ret,
        "missing": all_missing,
        "missing_count": len(all_missing),
        "judgment_gate": _gate_dict(combined_gate),
    }

    valuation = {
        "method": METHOD,
        "valuation_date": valuation_date,
        "requested_date": requested_date,
        "previous_valuation_date": prev_valuation_date,
        "last_trade_date": last_trade_date,
        "is_trading_day": is_trading_day,
        "is_non_trading_day": is_non_trading_day,
        "next_trading_day": next_trading_day,
        "date_source": date_source,
        "no_new_trades": True,
        "trades_added": 0,
        "real_orders_added": 0,
        "cash_changed": False,
        "positions_quantity_changed": False,
        "v2": v2_block,
        "a": a_block,
        "combined": combined_block,
        "missing": all_missing,
        "missing_count": len(all_missing),
        "judgment_gate": _gate_dict(combined_gate),
    }

    # 只加估值口径字段；历史 daily / initial_build / journal / trades / cash 不动
    new_state["valuation_date"] = valuation_date
    new_state["last_trade_date"] = last_trade_date
    new_state["valuation"] = valuation

    # 顶层组合摘要只更新市值/净值口径，其余字段原样保留
    new_combined = dict(old_combined)
    new_combined["total_capital"] = total_capital
    new_combined["total_positions_value"] = combined_mv
    new_combined["total_cash"] = total_cash
    new_combined["total_nav"] = combined_nav
    new_combined["cumulative_return_pct"] = combined_ret
    new_legs: list[dict[str, Any]] = []
    old_legs = old_combined.get("legs") if isinstance(old_combined.get("legs"), list) else []
    for i, leg in enumerate(old_legs):
        if not isinstance(leg, dict):
            continue
        item = dict(leg)
        tag = str(item.get("leg") or "")
        if i == 0 or tag.startswith("v2"):
            item["positions_value"] = v2_positions_value
            item["cash"] = v2_cash
            item["nav"] = v2_nav
            if v2_ret is not None:
                item["cumulative_return_pct"] = v2_ret
        elif i == 1 or tag.startswith("A"):
            item["positions_value"] = a_positions_value
            item["cash"] = a_cash
            item["nav"] = a_nav
            if a_ret is not None:
                item["cumulative_return_pct"] = a_ret
        new_legs.append(item)
    if new_legs:
        new_combined["legs"] = new_legs
    new_state["combined"] = new_combined

    status = "ok_cannot_judge" if all_missing else "ok"
    summary = {
        "status": status,
        "method": METHOD,
        "requested_date": requested_date,
        "valuation_date": valuation_date,
        "previous_valuation_date": prev_valuation_date,
        "last_trade_date": last_trade_date,
        "is_trading_day": is_trading_day,
        "is_non_trading_day": is_non_trading_day,
        "next_trading_day": next_trading_day,
        "missing_count": len(all_missing),
        "missing": all_missing,
        "gate": _gate_dict(combined_gate),
        "no_new_trades": True,
        "trades_added": 0,
        "real_orders_added": 0,
        "v2": {k: v for k, v in v2_block.items() if k not in ("positions",)},
        "a": {k: v for k, v in a_block.items() if k not in ("positions",)},
        "combined": combined_block,
        "positions_before": {
            "v2": [{"code": p.get("code"), "shares": _shares_of(p),
                    "market_value": _prev_market_value(p), "price": _prev_price(p)}
                   for p in b2["positions"]],
            "a": [{"asset": p.get("asset"), "units": _shares_of(p),
                   "market_value": _prev_market_value(p), "price": _prev_price(p)}
                  for p in ba["positions"]],
        },
        "positions_after": {
            "v2": [{"code": p.get("code"), "shares": _shares_of(p),
                    "market_value": p.get("market_value"), "price": p.get("price"),
                    "price_change_amount": p.get("price_change_amount"),
                    "price_unavailable": p.get("price_unavailable")}
                   for p in v2_positions],
            "a": [{"asset": p.get("asset"), "units": _shares_of(p),
                   "market_value": p.get("market_value"), "price": p.get("price"),
                   "price_change_amount": p.get("price_change_amount"),
                   "price_unavailable": p.get("price_unavailable")}
                  for p in a_positions],
        },
    }
    return new_state, summary


def backup_state_file(state_path: Path, valuation_date: str,
                      *, now: dt.datetime | None = None) -> Path:
    """写账本前备份，文件名带时间戳，绝不覆盖旧快照。"""
    stamp = (now or dt.datetime.now()).strftime("%Y%m%d_%H%M%S")
    backups = state_path.parent / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    day_key = valuation_date.replace("-", "")
    base = f"state_before_valuation_{day_key}_{stamp}"
    target = backups / f"{base}.json"
    seq = 2
    while target.exists():
        target = backups / f"{base}_{seq}.json"
        seq += 1
    tmp = target.with_suffix(".json.tmp")
    shutil.copy2(state_path, tmp)
    tmp.replace(target)
    return target


def revalue_ledger(
    *,
    requested_date: str,
    state_path: Path | str | None = None,
    db_path: Path | str | None = None,
    raw_dir: Path | str | None = None,
    calendar_dir: Path | str | None = None,
    apply: bool = True,
    backup: bool = True,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """每日数据更新成功后调用：读取账本 → 按最近交易日收盘重估 → 备份 → 写账本。"""
    state_path = Path(state_path) if state_path is not None else C.PAPER_STATE_PATH
    db_path = Path(db_path) if db_path is not None else C.VALUE_MARKET_DB_PATH
    raw_dir = Path(raw_dir) if raw_dir is not None else DEFAULT_RAW_DIR
    calendar_dir = Path(calendar_dir) if calendar_dir is not None else None
    info = resolve_valuation_date(requested_date, db_path=db_path, calendar_dir=calendar_dir)
    valuation_date = info["valuation_date"]
    report: dict[str, Any] = {
        "requested_date": info["requested_date"],
        "valuation_date": valuation_date,
        "is_trading_day": info["is_trading_day"],
        "is_non_trading_day": info["is_non_trading_day"],
        "next_trading_day": info["next_trading_day"],
        "date_source": info["source"],
        "state_path": str(state_path),
        "db_path": str(db_path),
        "applied": False,
        "backup_path": None,
    }
    if valuation_date is None:
        report.update({
            "status": "date_unavailable",
            "message": f"查不到 {requested_date} 及之前的最近交易日，不做重估、不猜日期",
        })
        return report
    state = load_state(state_path)
    if not state:
        report.update({"status": "no_state", "message": f"账本不存在或为空：{state_path}"})
        return report

    existing_val_date = state.get("valuation_date") or (
        (state.get("valuation") or {}).get("valuation_date")
        if isinstance(state.get("valuation"), dict) else None
    )
    if existing_val_date and str(existing_val_date) > valuation_date:
        report.update({
            "status": "skipped_stale",
            "message": (f"请求估值日 {valuation_date} 早于账本已有估值日 {existing_val_date}，"
                        "不回退、不覆盖"),
            "existing_valuation_date": existing_val_date,
        })
        return report
    if existing_val_date == valuation_date and isinstance(state.get("valuation"), dict):
        existing = state["valuation"]
        report.update({
            "status": "noop",
            "message": f"账本估值日已是 {valuation_date}，幂等跳过",
            "last_trade_date": state.get("last_trade_date") or existing.get("last_trade_date"),
            "existing_valuation_date": existing_val_date,
            "missing_count": existing.get("missing_count", 0),
            "gate": existing.get("judgment_gate"),
            "v2": {k: v for k, v in (existing.get("v2") or {}).items() if k != "positions"},
            "a": {k: v for k, v in (existing.get("a") or {}).items() if k != "positions"},
            "combined": existing.get("combined"),
        })
        return report

    new_state, summary = revalue_state(
        state,
        valuation_date=valuation_date,
        db_path=db_path,
        raw_dir=raw_dir,
        requested_date=info["requested_date"],
        is_trading_day=info["is_trading_day"],
        is_non_trading_day=info["is_non_trading_day"],
        next_trading_day=info["next_trading_day"],
        date_source=info["source"],
    )
    report.update(summary)
    if not apply:
        report["status"] = summary["status"] + "_dry_run"
        return report
    backup_path = backup_state_file(state_path, valuation_date, now=now) if backup else None
    save_state(new_state, state_path)
    report["applied"] = True
    report["backup_path"] = str(backup_path) if backup_path else None
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="模拟盘两条腿持仓收盘价市值重估（默认只试算不写账本）")
    ap.add_argument("--date", required=True, help="请求日期 YYYY-MM-DD（非交易日自动回退到最近交易日）")
    ap.add_argument("--state", default=str(C.PAPER_STATE_PATH), help="账本 state.json 路径")
    ap.add_argument("--db", default=str(C.VALUE_MARKET_DB_PATH), help="value_market.db（只读）")
    ap.add_argument("--raw-dir", default=str(DEFAULT_RAW_DIR), help="raw_levels.csv 所在目录")
    ap.add_argument("--apply", action="store_true", help="写入账本（写前自动备份）")
    args = ap.parse_args(argv)
    report = revalue_ledger(
        requested_date=args.date, state_path=args.state, db_path=args.db,
        raw_dir=args.raw_dir, apply=args.apply,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("status") in (
        "ok", "ok_cannot_judge", "noop", "skipped_stale", "no_state",
        "ok_dry_run", "ok_cannot_judge_dry_run", "date_unavailable",
    ) else 1


if __name__ == "__main__":
    raise SystemExit(main())
