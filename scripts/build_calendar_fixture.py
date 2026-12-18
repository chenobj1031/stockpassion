"""从同花顺指数日线生成交易日历 fixture（真实抓取样本，非手工编造）。

用法：
    python scripts/build_calendar_fixture.py --start-year 2023 --end-year 2026

产物：tests/fixtures/calendar_ths_1A0001_<起始年>_<结束年>.json
"""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from stockpassion.calendar import TradingCalendar  # noqa: E402
from stockpassion.http import fetch_text  # noqa: E402
from stockpassion.sources import ths  # noqa: E402

INDEX_SYMBOL = "hs_1A0001"  # 上证指数
ADJUST = "forward"
DEFAULT_OUT_DIR = Path(__file__).resolve().parents[1] / "tests" / "fixtures"


def build(start_year: int, end_year: int) -> TradingCalendar:
    days: list[date] = []
    for year in range(start_year, end_year + 1):
        url = ths.index_url_for(INDEX_SYMBOL, ADJUST, year)
        payload = fetch_text(url, headers={"Referer": "https://stockpage.10jqka.com.cn/"})
        year_days = ths.dates_from_payload(payload)
        if not year_days:
            raise SystemExit(f"{year} 年指数日线为空，抓取失败，未生成 fixture")
        print(f"  {year}: {len(year_days)} 个交易日 ({year_days[0]} ~ {year_days[-1]})")
        days.extend(year_days)
    return TradingCalendar.from_dates(
        days,
        source=f"ths {INDEX_SYMBOL} 上证指数日线日期集合(adjust={ADJUST})",
        fetched_on=date.today().isoformat(),
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start-year", type=int, default=2023)
    parser.add_argument("--end-year", type=int, default=date.today().year)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    args = parser.parse_args()

    print(f"抓取上证指数日线日期集合 {args.start_year}-{args.end_year} ...")
    calendar = build(args.start_year, args.end_year)
    target = args.out_dir / f"calendar_ths_1A0001_{args.start_year}_{args.end_year}.json"
    calendar.save(target)
    first, last = calendar.coverage
    print(f"N={len(calendar)} 覆盖 {first} ~ {last}")
    print(f"已写入 {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
