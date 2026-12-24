# -*- coding: utf-8 -*-
"""市场体温只读仪表盘测试：正常算出 / 历史不足查不到 / 页面免责声明与禁词。"""

from __future__ import annotations

import csv
import datetime as dt
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from paper_trading import market_temperature as MT  # noqa: E402
from paper_trading import site_generator as SG  # noqa: E402


def _weekdays(n: int) -> list[str]:
    out: list[str] = []
    d = dt.date(2021, 1, 4)
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += dt.timedelta(days=1)
    return out


def _limit_price(prev_cents: int, rate_pct: int, up: bool) -> int:
    if up:
        return (prev_cents * (100 + rate_pct) + 50) // 100
    return (prev_cents * (100 - rate_pct) + 50) // 100


def _make_db(path: Path, n_days: int = 1320) -> tuple[list[str], dict[str, list[float]]]:
    dates = _weekdays(n_days)
    c = sqlite3.connect(path)
    c.executescript("""
    CREATE TABLE stocks(code TEXT PRIMARY KEY, name TEXT, board TEXT, status TEXT);
    CREATE TABLE stock_life(code TEXT PRIMARY KEY, list_date TEXT, delist_date TEXT, status TEXT);
    CREATE TABLE risk_status(code TEXT, start_date TEXT, end_date TEXT, type TEXT);
    CREATE TABLE corporate_actions(code TEXT, ex_date TEXT, action_type TEXT,
        cash_per_share REAL, share_ratio REAL, rights_price REAL, rights_ratio REAL,
        verification_json TEXT);
    CREATE TABLE raw_bars(code TEXT, trade_date TEXT, open REAL, high REAL, low REAL,
        close REAL, volume REAL, amount REAL, source TEXT,
        PRIMARY KEY(code, trade_date));
    """)
    stock_defs = [
        ("000001.SZ", "深主板", 10.00, 10),
        ("300001.SZ", "创业板", 20.00, 20),
        ("600001.SH", "沪主板", 15.00, 10),
    ] + [(f"00{i:04d}.SZ", "深主板", 8.00 + i * 0.5, 10) for i in range(2, 10)]
    c.executemany("INSERT INTO stocks(code,name,board,status) VALUES(?,?,?,?)",
                  [(code, code, board, "listed") for code, board, _p, _r in stock_defs])
    c.executemany("INSERT INTO stock_life(code,list_date,delist_date,status) VALUES(?,?,?,?)",
                  [(code, "2019-01-01", None, "listed") for code, _b, _p, _r in stock_defs])

    prev_cents = {code: int(round(price * 100)) for code, _b, price, _r in stock_defs}
    rows: list[tuple] = []
    amounts: dict[str, list[float]] = {code: [] for code, _b, _p, _r in stock_defs}
    for i, day in enumerate(dates):
        for j, (code, _board, _price, rate) in enumerate(stock_defs):
            prev = prev_cents[code]
            if i == 0:
                close_cents = prev
            elif i % len(stock_defs) == j:
                # 每天轮流有一只涨停 -> 次日涨停溢价每天都有可算样本
                close_cents = _limit_price(prev, rate, up=True)
            elif i % 17 == j:
                close_cents = _limit_price(prev, rate, up=False)
            else:
                close_cents = prev + ((i + j) % 5) - 2
            if close_cents <= 0:
                close_cents = prev
            amount = 1.0e8 * (1.0 + ((i + j * 7) % 50) / 100.0)
            amounts[code].append(amount)
            close = close_cents / 100.0
            rows.append((code, day, close, close, close, close, 100000.0, amount, "test"))
            prev_cents[code] = close_cents
    c.executemany("INSERT INTO raw_bars VALUES(?,?,?,?,?,?,?,?,?)", rows)
    c.commit()
    c.close()
    return dates, amounts


def _write_benchmark(path: Path, dates: list[str], last_drop: bool = True) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["date", "H00300_total_return"])
        for i, d in enumerate(dates):
            value = 1000.0 + i * 0.5
            if last_drop and i == len(dates) - 1:
                value = (1000.0 + (i - 20) * 0.5) * 0.99  # 20 日涨跌幅为负
            w.writerow([d, f"{value:.6f}"])


