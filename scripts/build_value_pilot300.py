"""冻结 300 只价投端到端小回测样本（抓数前冻结，不按数据好坏替换）。

分层口径（任务书）：
* 退市 30：来自 data/pit.db stock_life.status='delisted'，按退市年份 2021-2026 每年 5 只，
  同一年内按板块轮转，保证板块分散；预先指定纳入 600837（2025 退市券商，同时属于金融层）。
* ST 20：来自 data/pit.db risk_status；其中 5 只取自已选退市层（形成可解释的 ST×退市重叠），
  其余 15 只取自非退市风险警示股，按板块轮转并兼顾当前 ST 与历史 ST。
* 金融 20：当前分类静态名单近似（银行/券商/保险），预先指定纳入 601916（2023 配股样本）
  与 600837（退市券商，与退市层重叠）。
* 2021 后上市 30：stock_life.list_date >= 2021-01-04，按上市年份 2021-2026 每年 5 只，
  同一年内按板块轮转。
* 其余按板块和市值分层：从非退市、2021-01-04 前上市、非金融、从未 ST 的池子中，
  按板块配额（最大余数法）与市值五等分位分层等距抽取，补足去重后总数 300；
  预先指定纳入 300274（2024 转增样本）。

本脚本只读 data/pit.db、data/universe_snapshot_20261220.csv，不联网、不写数据库。
输出：pilot/value_pilot300.json。
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PIT_DB = ROOT / "data" / "pit.db"
SNAPSHOT = ROOT / "data" / "universe_snapshot_20261220.csv"
OUTPUT = ROOT / "pilot" / "value_pilot300.json"

AS_OF = "2026-12-18"
BOARD_ORDER = ("沪主板", "深主板", "创业板", "科创板")

# 当前分类静态名单近似（银行/券商/保险），非 PIT；只用于抽样本层，不用于规则判定。
FINANCIAL_STATIC = {
    "601916": "银行", "600000": "银行", "601398": "银行", "600036": "银行",
    "601288": "银行", "601988": "银行", "600016": "银行", "000001": "银行",
    "600030": "券商", "601688": "券商", "600999": "券商", "600837": "券商",
    "601211": "券商", "000776": "券商",
    "601318": "保险", "601601": "保险", "601628": "保险", "601336": "保险",
    "601319": "保险", "000627": "保险",
}

PRESPECIFIED = {
    "601916": "金融层预指定：2023 配股样本",
    "300274": "核心层预指定：2024 转增样本",
    "600837": "退市层/金融层预指定：2025 退市券商（重叠样本）",
}

DELIST_PER_YEAR = 5
ST_DELISTED_COUNT = 5
ST_LISTED_COUNT = 15
IPO_PER_YEAR = 5
TOTAL = 300
CAP_BUCKETS = 5


def round_robin(
    candidates: list[dict], count: int, key=lambda r: r["code"], *, keep_order: bool = False,
) -> list[dict]:
    """按 board 轮转抽取，保证板块分散；同板块内默认按 key 排序。"""
    ordered = list(candidates) if keep_order else sorted(
        candidates, key=lambda r: (BOARD_ORDER.index(r["board"]), key(r)))
    by_board: dict[str, list[dict]] = defaultdict(list)
    for item in ordered:
        by_board[item["board"]].append(item)
    boards = [b for b in BOARD_ORDER if by_board.get(b)]
    picked: list[dict] = []
    index = {b: 0 for b in boards}
    while len(picked) < count:
        progressed = False
        for board in boards:
            if len(picked) >= count:
                break
            if index[board] < len(by_board[board]):
                picked.append(by_board[board][index[board]])
                index[board] += 1
                progressed = True
        if not progressed:
            break
    return picked


def allocate_quotas(total: int, weights: dict[str, int]) -> dict[str, int]:
    """最大余数法按权重分配整数配额。"""
    weight_sum = sum(weights.values())
    if weight_sum == 0 or total == 0:
        return {k: 0 for k in weights}
    raw = {k: total * v / weight_sum for k, v in weights.items()}
    quotas = {k: int(math.floor(v)) for k, v in raw.items()}
    remainder = total - sum(quotas.values())
    keys = list(weights)
    order = sorted(keys, key=lambda k: (-(raw[k] - quotas[k]), keys.index(k)))
    for key in order[:remainder]:
        quotas[key] += 1
    return quotas


def pick_core(pool: list[dict], target: int) -> tuple[list[dict], dict]:
    """按板块配额 + 市值五等分位分层等距抽取。"""
    boards = [b for b in BOARD_ORDER if any(r["board"] == b for r in pool)]
    board_weights = {b: sum(1 for r in pool if r["board"] == b) for b in boards}
    board_quotas = allocate_quotas(target, board_weights)
    picked: list[dict] = []
    meta: dict[str, dict] = {}
    for board in boards:
        rows = sorted((r for r in pool if r["board"] == board),
                      key=lambda r: (r["mktcap_wan"], r["code"]))
        quota = board_quotas.get(board, 0)
        if quota <= 0 or not rows:
            continue
        bucket_weights = {}
        buckets: dict[int, list[dict]] = {}
        n = len(rows)
        for i, row in enumerate(rows):
            bucket = min(CAP_BUCKETS - 1, i * CAP_BUCKETS // n)
            buckets.setdefault(bucket, []).append(row)
        for b in range(CAP_BUCKETS):
            bucket_weights[str(b)] = len(buckets.get(b, []))
        bucket_quotas = allocate_quotas(quota, bucket_weights)
        for b in range(CAP_BUCKETS):
            rows_b = buckets.get(b, [])
            q = bucket_quotas.get(str(b), 0)
            if q <= 0 or not rows_b:
                continue
            if q >= len(rows_b):
                chosen = rows_b
            else:
                # 等距抽取：取每个分层的中心位置
                chosen = [rows_b[int((i + 0.5) * len(rows_b) / q)] for i in range(q)]
            for row in chosen:
                picked.append(row)
                meta[row["code"]] = {
                    "board": board,
                    "market_cap_bucket": b + 1,
                    "bucket_n": len(rows_b),
                }
    return picked, meta


def main() -> int:
    conn = sqlite3.connect(f"file:{PIT_DB}?mode=ro", uri=True)
    life = {
        row[0]: {
            "code": row[0], "list_date": row[1], "delist_date": row[2],
            "board": row[3], "status": row[4],
        }
        for row in conn.execute(
            "SELECT code, list_date, delist_date, board, status FROM stock_life")
    }
    risk: dict[str, list[tuple[str, str | None, str]]] = defaultdict(list)
    for code, start, end, typ in conn.execute(
            "SELECT code, start_date, end_date, type FROM risk_status ORDER BY code, start_date"):
        risk[code].append((start, end, typ))
    conn.close()

    snapshot_rows = list(csv.DictReader(SNAPSHOT.open(encoding="utf-8")))
    snapshot = {
        row["code"]: {
            "code": row["code"],
            "name": row["name"],
            "board": row["board"],
            "mktcap_wan": float(row["mktcap_wan"]) if row.get("mktcap_wan") else None,
        }
        for row in snapshot_rows
        if row["board"] != "北交所"
    }
    assert len(snapshot) == 5222, f"沪深 A 快照应为 5222，实际 {len(snapshot)}"

    def is_st_on(code: str, day: str) -> bool:
        for start, end, _ in risk.get(code, []):
            if start <= day and (end is None or day < end):
                return True
        return False

    selected: dict[str, dict] = {}

    def add(code: str, stratum: str, note: str = "") -> dict:
        info = life[code]
        snap = snapshot.get(code) or {}
        entry = selected.get(code)
        if entry is None:
            entry = {
                "code": code,
                "name": snap.get("name"),
                "board": info["board"],
                "list_date": info["list_date"],
                "delist_date": info["delist_date"],
                "status": info["status"],
                "mktcap_wan": snap.get("mktcap_wan"),
                "strata": [],
                "tags": [],
                "notes": [],
            }
            selected[code] = entry
        if stratum not in entry["strata"]:
            entry["strata"].append(stratum)
        if note:
            entry["notes"].append(note)
        return entry

    # 1) 退市 30：每年 5 只，板块轮转；2025 年强制纳入 600837
    delisted_all = [
        {**v, "name": (snapshot.get(c) or {}).get("name"), "mktcap_wan": None}
        for c, v in life.items() if v["status"] == "delisted"
    ]
    delisted_by_year: dict[str, list[dict]] = defaultdict(list)
    for row in delisted_all:
        delisted_by_year[str(row["delist_date"])[:4]].append(row)
    delisted_picked: list[dict] = []
    for year in ("2021", "2022", "2023", "2024", "2025", "2026"):
        candidates = delisted_by_year.get(year, [])
        forced = [r for r in candidates if r["code"] == "600837"] if year == "2025" else []
        rest = [r for r in candidates if r["code"] not in {f["code"] for f in forced}]
        picked = forced + round_robin(rest, DELIST_PER_YEAR - len(forced))
        assert len(picked) == DELIST_PER_YEAR, f"{year} 退市样本不足"
        for row in picked:
            note = f"退市层：{row['delist_date']} 退市，按退市年份/板块轮转抽中"
            if row["code"] == "600837":
                note += "；预指定（2025 退市券商）"
            add(row["code"], "退市", note)
            delisted_picked.append(row)

    # 2) ST 20：5 只取自退市层中的风险警示股 + 15 只非退市风险警示股
    st_from_delisted = [r for r in delisted_picked if r["code"] in risk]
    st_from_delisted = sorted(st_from_delisted, key=lambda r: (BOARD_ORDER.index(r["board"]), r["code"]))
    assert len(st_from_delisted) >= ST_DELISTED_COUNT, "退市层中可重叠 ST 样本不足 5 只"
    st_from_delisted = st_from_delisted[:ST_DELISTED_COUNT]
    for row in st_from_delisted:
        intervals = risk[row["code"]]
        add(row["code"], "ST", f"ST 层（与退市层重叠）：风险警示区间 {len(intervals)} 段")
    st_listed_pool = [
        {**v, "name": (snapshot.get(c) or {}).get("name"),
         "mktcap_wan": float(snapshot[c]["mktcap_wan"]) if snapshot.get(c, {}).get("mktcap_wan") else None}
        for c, v in life.items() if v["status"] == "listed" and c in risk
    ]
    # 交替取“当前 ST（as_of 2026-12-18）”与“历史 ST”，再按板块轮转
    active = sorted(
        (r for r in st_listed_pool if is_st_on(r["code"], AS_OF)),
        key=lambda r: (BOARD_ORDER.index(r["board"]), r["code"]))
    historical = sorted(
        (r for r in st_listed_pool if not is_st_on(r["code"], AS_OF)),
        key=lambda r: (BOARD_ORDER.index(r["board"]), r["code"]))
    # 先按当前/历史交替排好，再按板块轮转抽取，兼顾状态与板块分散
    interleaved: list[dict] = []
    for i in range(max(len(active), len(historical))):
        if i < len(active):
            interleaved.append(active[i])
        if i < len(historical):
            interleaved.append(historical[i])
    st_listed_picked = round_robin(interleaved, ST_LISTED_COUNT, keep_order=True)
    for row in st_listed_picked:
        state = "当前 ST" if is_st_on(row["code"], AS_OF) else "历史 ST（as_of 非 ST）"
        add(row["code"], "ST", f"ST 层：{state}，风险警示区间 {len(risk[row['code']])} 段")

    # 3) 金融 20：静态名单（预先指定 601916、600837）
    for code, subtype in FINANCIAL_STATIC.items():
        assert code in life, f"金融静态名单代码不在 stock_life: {code}"
        note = f"金融层：静态名单近似（{subtype}）"
        if code in PRESPECIFIED:
            note += f"；{PRESPECIFIED[code]}"
        add(code, "金融", note)

    # 4) 2021 后上市 30：每年 5 只，板块轮转
    ipo_pool = [
        {**v, "name": (snapshot.get(c) or {}).get("name"),
         "mktcap_wan": float(snapshot[c]["mktcap_wan"]) if snapshot.get(c, {}).get("mktcap_wan") else None}
        for c, v in life.items()
        if v["status"] == "listed" and v["list_date"] and v["list_date"] >= "2021-01-04"
    ]
    ipo_by_year: dict[str, list[dict]] = defaultdict(list)
    for row in ipo_pool:
        ipo_by_year[row["list_date"][:4]].append(row)
    for year in ("2021", "2022", "2023", "2024", "2025", "2026"):
        picked = round_robin(ipo_by_year.get(year, []), IPO_PER_YEAR)
        assert len(picked) == IPO_PER_YEAR, f"{year} 后上市样本不足"
        for row in picked:
            add(row["code"], "2021后上市",
                f"2021 后上市层：{row['list_date']} 上市，按上市年份/板块轮转抽中")

    # 5) 其余（核心层）：补足去重后总数 300，按板块 + 市值五等分位分层
    core_target = TOTAL - len(selected)
    special_codes = set(selected)
    core_pool = []
    for code, info in life.items():
        if info["status"] != "listed":
            continue
        if not info["list_date"] or info["list_date"] >= "2021-01-04":
            continue
        if code in special_codes:
            continue
        if code in FINANCIAL_STATIC:
            continue
        if code in risk:
            continue
        snap = snapshot.get(code)
        if not snap or snap.get("mktcap_wan") is None:
            continue
        core_pool.append({
            "code": code, "name": snap["name"], "board": info["board"],
            "mktcap_wan": snap["mktcap_wan"], "list_date": info["list_date"],
        })
    picked_core, core_meta = pick_core(core_pool, core_target)
    # 预指定 300274：若未抽中，与同板块同市值分层内市值最接近的已选股交换
    if "300274" not in {r["code"] for r in picked_core}:
        row_300274 = next((r for r in core_pool if r["code"] == "300274"), None)
        assert row_300274 is not None, "300274 不在核心候选池"
        ranked = sorted((r for r in core_pool if r["board"] == row_300274["board"]),
                        key=lambda r: (r["mktcap_wan"], r["code"]))
        idx = next(i for i, r in enumerate(ranked) if r["code"] == "300274")
        bucket = min(CAP_BUCKETS - 1, idx * CAP_BUCKETS // len(ranked))
        same_bucket = [
            r for r in picked_core
            if r["board"] == row_300274["board"]
            and min(CAP_BUCKETS - 1, next(i for i, x in enumerate(ranked) if x["code"] == r["code"]) * CAP_BUCKETS // len(ranked)) == bucket
        ]
        swap_out = min(same_bucket, key=lambda r: abs(ranked.index(next(x for x in ranked if x["code"] == r["code"])) - idx)) if same_bucket else min(
            (r for r in picked_core if r["board"] == row_300274["board"]),
            key=lambda r: abs(r["mktcap_wan"] - row_300274["mktcap_wan"]))
        picked_core = [r for r in picked_core if r["code"] != swap_out["code"]]
        picked_core.append(row_300274)
        core_meta["300274"] = {
            "board": row_300274["board"],
            "market_cap_bucket": bucket + 1,
            "bucket_n": sum(1 for r in ranked if min(CAP_BUCKETS - 1, ranked.index(r) * CAP_BUCKETS // len(ranked)) == bucket),
            "swap_out": swap_out["code"],
        }
        core_meta.setdefault(swap_out["code"], {})["swapped_out_for"] = "300274"
    for row in picked_core:
        meta = core_meta.get(row["code"], {})
        note = (
            f"核心层：{row['board']} 市值第{meta.get('market_cap_bucket', '?')}/5 分位"
            f"（分层 N={meta.get('bucket_n', '?')}）等距抽中"
        )
        if row["code"] == "300274":
            note += "；预指定（2024 转增样本）"
        if meta.get("swapped_out_for"):
            note += f"；为纳入 {meta['swapped_out_for']} 让位（预指定替换）"
        add(row["code"], "核心", note)

    assert len(selected) == TOTAL, f"去重后总数应为 {TOTAL}，实际 {len(selected)}"
    assert "300274" in selected and "601916" in selected, "预指定样本缺失"

    # 整理输出（统一为 600000.SH / 000001.SZ 规范代码）
    def canonical(code6: str, board: str) -> str:
        return f"{code6}.SH" if board in ("沪主板", "科创板") else f"{code6}.SZ"

    stocks = []
    overlaps = []
    for code in sorted(selected):
        entry = selected[code]
        entry["code"] = canonical(code, entry["board"])
        entry["strata"] = sorted(entry["strata"], key=lambda s: ["退市", "ST", "金融", "2021后上市", "核心"].index(s))
        if len(entry["strata"]) > 1:
            overlaps.append({
                "code": entry["code"],
                "name": entry["name"],
                "strata": entry["strata"],
                "explanation": "；".join(entry["notes"]),
            })
        stocks.append(entry)

    counts = {
        "total_unique": len(stocks),
        "strata_memberships": dict(Counter(s for e in stocks for s in e["strata"])),
        "board": dict(Counter(e["board"] for e in stocks)),
        "status": dict(Counter(e["status"] for e in stocks)),
        "overlap_count": len(overlaps),
        "core_target_nominal": 200,
        "core_backfill_for_overlap": len(stocks) - 200 - (sum(1 for e in stocks if any(s != "核心" for s in e["strata"]))),
    }
    payload = {
        "version": 1,
        "created_on": date.today().isoformat(),
        "frozen_before_fetch": True,
        "purpose": "300 只价投端到端小回测样本（规则卡 v1.3）；抓数前冻结，名单不按数据好坏替换。",
        "as_of": AS_OF,
        "rule_card": "rules/value_investing_v1.md",
        "inputs": {
            "pit_db": "data/pit.db",
            "pit_stock_life_sha256": hashlib.sha256(PIT_DB.read_bytes()).hexdigest(),
            "snapshot": "data/universe_snapshot_20261220.csv",
            "snapshot_sha256": hashlib.sha256(SNAPSHOT.read_bytes()).hexdigest(),
        },
        "selection": {
            "delisted": "退市 30：2021-2026 每年 5 只，按板块轮转；2025 预指定 600837",
            "st": "ST 20：5 只取自退市层风险警示股 + 15 只非退市风险警示股（当前/历史交替，板块轮转）",
            "financial": "金融 20：当前分类静态名单近似（8 银行 + 6 券商 + 6 保险）；预指定 601916、600837",
            "ipo_after_2021": "2021 后上市 30：2021-2026 每年 5 只，按板块轮转",
            "core": "核心层：补足去重后 300；按板块配额（最大余数法）+ 市值五等分位等距抽取；预指定 300274",
            "overlap_rule": "允许分层重叠；重叠后核心层补足到总数 300，逐只说明",
        },
        "prespecified": PRESPECIFIED,
        "counts": counts,
        "overlaps": overlaps,
        "stocks": stocks,
    }
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"写入 {OUTPUT.relative_to(ROOT)}：去重后 N={len(stocks)}")
    print(f"分层成员数（含重叠）: {counts['strata_memberships']}")
    print(f"板块分布: {counts['board']}；状态: {counts['status']}")
    print(f"重叠 N={len(overlaps)}：")
    for item in overlaps:
        print(f"  - {item['code']} {item['name'] or '名称查不到'} strata={item['strata']} 说明={item['explanation']}")
    print(f"预指定样本检查: 300274={'在' if '300274' in selected else '缺'}，601916={'在' if '601916' in selected else '缺'}，600837={'在' if '600837' in selected else '缺'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
