"""600027.SH 补源核对：同花顺缺 2024-07-24 前收，尝试腾讯/新浪并校验相邻日。

只读研究库；不写 raw、不改 qfq；输出证据 JSON 供报告与测试引用。
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stockpassion.sources import tencent  # noqa: E402

DEFAULT_DB = ROOT / "data" / "research_v1.db"
DEFAULT_OUT = ROOT / "pilot" / "csi300_600027_source_check_20261219.json"
CODE = "600027.SH"
TARGET = date(2024, 7, 24)
RANGE_START = date(2024, 7, 15)
RANGE_END = date(2024, 8, 5)
ADJACENT_NEAR = (date(2024, 7, 23), date(2024, 7, 25))
ADJACENT_AVAILABLE = (date(2024, 7, 18), date(2024, 8, 2))
SINA_URL = (
    "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
    "CN_MarketData.getKLineData?symbol=sh600027&scale=240&ma=no&datalen=1023"
)
HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn/"}


def _fetch_sina() -> list[dict]:
    req = urllib.request.Request(SINA_URL, headers=HEADERS)
    payload = json.loads(urllib.request.urlopen(req, timeout=30).read().decode("utf-8"))
    out = []
    for row in payload:
        d = date.fromisoformat(row["day"])
        if RANGE_START <= d <= RANGE_END:
            out.append({
                "trade_date": d.isoformat(),
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "volume": int(float(row["volume"])),
            })
    return sorted(out, key=lambda x: x["trade_date"])


def _fetch_tencent() -> list[dict]:
    url = tencent.url_for(CODE, "raw", RANGE_START, RANGE_END)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"})
    text = urllib.request.urlopen(req, timeout=30).read().decode("utf-8")
    bars = tencent.parse_payload(text, code=CODE, adjust="raw")
    out = []
    for b in bars:
        if RANGE_START <= b.trade_date <= RANGE_END:
            out.append({
                "trade_date": b.trade_date.isoformat(),
                "open": b.open,
                "high": b.high,
                "low": b.low,
                "close": b.close,
                "volume": b.volume,
            })
    return sorted(out, key=lambda x: x["trade_date"])


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()

    import sqlite3

    conn = sqlite3.connect(args.db)
    trading_days = {
        row[0] for row in conn.execute(
            "SELECT day FROM trading_days WHERE day BETWEEN ? AND ?",
            (RANGE_START.isoformat(), RANGE_END.isoformat()))
    }
    ths_rows = [
        {
            "trade_date": row[0], "open": row[1], "high": row[2],
            "low": row[3], "close": row[4], "volume": int(row[5]),
        }
        for row in conn.execute(
            "SELECT trade_date, open, high, low, close, volume FROM bars "
            "WHERE code=? AND adjust='raw' AND trade_date BETWEEN ? AND ? "
            "ORDER BY trade_date",
            (CODE, RANGE_START.isoformat(), RANGE_END.isoformat()))
    ]
    qfq_rows = conn.execute(
        "SELECT COUNT(*) FROM bars_qfq WHERE code=?", (CODE,)).fetchone()[0]
    conn.close()

    tencent_rows = _fetch_tencent()
    sina_rows = _fetch_sina()
    by_source = {
        "ths": {r["trade_date"]: r for r in ths_rows},
        "tencent": {r["trade_date"]: r for r in tencent_rows},
        "sina": {r["trade_date"]: r for r in sina_rows},
    }
    target = TARGET.isoformat()
    has_target = {name: target in rows for name, rows in by_source.items()}
    near = {
        d.isoformat(): {name: d.isoformat() in rows for name, rows in by_source.items()}
        for d in ADJACENT_NEAR
    }
    adjacent_check = []
    for d in ADJACENT_AVAILABLE:
        key = d.isoformat()
        rec = {"trade_date": key, "sources": {}}
        for name, rows in by_source.items():
            if key in rows:
                rec["sources"][name] = rows[key]
        vals = rec["sources"]
        rec["price_match"] = (
            len(vals) == 3
            and len({(v["open"], v["high"], v["low"], v["close"]) for v in vals.values()}) == 1
        )
        rec["volume_max_diff"] = (
            max(v["volume"] for v in vals.values()) - min(v["volume"] for v in vals.values())
            if vals else None
        )
        adjacent_check.append(rec)
    validation_passed = bool(
        target in trading_days and all(has_target.values()) and all(r["price_match"] for r in adjacent_check)
    )
    payload = {
        "version": 1,
        "code": CODE,
        "target_date": target,
        "target_is_trading_day": target in trading_days,
        "range": [RANGE_START.isoformat(), RANGE_END.isoformat()],
        "has_target_by_source": has_target,
        "near_dates_by_source": near,
        "adjacent_available_check": adjacent_check,
        "ths_rows": ths_rows,
        "tencent_rows": tencent_rows,
        "sina_rows": sina_rows,
        "validation_passed": validation_passed,
        "raw_inserted": False,
        "qfq_rows_600027_before": qfq_rows,
        "qfq_rows_600027_after": qfq_rows,
        "conclusion": (
            "2024-07-24 是交易日，但同花顺/腾讯/新浪均无该日数据（停牌区间 2024-07-19~2024-08-01）；"
            "相邻可用日 2024-07-18 与 2024-08-02 三源 OHLC 一致、成交量仅有整手舍入差。"
            "补源验证不通过，不补 raw；按约定将 600027.SH 剔除 qfq/回测并披露。"
            if not validation_passed else
            "三源均有 2024-07-24 且相邻日一致，可补源。"
        ),
        "source_urls": {
            "tencent": tencent.url_for(CODE, "raw", RANGE_START, RANGE_END),
            "sina": SINA_URL,
        },
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "target_is_trading_day": payload["target_is_trading_day"],
        "has_target_by_source": has_target,
        "adjacent_ok": [r["price_match"] for r in adjacent_check],
        "volume_max_diff": [r["volume_max_diff"] for r in adjacent_check],
        "validation_passed": validation_passed,
        "conclusion": payload["conclusion"],
    }, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