def test_temperature_normal_computation(tmp_path):
    db = tmp_path / "value_market.db"
    dates, amounts = _make_db(db)
    bench = tmp_path / "raw_levels.csv"
    _write_benchmark(bench, dates, last_drop=True)
    target = dates[-1]

    doc = MT.compute_market_temperature(target, db_path=db, benchmark_path=bench)
    t = doc["temperature"]
    assert t["available"] is True and t["status"] == "ok"
    assert 0.0 <= float(t["value"]) <= 100.0
    comps = t["components"]
    pcts = [comps[k]["percentile"] for k in ("turnover", "limit_structure", "limit_premium", "breadth")]
    assert all(0.0 <= float(p) <= 100.0 for p in pcts)
    # 四项等权：T 必须等于四项分位的算术平均（保留 2 位）
    assert float(t["value"]) == pytest.approx(round(sum(pcts) / 4.0, 2), abs=1e-9)
    # 滚动分位窗口为 1250：占比必是 0.08 的整数倍
    for p in pcts:
        q = float(p) / 0.08
        assert abs(q - round(q)) < 1e-6
    # 每天轮流有一只涨停，今日涨停溢价必须有可算样本
    assert comps["limit_premium"]["used_n"] >= 1
    assert comps["limit_structure"]["limit_up_n"] >= 1

    # 方向：沪深300全收益 20 日涨跌幅为负 -> down，且只标注
    assert doc["direction"]["available"] is True
    assert doc["direction"]["sign"] == "down"
    assert float(doc["direction"]["ret20_pct"]) < 0

    # 量能五项：与 report_v2/v3 同口径，按原始成交额独立复算
    v = doc["volume"]
    assert v["available"] is True and v["status"] == "完整覆盖"
    i = len(dates) - 1
    turnover = [sum(amounts[c][k] for c in amounts) for k in range(len(dates))]
    exp_ma20 = sum(turnover[i - 19:i + 1]) / 20.0
    exp_ma250 = sum(turnover[i - 249:i + 1]) / 250.0
    assert v["ma20_yuan"] == pytest.approx(round(exp_ma20, 2), abs=0.01)
    assert v["ma250_yuan"] == pytest.approx(round(exp_ma250, 2), abs=0.01)
    assert v["rel_volume_20_over_250"] == pytest.approx(round(exp_ma20 / exp_ma250, 6), abs=1e-6)
    assert v["ytd_percentile_N"] == sum(1 for d in dates if d[:4] == target[:4])
    assert v["chg_5d_pct"] == pytest.approx(round((turnover[i] / turnover[i - 5] - 1) * 100, 4), abs=1e-4)
    assert v["chg_5d_base_date"] == dates[i - 5]
    assert v["chg_20d_pct"] == pytest.approx(round((turnover[i] / turnover[i - 20] - 1) * 100, 4), abs=1e-4)
    assert v["chg_60d_pct"] == pytest.approx(round((turnover[i] / turnover[i - 60] - 1) * 100, 4), abs=1e-4)
    assert doc["sample"]["history_start"] == "2021-01-04"
    assert doc["sample"]["temperature_days"] > 0


def test_insufficient_history_returns_not_found(tmp_path):
    db = tmp_path / "tiny.db"
    dates, _amounts = _make_db(db, n_days=120)
    bench = tmp_path / "raw_levels.csv"
    _write_benchmark(bench, dates, last_drop=False)
    target = dates[-1]

    doc = MT.compute_market_temperature(target, db_path=db, benchmark_path=bench)
    t = doc["temperature"]
    assert t["available"] is False and t["value"] is None and t["status"] == "查不到"
    assert "查不到" in t["reason"] and "1250" in t["reason"] and "历史不足" in t["reason"]
    assert all(t["components"][k]["percentile"] is None
               for k in ("turnover", "limit_structure", "limit_premium", "breadth"))
    # 量能历史不足 250 日：明确写查不到/历史不足，不用 0 或默认值顶替
    v = doc["volume"]
    assert v["ma250_yuan"] is None and "ma250_yuan" in v["missing_fields"]
    assert v["available"] is False and v["status"] == "历史不足"
    assert doc["latest"]["temperature"]["available"] is False
    assert doc["latest"]["temperature"]["value"] is None
    # 2021-01-04 之前：成交额字段没有值 -> 查不到，不改用成交量
    early = MT.compute_market_temperature("2020-12-31", db_path=db, benchmark_path=bench)
    assert early["temperature"]["available"] is False
    assert "2021-01-04" in early["temperature"]["reason"]
    assert early["volume"]["available"] is False and early["volume"]["ma20_yuan"] is None


def test_page_disclaimer_and_banned_terms(tmp_path):
    db = tmp_path / "value_market.db"
    dates, _amounts = _make_db(db, n_days=1320)
    bench = tmp_path / "raw_levels.csv"
    _write_benchmark(bench, dates, last_drop=True)
    doc = MT.compute_market_temperature(dates[-1], db_path=db, benchmark_path=bench)

    card = SG.render_market_temperature({"market_temperature": doc, "market_temperature_err": None})
    visible = SG.visible_plain_text(card)
    # 必须可见的免责声明
    assert MT.DISCLAIMER == "这套指标没有通过验证，只能说明现在有多热闹，不能当作买卖依据。"
    assert MT.DISCLAIMER in visible
    # 白话正文不得出现违禁词
    for term in ("分位", "等权", "N", "阈值", "JSON"):
        assert term not in visible, f"市场体温白话正文出现违禁词 {term!r}"
    # 专项检查器应判定通过；若把违禁词放进白话正文必须被判失败（可证伪）
    assert SG.market_temperature_plain_problems(card) == []
    tampered = card.replace('<p class="q-answer">', '<p class="q-answer">分位测试 ', 1)
    assert any("禁用词" in p for p in SG.market_temperature_plain_problems(tampered))
    # 技术细节默认折叠，且原始分位/样本说明在折叠区内
    assert '<details class="raw techbox">' in card
    assert "分位" in card and "1250" in card and "查不到" in card
    # 数据不可用时仍必须显示声明，不编造读数
    missing = SG.render_market_temperature({"market_temperature": None,
                                            "market_temperature_err": "数据库不存在"})
    assert MT.DISCLAIMER in SG.visible_plain_text(missing)
    assert "数据库不存在" in missing
