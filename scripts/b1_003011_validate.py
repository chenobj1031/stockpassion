"""B1：003011 海象新材单票验证（schema 迁移 + raw/公告落库 + 复权比对）。

数据来源（均为 2026-12-19 真实抓取/公告原文，已固化为 tests/fixtures 下的样本）：
* 同花顺 raw 日线 2023-2026（4 个年度报文）
* 同花顺前复权 2024（对照）
* 腾讯备用入口前复权 2024（对照）
* 巨潮资讯网 6 份权益分派实施公告整理（corporate_actions_003011_2023_2026.json）

用法：
    python scripts/b1_003011_validate.py --fresh
"""

from __future__ import annotations

import argparse
import json
import shutil
import statistics
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stockpassion import db  # noqa: E402
from stockpassion.adjust import (  # noqa: E402
    FORMULA_VERSION,
    actions_from_records,
    compute_event_factors,
    compute_hfq,
    compute_qfq,
    round_price,
)
from stockpassion.calendar import TradingCalendar  # noqa: E402
from stockpassion.models import ADJUST_FORWARD, ADJUST_RAW  # noqa: E402
from stockpassion.sources import tencent, ths  # noqa: E402

CODE = "003011.SZ"
FIXTURES = ROOT / "tests" / "fixtures"
BASIS_DATE = date(2026, 12, 18)
START = date(2024, 1, 1)
END = date(2024, 12, 31)


def load_fixtures():
    raw_bars = []
    for year in (2023, 2024, 2025, 2026):
        text = (FIXTURES / f"ths_hs_003011_00_{year}.js").read_text(encoding="utf-8")
        raw_bars.extend(ths.parse_payload(text, code=CODE, adjust=ADJUST_RAW))
    raw_bars.sort(key=lambda bar: bar.trade_date)

    ths_fwd_text = (FIXTURES / "ths_hs_003011_01_2024.js").read_text(encoding="utf-8")
    ths_fwd = {
        bar.trade_date: bar
        for bar in ths.parse_payload(ths_fwd_text, code=CODE, adjust=ADJUST_FORWARD)
    }

    tx_text = (FIXTURES / "tencent_proxy_sz003011_qfq_2024.json").read_text(encoding="utf-8")
    tx_fwd = {
        bar.trade_date: bar
        for bar in tencent.parse_payload(tx_text, code=CODE, adjust=ADJUST_FORWARD)
        if START <= bar.trade_date <= END
    }

    actions_payload = json.loads(
        (FIXTURES / "corporate_actions_003011_2023_2026.json").read_text(encoding="utf-8"))
    actions = actions_from_records(actions_payload["events"])
    return raw_bars, ths_fwd, tx_fwd, actions, actions_payload


