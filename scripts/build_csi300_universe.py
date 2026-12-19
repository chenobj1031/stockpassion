"""构建沪深300 point-in-time 成分/上市退市/ST 生效史表（Stage N1，不跑回测）。

输入（均已提交，来源为中证指数官网公告/附件、交易所/公司公告、巨潮风险警示检索）：
* ``pilot/csi300_anchor_20261218.json``：2026-12-18 官方当前名单（300 只）；
* ``pilot/csi300_adjustments_2023_2026.json``：8 次定期调整 + 3 次临时调整；
* ``pilot/csi300_stock_life_20261218.json``：并集 415 只的上市日/退市日/行情可得性；
* ``pilot/csi300_risk_status_20261218.json``：ST/风险警示生效日（含 3 只抽样参照）。

输出（研究库，只做加法）：
* ``index_membership``：2023-01-03 ~ 2026-12-18 每个交易日 300 只；
* ``index_adjustments``：每条调整公告日期/生效日期/调入调出/原因/URL；
* ``stock_life``：上市日、退市日/原因、行情可得性、回测资格；
* ``risk_status``：带生效日期的 ST 状态（不更新生产库）。

用法：
    python scripts/build_csi300_universe.py --db data/research_v1.db
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stockpassion import db  # noqa: E402
from stockpassion.models import RiskStatusEntry  # noqa: E402
from stockpassion.research.neutral_universe import risk_warning_on  # noqa: E402

DEFAULT_DB = ROOT / "data" / "research_v1.db"
DEFAULT_ANCHOR = ROOT / "pilot" / "csi300_anchor_20261218.json"
DEFAULT_ADJUSTMENTS = ROOT / "pilot" / "csi300_adjustments_2023_2026.json"
DEFAULT_LIFE = ROOT / "pilot" / "csi300_stock_life_20261218.json"
DEFAULT_RISK = ROOT / "pilot" / "csi300_risk_status_20261218.json"
DEFAULT_REPORT = ROOT / "data" / "reports" / "csi300_universe_v1" / "report.json"
INDEX_CODE = "000300.SH"


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def reconstruct_membership(
    anchor_codes: set[str],
    adjustments: list[dict],
    days: list[date],
) -> tuple[set[str], dict[date, list[str]]]:
    """以 anchor 为锚倒推初始名单，再正向生成每日成分；同时校验一致性。"""
    if len(anchor_codes) != 300:
        raise ValueError(f"锚点名单不是 300 只: {len(anchor_codes)}")
    events_by_date: dict[date, list[dict]] = defaultdict(list)
    for adj in adjustments:
        events_by_date[date.fromisoformat(adj["effective_date"])].append(adj)
    ordered_dates = sorted(events_by_date)

    # 倒推：anchor = 最后一天名单；逆序撤销每次调整
    members = set(anchor_codes)
    for eff in reversed(ordered_dates):
        for adj in sorted(events_by_date[eff], key=lambda x: x["announcement_id"], reverse=True):
            added = set(adj["added"])
            removed = set(adj["removed"])
            if len(added) != len(adj["added"]) or len(removed) != len(adj["removed"]):
                raise ValueError(f"{adj['announcement_id']} 调入/调出有重复代码")
            if added & removed:
                raise ValueError(f"{adj['announcement_id']} 调入与调出重叠")
            missing_in = sorted(added - members)
            already_in = sorted(removed & members)
            if missing_in or already_in:
                raise ValueError(
                    f"反推不一致 {eff} {adj['announcement_id']}: "
                    f"调入不在当前名单 {missing_in}，调出仍在当前名单 {already_in}")
            members = (members - added) | removed
            if len(members) != 300:
                raise ValueError(f"反推 {eff} 后成分数不是 300: {len(members)}")
    base_members = set(members)

    # 正向生成每日成分
    current = set(base_members)
    daily: dict[date, list[str]] = {}
    for day in days:
        for adj in sorted(events_by_date.get(day, []), key=lambda x: x["announcement_id"]):
            current.difference_update(adj["removed"])
            current.update(adj["added"])
        if len(current) != 300:
            raise ValueError(f"{day} 成分数不是 300: {len(current)}")
        daily[day] = sorted(current)
    if set(daily[days[-1]]) != anchor_codes:
        raise ValueError("正向重建 2026-12-18 名单与官方锚点不一致")
    return base_members, daily


def build_universe(
    conn: sqlite3.Connection,
    days: list[date],
    anchor_payload: dict,
    adjustments_payload: dict,
    life_payload: dict,
    risk_payload: dict,
) -> dict:
    anchor_codes = {row["code"] for row in anchor_payload["rows"]}
    if len(anchor_payload["rows"]) != 300 or len(anchor_codes) != 300:
        raise ValueError("anchor JSON 不是 300 只唯一代码")
    adjustments = [
        {"index_code": adjustments_payload.get("index_code", INDEX_CODE), **adj}
        for adj in adjustments_payload["adjustments"]
    ]
    for adj in adjustments:
        if date.fromisoformat(adj["effective_date"]) not in set(days):
            raise ValueError(f"调整生效日不在交易日历: {adj['effective_date']}")

    base_members, daily = reconstruct_membership(anchor_codes, adjustments, days)

    life_by_code = {item["code"]: item for item in life_payload["stocks"]}
    union_codes = set(anchor_codes)
    for adj in adjustments:
        union_codes.update(adj["added"])
        union_codes.update(adj["removed"])
    if set(life_by_code) != union_codes:
        raise ValueError(
            f"stock_life 代码集与并集不一致: missing={sorted(union_codes - set(life_by_code))[:5]} "
            f"extra={sorted(set(life_by_code) - union_codes)[:5]}")

    risk_by_code: dict[str, list[tuple[date, bool]]] = defaultdict(list)
    for item in risk_payload["entries"]:
        risk_by_code[item["code"]].append(
            (date.fromisoformat(item["effective_date"]), bool(item["is_st"])))
    for code in risk_by_code:
        risk_by_code[code].sort()

    # 校验：上市前/退市后不出现；成分内不得有 ST（若有需补月度剔除公告）
    pre_listing = []
    post_delisting = []
    st_overlap = []
    membership_rows: list[tuple[str, str]] = []
    for day in days:
        codes = daily[day]
        if len(codes) != 300 or len(set(codes)) != 300:
            raise ValueError(f"{day} 成分数/重复校验失败: {len(codes)}/{len(set(codes))}")
        for code in codes:
            info = life_by_code.get(code)
            if info is None:
                raise ValueError(f"{day} 成分 {code} 不在 stock_life")
            listing = date.fromisoformat(info["listing_date"])
            if day < listing:
                pre_listing.append((day.isoformat(), code, info["listing_date"]))
            if info.get("delisting_date"):
                delist = date.fromisoformat(info["delisting_date"])
                if day >= delist:
                    post_delisting.append((day.isoformat(), code, info["delisting_date"]))
            if risk_warning_on(risk_by_code.get(code, ()), day):
                st_overlap.append((day.isoformat(), code))
            membership_rows.append((day.isoformat(), code))
    if pre_listing:
        raise ValueError(f"上市前出现: {pre_listing[:5]} 共 {len(pre_listing)}")
    if post_delisting:
        raise ValueError(f"退市后出现: {post_delisting[:5]} 共 {len(post_delisting)}")
    if st_overlap:
        raise ValueError(f"成分内出现 ST（需补月度风险警示剔除公告）: {st_overlap[:5]} 共 {len(st_overlap)}")

    # 写入数据库（先写字典/事件，再写每日成分）
    db.upsert_index_adjustments(conn, adjustments)
    db.upsert_stock_life(conn, life_payload["stocks"])
    db.replace_index_membership(conn, INDEX_CODE, membership_rows)
    risk_entries = [
        RiskStatusEntry(
            code=item["code"],
            effective_date=date.fromisoformat(item["effective_date"]),
            is_st=bool(item["is_st"]),
            label=item.get("label"),
            reason=item.get("reason"),
            announcement_id=str(item.get("announcement_id") or ""),
            announcement_url=item.get("announcement_url"),
            note=item.get("note"),
        )
        for item in risk_payload["entries"]
    ]
    db.upsert_risk_status(conn, risk_entries)

    delisted = [
        {
            "code": item["code"], "name": item.get("name"),
            "delisting_date": item.get("delisting_date"),
            "delisting_reason": item.get("delisting_reason"),
            "price_data_available": bool(item.get("price_data_available")),
        }
        for item in life_payload["stocks"] if item.get("delisting_date")
    ]
    unavailable = [
        item["code"] for item in life_payload["stocks"]
        if not item.get("price_data_available")
    ]
    regular = [a for a in adjustments if a["event_type"] == "regular"]
    temporary = [a for a in adjustments if a["event_type"] == "temporary"]
    summary = {
        "index_code": INDEX_CODE,
        "window": [days[0].isoformat(), days[-1].isoformat()],
        "trading_days": len(days),
        "membership_rows": len(membership_rows),
        "daily_count_min": min(len(v) for v in daily.values()),
        "daily_count_max": max(len(v) for v in daily.values()),
        "union_stocks": len(union_codes),
        "adjustments": {
            "total": len(adjustments),
            "regular": len(regular),
            "temporary": len(temporary),
            "risk_warning_removals": 0,
            "regular_change_counts": [
                {"effective_date": a["effective_date"], "announcement_id": a["announcement_id"],
                 "removed": len(a["removed"]), "added": len(a["added"])}
                for a in regular
            ],
            "temporary_events": [
                {"effective_date": a["effective_date"], "announcement_id": a["announcement_id"],
                 "removed": a["removed"], "added": a["added"], "reason": a["reason"]}
                for a in temporary
            ],
        },
        "base_members_before_first_event": len(base_members),
        "anchor_20261218_count": len(anchor_codes),
        "delisted": delisted,
        "price_data_unavailable": unavailable,
        "risk_status_entries": len(risk_payload["entries"]),
        "risk_coverage": risk_payload.get("coverage"),
        "checks": {
            "daily_300": True,
            "no_duplicates": True,
            "no_pre_listing": True,
            "no_post_delisting": True,
            "no_st_overlap": True,
            "anchor_consistency": True,
        },
        "digests": {
            "index_membership": db.index_membership_digest(conn, INDEX_CODE),
            "index_adjustments": db.index_adjustments_digest(conn),
            "stock_life": db.stock_life_digest(conn),
            "risk_status": db.risk_status_digest(conn),
        },
    }
    return summary


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--anchor", type=Path, default=DEFAULT_ANCHOR)
    parser.add_argument("--adjustments", type=Path, default=DEFAULT_ADJUSTMENTS)
    parser.add_argument("--life", type=Path, default=DEFAULT_LIFE)
    parser.add_argument("--risk", type=Path, default=DEFAULT_RISK)
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    args = parser.parse_args()

    conn = db.connect(args.db)
    db.init_db(conn)
    calendar = db.load_trading_days(conn)
    days = list(calendar.trading_days(date(2023, 1, 3), date(2026, 12, 18)))
    summary = build_universe(
        conn, days,
        _load(args.anchor), _load(args.adjustments), _load(args.life), _load(args.risk))
    conn.close()
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("=== 沪深300 point-in-time 成分表（Stage N1） ===")
    print(f"交易日 N={summary['trading_days']}，每日成分 {summary['daily_count_min']}~"
          f"{summary['daily_count_max']} 只，成分行数={summary['membership_rows']}")
    print(f"并集股票 N={summary['union_stocks']}；调整事件 {summary['adjustments']['total']} 条"
          f"（定期 {summary['adjustments']['regular']}、临时 {summary['adjustments']['temporary']}、"
          f"风险警示剔除 {summary['adjustments']['risk_warning_removals']}）")
    print(f"退市成分股 N={len(summary['delisted'])}："
          + "，".join(f"{x['code']}({x['delisting_date']})" for x in summary["delisted"]))
    print(f"行情查不到（回测整只剔除）N={len(summary['price_data_unavailable'])}："
          f"{summary['price_data_unavailable']}")
    print(f"ST/风险警示状态条目 N={summary['risk_status_entries']}；"
          f"成分内 ST 重叠=0；上市前/退市后/重复/每日300 校验全部通过")
    for key, value in summary["digests"].items():
        print(f"  {key} 指纹={value}")
    print(f"报告：{args.report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
