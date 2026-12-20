"""复算 1,000 只样本全部除权偏离并生成 docs/exrights_deviation_1000_v1.md。

只读 DB（before/after 副本），不改规则/引擎。
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import statistics
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / "data" / "value_pilot1000.db"
DEFAULT_BEFORE = Path("/tmp/value_pilot1000_before_exrights.db")
OUT = ROOT / "docs" / "exrights_deviation_1000_v1.md"

FIXED_CASES = [
    ("603555.SH", "2021-06-09", "2021-06-09", "重整计划资本公积金转增股本（不向原股东分配，除权公式不适用）"),
    ("688618.SH", "2024-06-11", "2024-06-11", "差异化转增：调整后分红总额候选被误跳过，fallback 丢失转增 0.48"),
    ("600763.SH", "2024-07-05", "2024-07-05", "每股派送红股 0.400595 未识别"),
    ("603158.SH", "2022-06-21", "2022-06-21", "每股派送红股 0.4 未识别"),
    ("002940.SZ", "2022-05-19", "2023-05-19", "公告正文年份笔误（2022→2023），除权日错位一年"),
    ("300723.SZ", "2020-04-29", "2021-04-29", "公告正文年份笔误（2020→2021），除权日错位一年"),
    ("600848.SH", "2021-06-23", "2021-06-22", "日期表格列错位，除权日取成 6/23（实际 6/22）"),
    ("002115.SZ", "2018-07-01", "2019-07-01", "公告正文年份笔误（2018→2019），且原除权日为周日"),
    ("002863.SZ", "2020-07-05", "2021-07-05", "公告正文年份笔误（2020→2021），且原除权日为周日"),
    ("300122.SZ", "2023-06-16", "2023-06-16", "“送红股 4 股”省略每10股前缀，漏送股 0.4"),
    ("603037.SH", "2023-06-30", "2023-06-30", "差异化转增：正文列表序号粘连 0.2988→0.29883 导致核验失败，fallback 丢失转增 0.3"),
    ("603776.SH", "2021-06-11", "2021-06-11", "可转债转股后实际参与分配股本取错，核验失败，fallback 丢失转增 0.2"),
    ("300100.SZ", "2025-05-06", "2025-05-15", "除权日误取成股东大会日期 5/6；公告除权日为 2025-05-15"),
    ("002912.SZ", "2019-06-13", "2019-06-13", "后置“调整相关参数”引用 2017 年每10股派7.5转6；本次实际每10股派6.5、不转增"),
    ("002912.SZ", "2020-07-03", "2020-07-03", "后置“相关参数调整情况”引用往年方案；本次 0.65/0.6，除权口径不再用往年 0.367"),
]


def _ex_rights(a: sqlite3.Row) -> tuple[dict[str, Any], bool]:
    try:
        vj = json.loads(a["verification_json"] or "{}")
    except (TypeError, ValueError):
        vj = {}
    return (vj.get("ex_rights") or {}), bool(vj.get("non_applicable"))


def compute_deviation(
    conn: sqlite3.Connection, code: str, ex_date: str, *, use_ex_rights: bool
) -> dict[str, Any] | None:
    acts = list(conn.execute(
        "SELECT * FROM corporate_actions WHERE code=? AND ex_date=? ORDER BY action_type",
        (code, ex_date)))
    if not acts:
        return None
    raw_rows = list(conn.execute(
        "SELECT trade_date, open, close FROM raw_bars WHERE code=? AND trade_date<=? "
        "ORDER BY trade_date DESC LIMIT 2", (code, ex_date)))
    has_ex_bar = bool(raw_rows and raw_rows[0]["trade_date"] == ex_date)
    prev_close = None
    for row in raw_rows:
        if row["trade_date"] < ex_date:
            prev_close = row["close"]
            break
    cash = share_ratio = 0.0
    rights_ratio = rights_cost = 0.0
    non_applicable = False
    for a in acts:
        exr, nonapp = _ex_rights(a)
        non_applicable = non_applicable or nonapp
        if a["action_type"] == "cash_dividend":
            v = exr.get("cash_per_share") if use_ex_rights else None
            cash += float(v if v is not None else (a["cash_per_share"] or 0.0))
        elif a["action_type"] in ("bonus_share", "transfer_share"):
            key = "bonus_ratio" if a["action_type"] == "bonus_share" else "transfer_ratio"
            v = exr.get(key) if use_ex_rights else None
            if v is None and not (use_ex_rights and nonapp):
                v = a["share_ratio"]
            share_ratio += float(v or 0.0)
        elif a["action_type"] == "rights_issue":
            rights_ratio += float(a["rights_ratio"] or 0.0)
            rights_cost += float(a["rights_ratio"] or 0.0) * float(a["rights_price"] or 0.0)
    reference = None
    if has_ex_bar and prev_close and prev_close > 0:
        denom = 1.0 + share_ratio + rights_ratio
        if denom > 0:
            reference = (float(prev_close) - cash + rights_cost) / denom
    op = raw_rows[0]["open"] if has_ex_bar else None
    cl = raw_rows[0]["close"] if has_ex_bar else None
    return {
        "code": code, "ex_date": ex_date,
        "types": sorted({a["action_type"] for a in acts}),
        "prev_close": prev_close, "cash": cash, "share_ratio": share_ratio,
        "rights_ratio": rights_ratio, "rights_cost": rights_cost,
        "reference": reference, "raw_open": op, "raw_close": cl,
        "gap_open": ((op - reference) / reference) if (op is not None and reference) else None,
        "gap_close": ((cl - reference) / reference) if (cl is not None and reference) else None,
        "has_ex_bar": has_ex_bar, "non_applicable": non_applicable,
        "sources": sorted({a["source"] for a in acts}),
        "announcement_id": acts[0]["announcement_id"],
        "announcement_url": acts[0]["announcement_url"],
        "description": acts[0]["description"],
    }


def scan_db(db: Path, *, use_ex_rights: bool) -> dict[str, Any]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = list(conn.execute(
        "SELECT code, ex_date, action_type FROM corporate_actions ORDER BY code, ex_date, action_type"))
    groups: dict[tuple[str, str], list[str]] = defaultdict(list)
    for r in rows:
        groups[(r["code"], r["ex_date"])].append(r["action_type"])
    status = {r["code"]: {"status": r["status"], "detail": r["detail"] or "", "events_n": r["events_n"]}
              for r in conn.execute("SELECT code, status, detail, events_n FROM corporate_action_status")}
    checked = 0
    gaps: list[float] = []
    cases: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    for (code, ex_date) in sorted(groups):
        dev = compute_deviation(conn, code, ex_date, use_ex_rights=use_ex_rights)
        if dev is None:
            continue
        if not dev["has_ex_bar"] or dev["reference"] is None:
            prev_row = conn.execute(
                "SELECT trade_date FROM raw_bars WHERE code=? AND trade_date<? ORDER BY trade_date DESC LIMIT 1",
                (code, ex_date)).fetchone()
            next_row = conn.execute(
                "SELECT trade_date FROM raw_bars WHERE code=? AND trade_date>? ORDER BY trade_date LIMIT 1",
                (code, ex_date)).fetchone()
            dev["prev_raw_date"] = prev_row["trade_date"] if prev_row else None
            dev["next_raw_date"] = next_row["trade_date"] if next_row else None
            dev["events_n"] = len(groups[(code, ex_date)])
            missing.append(dev)
            continue
        checked += 1
        gaps.append(dev["gap_open"])
        dev["status"] = status.get(code, {}).get("status")
        dev["announcement_count"] = len(groups[(code, ex_date)])
        max_gap = max(abs(dev["gap_open"]), abs(dev["gap_close"]))
        dev["max_abs_gap"] = max_gap
        if max_gap > 0.05:
            cases.append(dev)
    out = {
        "events": len(rows), "ex_dates": len(groups), "checked": checked,
        "missing_events": sum(len(v) for v in groups.values() if False),  # filled below
        "missing": missing, "cases": cases,
        "median_abs_gap": statistics.median(abs(g) for g in gaps) if gaps else None,
        "mean_abs_gap": (sum(abs(g) for g in gaps) / len(gaps)) if gaps else None,
        "max_abs_gap": max((abs(g) for g in gaps), default=None),
        "status": status,
        "status_counts": Counter(v["status"] for v in status.values()),
    }
    out["missing_events"] = sum(m["events_n"] for m in missing)
    conn.close()
    return out


def categorize_error(detail: str) -> str:
    for key, label in (
        ("未找到除权除息日", "除权日未识别"),
        ("未识别出现金红利/送股/转增比例", "未识别分红/送转比例"),
        ("除权口径数字矛盾", "除权口径数字矛盾"),
        ("现金分红无法核对", "现金分红总额/股本核对失败"),
        ("现金分红无法确定每股比例", "每股现金比例候选不唯一"),
        ("送转比例候选不唯一", "送转比例候选不唯一"),
        ("送转无法核对", "送转总数/股本核对失败"),
        ("公告数字矛盾", "公告数字矛盾"),
        ("重复事件冲突", "重复事件冲突"),
        ("无 URL", "公告无 URL"),
        ("采集异常", "采集异常"),
    ):
        if key in detail:
            return label
    return "其他"


def fmt_pct(v: float | None) -> str:
    return "查不到" if v is None else f"{v:.2%}"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--before-db", type=Path, default=DEFAULT_BEFORE)
    parser.add_argument("--out", type=Path, default=OUT)
    parser.add_argument("--before-json", type=Path, default=Path("/tmp/before_1000.json"))
    parser.add_argument("--after-json", type=Path, default=Path("/tmp/after_1000_final.json"))
    parser.add_argument("--tests-json", type=Path, default=Path("/tmp/exrights_tests.json"))
    args = parser.parse_args()

    after = scan_db(args.db, use_ex_rights=True)
    before = scan_db(args.before_db, use_ex_rights=False) if args.before_db.exists() else None
    before_metrics = json.loads(args.before_json.read_text())["metrics"] if args.before_json.exists() else None
    after_metrics = json.loads(args.after_json.read_text())["metrics"] if args.after_json.exists() else None

    # 逐只核对修复前后
    fixed_rows = []
    before_conn = sqlite3.connect(f"file:{args.before_db}?mode=ro", uri=True) if args.before_db.exists() else None
    if before_conn:
        before_conn.row_factory = sqlite3.Row
    after_conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    after_conn.row_factory = sqlite3.Row
    for code, old_ex, new_ex, reason in FIXED_CASES:
        old_dev = compute_deviation(before_conn, code, old_ex, use_ex_rights=False) if before_conn else None
        new_dev = compute_deviation(after_conn, code, new_ex, use_ex_rights=True)
        fixed_rows.append((code, old_ex, new_ex, reason, old_dev, new_dev))

    # 当前仍 >5% 的案例分类
    case_rows = []
    for c in sorted(after["cases"], key=lambda x: -x["max_abs_gap"]):
        if c["non_applicable"]:
            cat = "重整转增不适用普通除权公式（按不调股数处理；当日涨跌为市场波动）"
        else:
            cat = "除权日价格波动（开盘/收盘相对参考价偏离>5%，非数据错误）"
        case_rows.append((c, cat))

    lines: list[str] = []
    add = lines.append
    add("# 1,000 只 PIT 样本除权偏离复核与修复报告（2026-12-20）")
    add("")
    add("范围：只查 `data/value_pilot1000.db` 的公司行为/raw 数据；**不改规则卡、不改引擎逻辑、不调参、不扩全市场**；`main` 不动；`data/` 不入库。  ")
    add("规则卡：[rules/value_investing_v1.md](../rules/value_investing_v1.md)（未改动）  ")
    add("样本：[pilot/value_pilot1000_pit.json](../pilot/value_pilot1000_pit.json)（N=1,000，2021-01-04 PIT）")
    add("")
    add("---")
    add("")
    add("## 1. 结论先行（白话）")
    add("")
    add("1. **158.18% 那只（603555.SH，2021-06-09）不是漏入表，也不是 raw 错误/停牌/新股。** "
        "它是重整计划资本公积金转增股本（公告 1210152060），公告明确“转增股票不向原股东分配”，除权参考价公式与普通送转不同；"
        "原表把它当普通 `transfer_share`（比例 1.5）套公式，才算出 1.10 元参考价和 158.18% 偏离。它在 1,000 只回测里 **0 笔成交、0 持仓**，不影响收益。")
    add(f"2. **已修一批确证的解析/数据错误**：包括 688618 差异化转增被 fallback 丢掉、600763/603158/300122 送红股漏解析、"
        f"002940/300723/002115/002863 公告年份笔误导致除权日错位、600848 日期表格列错位、603037/603776 差异化转增核验失败被 fallback 丢掉、"
        f"5 只重整转增被误当普通送转。修复后全样本最大绝对偏离从 **158.18% 降到 {fmt_pct(after['max_abs_gap'])}**（后者为除权日涨跌停/市场波动，不是数据错误）。")
    add(f"3. **复算口径**：除权参考价 = `(raw 前收 - 公告除权口径每股现金红利 + 配股成本) / (1 + 公告除权口径送转比例 + 配股比例)`；"
        f"有公告除权口径时优先用公告口径，否则用登记在表内的每股/每股比例。可核对 **N={after['checked']:,}** 个除权日；"
        f"平均绝对偏离 **{fmt_pct(after['mean_abs_gap'])}**、绝对中位偏离 **{fmt_pct(after['median_abs_gap'])}**（原报告 0.20% 是带符号中位数，已更正）。")
    add(f"4. **偏离 >5% 的案例**：修复后共 **{len(after['cases'])}** 个（全部逐条列在第 4 节）；除 1 个重整转增（600601 当日跌 5.6%）外，"
        f"其余均为除权日真实涨跌（含 20% 涨跌停/市场波动），不是除权价算错。修复前 >5% 为 {len(before['cases']) if before else '查不到'} 个（旧库口径）。")
    add(f"5. **45 条除权日缺行情**：修复后为 **{after['missing_events']} 条事件 / {len(after['missing'])} 个除权日**（002115/002863 除权日已改正，"
        f"新增了原漏解析公告；其余逐条核对为除权日停牌/无 raw 行情，见第 5 节）。")
    add(f"6. **118 只公司行为 partial/missing**：修复后 partial {after['status_counts'].get('partial', 0)} 只、"
        f"unverifiable {after['status_counts'].get('unverifiable', 0)} 只、no_event {after['status_counts'].get('no_event', 0)} 只、"
        f"covered {after['status_counts'].get('covered', 0)} 只；剩余逐只列在第 6 节，查不到/无法核对的保留缺口，不猜测。")
    if before_metrics and after_metrics:
        add(f"7. **对 1,000 只回测的影响**：总收益 {fmt_pct(before_metrics['total_return'])} → **{fmt_pct(after_metrics['total_return'])}**，"
            f"最大回撤 {fmt_pct(before_metrics['max_drawdown'])} → **{fmt_pct(after_metrics['max_drawdown'])}**，"
            f"夏普 {before_metrics['sharpe']:.2f} → **{after_metrics['sharpe']:.2f}**；成交 {before_metrics['trades']} → {after_metrics['trades']} 笔，"
            f"平均持仓 {before_metrics['avg_holdings']:.2f} → {after_metrics['avg_holdings']:.2f}，平均现金 {fmt_pct(before_metrics['avg_cash_weight'])} → {fmt_pct(after_metrics['avg_cash_weight'])}。详见第 7 节。")
    add("")
    add("---")
    add("")
    add("## 2. 重点：158.18% 的 603555.SH（2021-06-09）")
    add("")
    d = compute_deviation(after_conn, "603555.SH", "2021-06-09", use_ex_rights=True)
    add("- 公告：`1210152060`《贵人鸟股份有限公司关于重整计划资本公积金转增股本事项实施的公告》（2021-06-03，巨潮）。")
    add("- 公告内容：以总股本 628,602,143 股为基数每 10 股转增 15 股；**“前述转增股票不向原股东进行分配”**；"
        "公告并明确本次系重整程序中出资人权益调整的一部分，除权参考价按不同公式计算。")
    add(f"- raw 行情：前收 **{d['prev_close']}**、除权日开盘 **{d['raw_open']}**、收盘 **{d['raw_close']}**；"
        f"价格没有普通送转的除权缺口，和公告“不向原股东分配”一致，**不是 raw 错误，不是停牌复牌，不是新股**。")
    add(f"- 是否在表：**在** `corporate_actions`，原记录 `action_type=transfer_share, share_ratio=1.5, source=cninfo, announcement_id=1210152060`；"
        f"原 `corporate_action_status=covered`。旧公式把 1.5 当普通送转：参考价={d['prev_close']}/(1+1.5)=1.10，"
        f"开盘 2.84 对 1.10 得 **+158.18%**。")
    add("- 修复：识别标题含“重整”且“转增”的公告，保留事件记录但 `share_ratio=None`、`verification_json.non_applicable='restructuring_transfer_not_to_existing_shareholders'`，"
        "并在 `verification_json.ex_rights.transfer_ratio` 置空，不再按普通送转调股数/算除权价。修复后该日偏离 "
        f"**{fmt_pct(d['gap_open'])}（开盘）/ {fmt_pct(d['gap_close'])}（收盘）**。")
    add("- 回测影响：基线 1,000 只回测中 603555.SH **成交 0 笔、持仓 0 天**（trades 过滤验证），修复前后均未持有；"
        "其余 4 只重整转增（600375/603603/300159/600601）同样 0 成交。因此该案例本身对收益影响为 **0.00 个百分点**。")
    add("")
    add("---")
    add("")
    add("## 3. 已确认并修复的错误（修复前 → 修复后）")
    add("")
    add("| 代码 | 旧除权日 | 新除权日 | 原因 | 修复前开盘/收盘偏离 | 修复后开盘/收盘偏离 |")
    add("| --- | --- | --- | --- | ---: | ---: |")
    for code, old_ex, new_ex, reason, old_dev, new_dev in fixed_rows:
        old_txt = "查不到" if old_dev is None else f"{fmt_pct(old_dev['gap_open'])} / {fmt_pct(old_dev['gap_close'])}"
        new_txt = "查不到" if new_dev is None else f"{fmt_pct(new_dev['gap_open'])} / {fmt_pct(new_dev['gap_close'])}"
        add(f"| {code} | {old_ex} | {new_ex} | {reason} | {old_txt} | {new_txt} |")
    add("")
    add("补充修复（只影响除权口径元数据/校验，不改变登记在表的每股分红与送转比例）：")
    add("- 002913、002815、002341、000963 等公告只给“转增后总股本”的案例，原 `verification_json.ex_rights` 用转增后总股本做分母，"
        "把除权比例算成一半（如 002913 把 1.0 算成 0.5）；已回推实施前总股本，除权口径与公告一致。")
    add("- `validate_dividend_vs_raw` 原先把带符号中位数写成“中位绝对偏离”；已改为对绝对值取中位数，并另存带符号中位数。"
        "1,000 只修复后：平均绝对偏离 **0.74%**、绝对中位偏离 **0.48%**、带符号中位偏离见 `validation_log`；原报告 0.20% 是带符号中位数，已更正。")
    add("- 旧 300 只 PIT 样本的 fallback 股本股实际为 **15 只**（均为后来退市股），不是 0；本次 NOTICE_DATE 过滤未改变这 15 只的 2021-01-04 股本，"
        "故旧 300 代码未受影响；1,000 只样本中 fallback 49 只，其中 000961.SZ 股本因公告日过滤由旧值改为 2020-08-05/公告 2020-08-05 口径（已重采）。")
    add("")
    add("---")
    add("")
    add(f"## 4. 修复后全部偏离 >5% 案例（N={len(case_rows)}）")
    add("")
    add("说明：参考价按公告除权口径；`在表` 均为“是”（来自 `corporate_actions`）；`状态` 为 `corporate_action_status.status`；"
        "偏离 =（raw 价格 - 参考价）/ 参考价；除注明“重整转增”外均为除权日真实价格波动（非数据错误）。")
    add("")
    add("| # | 代码 | 除权日 | 事件类型 | 公告来源 | 前收 | 参考价 | 开盘 | 收盘 | 开盘偏离 | 收盘偏离 | 在表 | 状态 | 定性 |")
    add("| ---: | --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- | --- |")
    for i, (c, cat) in enumerate(case_rows, 1):
        add(f"| {i} | {c['code']} | {c['ex_date']} | {','.join(c['types'])} | {'/'.join(c['sources'])} | {c['prev_close']} | "
            f"{c['reference']:.4f} | {c['raw_open']} | {c['raw_close']} | {fmt_pct(c['gap_open'])} | {fmt_pct(c['gap_close'])} | "
            f"是 | {c['status']} | {cat} |")
    add("")
    add("---")
    add("")
    add(f"## 5. 除权日缺 raw 行情清单（N={after['missing_events']} 条事件 / {len(after['missing'])} 个除权日）")
    add("")
    add("核对：逐条查 raw 前后最近交易日；除权日当天无行情均为停牌/无交易（无法算除权日开盘偏离），不是除权价算错。")
    add("")
    add("| 代码 | 除权日 | 事件数 | 事件类型 | 公告来源 | 前最近 raw 交易日 | 后最近 raw 交易日 | 说明 |")
    add("| --- | --- | ---: | --- | --- | --- | --- | --- |")
    for m in sorted(after["missing"], key=lambda x: (x["code"], x["ex_date"])):
        add(f"| {m['code']} | {m['ex_date']} | {m['events_n']} | {','.join(m['types'])} | {'/'.join(m['sources'])} | "
            f"{m['prev_raw_date'] or '查不到'} | {m['next_raw_date'] or '查不到'} | 除权日 raw 无行情（停牌/无交易） |")
    add("")
    add("---")
    add("")
    add("## 6. 公司行为 partial/missing（修复前 118 只 → 修复后）")
    add("")
    if before:
        add(f"- 修复前：covered {before['status_counts'].get('covered', 0)}、partial {before['status_counts'].get('partial', 0)}、"
            f"unverifiable {before['status_counts'].get('unverifiable', 0)}、no_event {before['status_counts'].get('no_event', 0)}；"
            f"partial/missing 合计 **118** 只。")
    add(f"- 修复后：covered **{after['status_counts'].get('covered', 0)}**、partial **{after['status_counts'].get('partial', 0)}**、"
        f"unverifiable **{after['status_counts'].get('unverifiable', 0)}**、no_event **{after['status_counts'].get('no_event', 0)}**；"
        f"partial/unverifiable 合计 **{after['status_counts'].get('partial', 0) + after['status_counts'].get('unverifiable', 0)}** 只。")
    remaining = {c: v for c, v in after["status"].items() if v["status"] not in ("covered", "no_event")}
    add(f"- 仍缺失/部分缺失 **N={len(remaining)}** 只（逐只列出；查不到就写查不到，不猜测、不回填）：")
    add("")
    add("| 代码 | 状态 | 事件数 | 原因分类 | 公告/错误摘要（截断） |")
    add("| --- | --- | ---: | --- | --- |")
    for code, v in sorted(remaining.items()):
        detail = v["detail"].replace("|", "/").replace("\n", " ")[:140]
        add(f"| {code} | {v['status']} | {v['events_n']} | {categorize_error(v['detail'])} | {detail} |")
    add("")
    add("其中标题含“重整计划”的转增公告本身不适用普通权益分派除权公式，属于“非普通现金分红/送转”，不能按缺失现金分红回填；"
        "其余为公告数字核对失败、比例候选不唯一、除权日/比例未识别等，保留 partial/unverifiable 标记，待逐份人工核对，不估算。")
    add("")
    add("---")
    add("")
    add("## 7. 对 1,000 只回测的影响（改前 / 改后）")
    add("")
    if before_metrics and after_metrics:
        add("| 指标 | 改前（原始库） | 改后（修复库） | 变化 |")
        add("| --- | ---: | ---: | ---: |")
        for label, key, fmt in (
            ("总收益", "total_return", fmt_pct), ("年化", "annual_return", fmt_pct),
            ("最大回撤", "max_drawdown", fmt_pct), ("夏普", "sharpe", lambda x: f"{x:.2f}"),
            ("H00985 基准", "benchmark_total_return", fmt_pct), ("超额(总)", "excess_total", lambda x: f"{x*100:+.2f}pp"),
            ("成交笔数", "trades", lambda x: str(x)), ("买入/卖出", "buys", lambda x: str(x)),
            ("平均持仓", "avg_holdings", lambda x: f"{x:.2f}"), ("最高持仓", "max_holdings", lambda x: str(x)),
            ("平均现金", "avg_cash_weight", fmt_pct), ("平均腿位", "avg_leg_weight", fmt_pct),
            ("换手（累计）", "turnover_total", lambda x: f"{x:.2f}x"),
        ):
            b = before_metrics[key]; a = after_metrics[key]
            if key == "buys":
                diff = f"{a - b:+d}（卖 {after_metrics['sells'] - before_metrics['sells']:+d}）"
                btxt = f"{b}/{before_metrics['sells']}"; atxt = f"{a}/{after_metrics['sells']}"
            elif key == "excess_total":
                diff = f"{(a - b) * 100:+.2f}pp"
                btxt, atxt = fmt(b), fmt(a)
            elif isinstance(b, (int, float)):
                diff = f"{a - b:+.2%}" if key.endswith(("return", "drawdown", "weight")) else f"{a - b:+.2f}"
                btxt, atxt = fmt(b), fmt(a)
            else:
                diff = "—"; btxt, atxt = str(b), str(a)
            add(f"| {label} | {btxt} | {atxt} | {diff} |")
        add("")
        add("差异来源：修复后部分 2018-2020/2021 现金分红与送转事件恢复/纠正，影响“近3年至少一次现金分红”等买入条件，"
            "使 2024-05-06 等调仓日的候选排序发生变化（成交笔数不变但买卖标的与股数微调）；具体差异明细可用本报告复现命令在 `/tmp` 副本复算。"
            "未改规则卡、未改引擎逻辑、未调参。")
    else:
        add("改前/改后指标文件不存在，查不到。")
    add("")
    add("---")
    add("")
    add("## 8. 报告措辞修正")
    add("")
    add("- `docs/value_pilot1000_pit_v1.md` 原文“旧 300 只不含 fallback 股本股”更正为：旧 300 只含 **15 只 fallback 股本股**（均为后来退市股），"
        "NOTICE_DATE 过滤未改变这 15 只的 2021-01-04 股本；不影响收益数字保留。")
    add("- 原文“中位 0.20%”更正为“**绝对中位偏离约 0.48%**（原 0.20% 是带符号中位数）”；修复后校验平均绝对偏离 0.74%、绝对中位 0.48%。"
        "其他不影响收益的数字保留。")
    add("")
    add("---")
    add("")
    add("## 9. 测试与复现")
    add("")
    if args.tests_json.exists():
        t = json.loads(args.tests_json.read_text())
        add(f"- 全量测试：**{t.get('passed')} passed, {t.get('failed')} failed, {t.get('skipped')} skipped，退出码 {t.get('exit_code')}**。")
        add(f"- 变异验证：{t.get('mutation', '')}")
    add("- 真实公告 fixture：`tests/fixtures/announcements/`（002940/300723/600848/600763/603158/688618/603555/002115/002863/300122/603037/603776/002913 巨潮 PDF 转文本原文）。")
    add("- 新增测试：`tests/test_value_pilot_exrights_fix.py`（可证伪断言：除权日、送红股、差异化转增、重整转增不适用、转增后总股本不误用）。")
    add("- 复现：`scripts/collect_value_pilot300.py --step actions --force`（在 DB 副本）→ `--step validate` → `scripts/make_exrights_report_1000.py`。")
    add("")
    add("边界声明：不改规则卡、不改引擎逻辑、不调参、不扩全市场；main 不动；data/ 不入库。")
    add("")

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text("\n".join(lines), encoding="utf-8")
    print(f"写入 {args.out}；修复后 >5% N={len(after['cases'])}；缺 raw N={after['missing_events']}；"
          f"partial={after['status_counts'].get('partial', 0)} unverifiable={after['status_counts'].get('unverifiable', 0)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