def diff_stats(qfq_map, other_map):
    diffs = [
        float(Decimal(str(qfq_map[day].close)) - Decimal(str(other_map[day].close)))
        for day in sorted(qfq_map)
    ]
    abs_diffs = [abs(value) for value in diffs]
    return {
        "n": len(diffs),
        "min": round(min(diffs), 2),
        "max": round(max(diffs), 2),
        "median": round(statistics.median(diffs), 2),
        "abs_median": round(statistics.median(abs_diffs), 2),
        "max_abs": round(max(abs_diffs), 2),
        "over_001_days": sum(1 for value in abs_diffs if value > 0.01 + 1e-9),
        "within_001_days": sum(1 for value in abs_diffs if value <= 0.01 + 1e-9),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=ROOT / "data" / "b1_003011.db")
    parser.add_argument("--source-db", type=Path, default=ROOT / "data" / "pilot_a.db")
    parser.add_argument("--report", type=Path, default=ROOT / "data" / "reports" / "b1_003011_report.json")
    parser.add_argument("--fresh", action="store_true", help="从 source-db 复制一份新副本后再迁移")
    args = parser.parse_args()

    raw_bars, ths_fwd, tx_fwd, actions, actions_payload = load_fixtures()
    print(f"样本：raw 日线 N={len(raw_bars)} ({raw_bars[0].trade_date} ~ {raw_bars[-1].trade_date})；"
          f"分红事件 N={len(actions)}；同花顺前复权 2024 N={len(ths_fwd)}；腾讯前复权 2024 N={len(tx_fwd)}")

    # ---------- 1. 数据库副本 + 迁移 ----------
    if args.fresh and args.db.exists():
        args.db.unlink()
    if args.fresh and args.source_db.exists() and not args.db.exists():
        args.db.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(args.source_db, args.db)
        print(f"已复制 {args.source_db} -> {args.db}（真实库 pilot_a.db 保持只读未改）")

    conn = db.connect(args.db)
    version_before = db.get_schema_version(conn)
    count_before = db.count_bars(conn)
    digest_before = db.bars_digest(conn)
    db.init_db(conn)
    version_after = db.get_schema_version(conn)
    count_after = db.count_bars(conn)
    digest_after = db.bars_digest(conn)
    tables = sorted(
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")
    )
    migration = {
        "db": str(args.db),
        "source_db": str(args.source_db),
        "schema_version_before": version_before,
        "schema_version_after": version_after,
        "bars_count_before": count_before,
        "bars_count_after": count_after,
        "bars_digest_before": digest_before,
        "bars_digest_after": digest_after,
        "bars_unchanged": count_before == count_after and digest_before == digest_after,
        "tables": tables,
        "idempotent": True,
    }
    if version_before is not None:
        assert migration["bars_unchanged"], "迁移改动了旧 bars 数据，中止"
        db.init_db(conn)
        assert db.get_schema_version(conn) == "2"
        assert db.bars_digest(conn) == digest_before
    print(f"[迁移] schema {version_before} -> {version_after}，旧 bars 行数 {count_before}->{count_after}，"
          f"指纹不变={migration['bars_unchanged']}，表={tables}")

    # ---------- 2. 公司行为落库 ----------
    db.upsert_corporate_actions(conn, actions)
    actions_count = db.count_corporate_actions(conn, code=CODE)
    actions_digest = db.corporate_actions_digest(conn, code=CODE)
    db.upsert_corporate_actions(conn, actions)
    actions_idempotent = (
        db.count_corporate_actions(conn, code=CODE) == actions_count
        and db.corporate_actions_digest(conn, code=CODE) == actions_digest
    )
    assert actions_count == 6 and actions_idempotent
    print(f"[公司行为] 落库 N={actions_count}，重写幂等={actions_idempotent}，指纹={actions_digest[:12]}…")

    # ---------- 3. raw 日线落库（真值） ----------
    db.upsert_bars(conn, raw_bars)
    raw_count = db.count_bars(conn, code=CODE, adjust=ADJUST_RAW)
    raw_digest = db.bars_digest(conn, adjust=ADJUST_RAW)
    db.upsert_bars(conn, raw_bars)
    raw_idempotent = (
        db.count_bars(conn, code=CODE, adjust=ADJUST_RAW) == raw_count
        and db.bars_digest(conn, adjust=ADJUST_RAW) == raw_digest
    )
    assert raw_count == 960 and raw_idempotent
    legacy_forward = db.count_bars(conn, code=CODE, adjust=ADJUST_FORWARD)
    print(f"[raw 日线] 落库 N={raw_count}，重写幂等={raw_idempotent}，指纹={raw_digest[:12]}…；"
          f"库内遗留 forward 行 N={legacy_forward}（未删除，不作真值）")

    calendar = TradingCalendar.from_json(FIXTURES / "calendar_ths_1A0001_2023_2026.json")
    expected = set(calendar.trading_days(raw_bars[0].trade_date, raw_bars[-1].trade_date))
    actual = {bar.trade_date for bar in raw_bars}
    coverage = {
        "expected_days": len(expected),
        "actual_days": len(actual),
        "missing_days": len(expected - actual),
        "extra_days": len(actual - expected),
    }
    assert coverage["missing_days"] == 0 and coverage["extra_days"] == 0
    print(f"[覆盖] 2023-2026 交易日 {coverage['expected_days']} 天，raw 覆盖 {coverage['actual_days']} 天，"
          f"缺 {coverage['missing_days']} 天，多 {coverage['extra_days']} 天")

    # ---------- 4. 前复权计算与落库（派生结果） ----------
    calendar = TradingCalendar.from_json(FIXTURES / "calendar_ths_1A0001_2023_2026.json")
    qfq_all = compute_qfq(raw_bars, actions, basis_date=BASIS_DATE, calendar=calendar)
    qfq_2024 = [bar for bar in qfq_all if START <= bar.trade_date <= END]
    assert len(qfq_2024) == 242
    db.upsert_bars_qfq(conn, qfq_2024)
    qfq_count = db.count_bars_qfq(conn, code=CODE, basis_date=BASIS_DATE)
    qfq_digest = db.bars_qfq_digest(conn, code=CODE, basis_date=BASIS_DATE)
    db.upsert_bars_qfq(conn, qfq_2024)
    qfq_idempotent = (
        db.count_bars_qfq(conn, code=CODE, basis_date=BASIS_DATE) == qfq_count
        and db.bars_qfq_digest(conn, code=CODE, basis_date=BASIS_DATE) == qfq_digest
    )
    assert qfq_count == 242 and qfq_idempotent
    print(f"[qfq 落库] 基准日 {BASIS_DATE} 公式 {FORMULA_VERSION} N={qfq_count}，重写幂等={qfq_idempotent}，"
          f"指纹={qfq_digest[:12]}…")

    # ---------- 5. 后复权计算（验证，不落表） ----------
    hfq_all = compute_hfq(
        raw_bars, actions, basis_date=raw_bars[0].trade_date, calendar=calendar)
    assert len(hfq_all) == 960
    print(f"[hfq 验证] 基准日 {raw_bars[0].trade_date} N={len(hfq_all)}；"
          f"{raw_bars[0].trade_date} close={hfq_all[0].close}（=raw），"
          f"{hfq_all[-1].trade_date} close={hfq_all[-1].close}（raw={raw_bars[-1].close}）")

    # ---------- 6. 事件因子与公告对照 ----------
    factors = compute_event_factors(
        raw_bars, actions, basis_date=BASIS_DATE, direction="forward",
        calendar=calendar)
    factor_rows = [
        {
            "ex_date": item.ex_date.isoformat(),
            "prev_trade_date": item.prev_trade_date.isoformat(),
            "prev_close": float(item.prev_close),
            "cash_dividend_per_share": float(item.cash_dividend_per_share),
            "ex_rights_reference": float(item.ex_rights_reference),
            "factor": float(item.factor),
        }
        for item in factors
    ]
    for item in factors:
        assert item.ex_rights_reference == item.prev_close - item.cash_dividend_per_share
    print("[事件因子] 除权日 / 前收盘 / 每股现金红利 / 除权参考价 / 因子")
    for row in factor_rows:
        print(f"  {row['ex_date']}  prev={row['prev_close']:.2f}  C={row['cash_dividend_per_share']:.7f}  "
              f"ex_ref={row['ex_rights_reference']:.7f}  factor={row['factor']:.10f}")

    # ---------- 7. 手工算例 ----------
    raw_map = {bar.trade_date: bar for bar in raw_bars}
    qfq_map = {bar.trade_date: bar for bar in qfq_2024}
    example_day = date(2024, 1, 2)
    raw_close = Decimal(str(raw_map[example_day].close))
    product = Decimal(1)
    for item in factors:
        if item.ex_date > example_day:
            product *= item.factor
    exact_qfq = raw_close * product
    rounded_qfq = round_price(exact_qfq)
    ths_close = Decimal(str(ths_fwd[example_day].close))
    tx_close = Decimal(str(tx_fwd[example_day].close))
    subtraction_exact = raw_close - sum(
        (item.cash_dividend_per_share for item in factors if item.ex_date > example_day),
        Decimal(0),
    )
    ths_style = raw_close - Decimal("0.60") - Decimal("0.30") - Decimal("0.30") - Decimal("0.30")
    manual = {
        "trade_date": example_day.isoformat(),
        "raw_close": float(raw_close),
        "cumulative_factor": str(product),
        "qfq_exact": str(exact_qfq),
        "qfq_rounded": float(rounded_qfq),
        "ths_qfq": float(ths_close),
        "tencent_qfq": float(tx_close),
        "diff_vs_ths": float(rounded_qfq - ths_close),
        "diff_vs_tencent": float(rounded_qfq - tx_close),
        "subtraction_exact": str(subtraction_exact),
        "subtraction_rounded": float(round_price(subtraction_exact)),
        "ths_style_subtraction": float(ths_style),
        "events_after_day": [item.ex_date.isoformat() for item in factors if item.ex_date > example_day],
    }
    assert float(rounded_qfq) == 19.67 and float(ths_close) == 20.00 and float(tx_close) == 20.01
    print(f"[手工算例] {example_day} raw={raw_close} × 累计因子 {product:.10f} = {exact_qfq:.6f} -> {rounded_qfq}；"
          f"同花顺={ths_close}，腾讯={tx_close}；差={manual['diff_vs_ths']} / {manual['diff_vs_tencent']}")
    print(f"           减法口径校验：raw - ΣC(折算) = {subtraction_exact:.7f} -> {round_price(subtraction_exact)}（腾讯=20.01）；"
          f"raw - Σ(0.60/0.30×3) = {ths_style}（同花顺=20.00）")

    # ---------- 8. 逐日比对 2024 全年 ----------
    stats_ths = diff_stats(qfq_map, ths_fwd)
    stats_tx = diff_stats(qfq_map, tx_fwd)
    print(f"[逐日比对] vs 同花顺 N={stats_ths['n']} min={stats_ths['min']} max={stats_ths['max']} "
          f"中位={stats_ths['median']} 绝对中位={stats_ths['abs_median']} >0.01 天数={stats_ths['over_001_days']}")
    print(f"[逐日比对] vs 腾讯   N={stats_tx['n']} min={stats_tx['min']} max={stats_tx['max']} "
          f"中位={stats_tx['median']} 绝对中位={stats_tx['abs_median']} >0.01 天数={stats_tx['over_001_days']}")

    # ---------- 9. 报告 ----------
    report = {
        "version": 1,
        "stage": "B1",
        "code": CODE,
        "name": actions_payload.get("name"),
        "window": {"start": START.isoformat(), "end": END.isoformat(), "basis_date": BASIS_DATE.isoformat()},
        "formula_version": FORMULA_VERSION,
        "samples": {
            "raw_bars_2023_2026": len(raw_bars),
            "raw_bars_2024": sum(1 for bar in raw_bars if START <= bar.trade_date <= END),
            "corporate_actions": len(actions),
            "qfq_bars_2024": len(qfq_2024),
            "ths_forward_2024": len(ths_fwd),
            "tencent_forward_2024": len(tx_fwd),
            "hfq_bars_2023_2026": len(hfq_all),
        },
        "migration": migration,
        "idempotency": {
            "corporate_actions": actions_idempotent,
            "raw_bars": raw_idempotent,
            "bars_qfq": qfq_idempotent,
        },
        "db_counts": {
            "raw_rows_003011": raw_count,
            "legacy_forward_rows_003011": legacy_forward,
            "qfq_rows_003011": qfq_count,
            "actions_rows_003011": actions_count,
        },
        "calendar_coverage": coverage,
        "events": factor_rows,
        "manual_example": manual,
        "daily_diff_2024": {"vs_ths": stats_ths, "vs_tencent": stats_tx},
        "not_found": actions_payload.get("not_found", []),
        "sources": {
            "raw_and_forward": "同花顺 d.10jqka.com.cn 日线（2026-12-19 抓取，样本见 tests/fixtures）",
            "tencent_forward": "腾讯备用入口 proxy.finance.qq.com（2026-12-19 抓取，样本见 tests/fixtures）",
            "corporate_actions": actions_payload.get("source"),
            "official_formula": "《深圳证券交易所交易规则（2026 年修订）》4.4.2，"
                                "http://docs.static.szse.cn/www/lawrules/rule/trade/W020260424690713155663.pdf",
        },
    }
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n查不到清单：")
    for item in actions_payload.get("not_found", []):
        print(f"  - {item}")
    print(f"\n报告已写入 {args.report}")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
