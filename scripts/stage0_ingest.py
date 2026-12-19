"""Stage 0 冒烟：真实抓取 3 只票一段日线，落库，打印样本量与一致性核对。

P0-1 起：只落**不复权 raw 真值**（bars.adjust='raw'），不再写 forward。
默认：3 只票、2024 全年、raw，落盘 data/stockpassion.db。

用法：
    python scripts/stage0_ingest.py
    python scripts/stage0_ingest.py --db data/other.db --start 2024-01-01 --end 2024-12-31

两次独立运行到两个库后，比较 bars_digest 即可验证可复现性；
脚本自身也会在同一次运行内做「同库重写」与「跨源核对」。
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from stockpassion import db  # noqa: E402
from stockpassion.calendar import TradingCalendar  # noqa: E402
from stockpassion.http import fetch_text  # noqa: E402
from stockpassion.models import ADJUST_RAW  # noqa: E402
from stockpassion.sources import tencent, ths  # noqa: E402

DEFAULT_CODES = ("600000.SH", "000001.SZ", "600519.SH")
DEFAULT_START = dt.date(2024, 1, 1)
DEFAULT_END = dt.date(2024, 12, 31)
CALENDAR_YEARS = (2023, 2026)
INDEX_SYMBOL = "hs_1A0001"


def build_calendar(start_year: int, end_year: int) -> TradingCalendar:
    days: list[dt.date] = []
    for year in range(start_year, end_year + 1):
        url = ths.index_url_for(INDEX_SYMBOL, "forward", year)
        payload = fetch_text(url, headers={"Referer": "https://stockpage.10jqka.com.cn/"})
        days.extend(ths.dates_from_payload(payload))
    return TradingCalendar.from_dates(
        days,
        source=f"ths {INDEX_SYMBOL} 上证指数日线日期集合(adjust=forward)",
        fetched_on=dt.date.today().isoformat(),
    )


def crosscheck(code: str, bars: list) -> str:
    """用腾讯同一区间不复权日线做独立核对，只报告差异，不改数据。"""
    try:
        other = tencent.TencentDailyBarSource().fetch_bars(
            code, bars[0].trade_date, bars[-1].trade_date, adjust=ADJUST_RAW)
    except Exception as exc:  # 核对失败不该影响主流程，但要如实打印
        return f"交叉核对失败：{exc!r}"

    if [b.trade_date for b in bars] != [b.trade_date for b in other]:
        return "交叉核对失败：日期序列不一致"

    price_gap = max(
        max(abs(a.open - b.open), abs(a.high - b.high), abs(a.low - b.low), abs(a.close - b.close))
        for a, b in zip(bars, other)
    )
    volume_gap = max(abs(a.volume - b.volume) for a, b in zip(bars, other))
    return f"交叉核对 N={len(other)} 价格最大差 {price_gap:.3f} 元，成交量最大差 {volume_gap} 股"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=Path("data/stockpassion.db"))
    parser.add_argument("--start", type=dt.date.fromisoformat, default=DEFAULT_START)
    parser.add_argument("--end", type=dt.date.fromisoformat, default=DEFAULT_END)
    parser.add_argument("--codes", nargs="+", default=list(DEFAULT_CODES))
    args = parser.parse_args()

    stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"=== Stage 0 抓取 {stamp} ===")
    print(f"区间 {args.start} ~ {args.end}  口径 {ADJUST_RAW}（不复权真值，只写 raw）  库 {args.db}")

    print("\n[1/4] 构建交易日历（上证指数日线日期集合）")
    calendar = build_calendar(*CALENDAR_YEARS)
    first, last = calendar.coverage
    print(f"      交易日 N={len(calendar)} 覆盖 {first} ~ {last}")

    conn = db.connect(args.db)
    db.init_db(conn)

    print("\n[2/4] 抓取日线并落库")
    source = ths.ThsDailyBarSource()
    total = 0
    for code in args.codes:
        bars = source.fetch_bars(code, args.start, args.end, adjust=ADJUST_RAW)
        if not bars:
            print(f"      {code}: N=0 查不到，源未返回任何日线")
            continue
        db.upsert_bars(conn, bars)
        total += len(bars)

        outside = [
            bar.trade_date for bar in bars
            if not (calendar.coverage[0] <= bar.trade_date <= calendar.coverage[1])
            or not calendar.is_trading_day(bar.trade_date)
        ]
        calendar_note = "全部命中交易日历" if not outside else f"有 {len(outside)} 天不在日历内"
        print(f"      {code}: N={len(bars)}  {bars[0].trade_date} ~ {bars[-1].trade_date}  {calendar_note}")
        print(f"              {crosscheck(code, bars)}")

    print(f"      本次抓取合计 N={total}")

    print("\n[3/4] 落库校验")
    print(f"      库内 raw 行数 {db.count_bars(conn, adjust=ADJUST_RAW)}")
    print(f"      内容指纹 {db.bars_digest(conn, adjust=ADJUST_RAW)}")

    before = db.bars_digest(conn, adjust=ADJUST_RAW)
    for code in args.codes:
        db.upsert_bars(conn, source.fetch_bars(code, args.start, args.end, adjust=ADJUST_RAW))
    after = db.bars_digest(conn, adjust=ADJUST_RAW)
    print(f"      同库重写一次后指纹{'不变（幂等）' if before == after else '变了（异常）'}")

    print("\n[4/4] 交易日历落库")
    print(f"      写入 {db.save_trading_days(conn, calendar)} 个交易日")

    print("\n=== 字段可得性 ===")
    print("      可得：日期、代码、开高低收、成交量(股)、成交额(元)、换手率(%)")
    print("      查不到：复权因子（同花顺/腾讯均不提供；用两套价格比值反推的日间漂移达 ±1.2%，不采用）")
    print("      查不到：腾讯口径的成交额与换手率")
    conn.close()
    print("\n完成")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
