"""生成 v2 规则卡 R2-17 的 19 只排除名单 v2_exclusions.csv。

口径（使用者 2026-12-22 拍板 A）：
* 9 只退市整理期查不到 + 15 只 ST 历史查不到，取并集 19 只全部不买并披露；
* 约 12 只本来可交易的退市股被额外剔除，占全样本 12/5438 = 0.2207% ≈ 0.22%，方向未知；
* 不改变 9+15 的原始查不到口径，只在回测评估时跳过。

输入：docs/v2_data/delisted_events_v1.json（巨潮公告检索结果）。
输出：v2_exclusions.csv（列：代码,类别,原因,公告/证据）。
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EVENTS_JSON = ROOT / "docs" / "v2_data" / "delisted_events_v1.json"
OUT = ROOT / "v2_exclusions.csv"

HEADERS = ["代码", "类别", "原因", "公告/证据"]


def build_rows(events_doc: dict) -> list[dict[str, str]]:
    st_rows = events_doc["st_supplement"]["rows"]
    cons_rows = events_doc["delist_consolidation"]["rows"]
    st_no = {r["code"]: r for r in st_rows if r["status"] == "no_announcement_found"}
    cons_no = {r["code"]: r for r in cons_rows if r["status"] == "no_announcement_found"}
    codes = sorted(set(st_no) | set(cons_no))
    rows: list[dict[str, str]] = []
    for code in codes:
        in_st = code in st_no
        in_cons = code in cons_no
        if in_st and in_cons:
            category = "ST历史查不到+退市整理期查不到"
        elif in_cons:
            category = "退市整理期查不到"
        else:
            category = "ST历史查不到"
        reasons: list[str] = []
        evidences: list[str] = []
        if in_st:
            reasons.append("巨潮全历史检索“风险警示/特别处理”无实施或撤销公告，无法确认 ST/*ST 历史")
            evidences.append("巨潮资讯网检索关键词=风险警示,特别处理（1990-01-01~2026-12-31）无记录")
        if in_cons:
            cr = cons_no[code]
            reasons.append("巨潮无“进入退市整理期”公告，终止上市公告未明确不进入退市整理期，无法判定整理期触发")
            evidences.append(
                f"终止上市公告：{cr.get('announcement_date') or '查不到'} "
                f"《{cr.get('announcement_title') or '查不到'}》"
                f"（announcement_id={cr.get('announcement_id') or '查不到'}，"
                f"摘牌日={cr.get('delist_date') or '查不到'}）"
            )
        rows.append({
            "代码": code,
            "类别": category,
            "原因": "；".join(reasons),
            "公告/证据": "；".join(evidences),
        })
    return rows


def main() -> int:
    events_doc = json.loads(EVENTS_JSON.read_text(encoding="utf-8"))
    rows = build_rows(events_doc)
    with OUT.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=HEADERS)
        writer.writeheader()
        writer.writerows(rows)
    print(f"[exclusions] N={len(rows)} -> {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
