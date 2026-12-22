"""价投 v2 回测报告（Markdown）：逐条验收 pass/fail、数据限制、N、19 只排除披露。"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from stockpassion.value_v2 import config as C


def _pct(x: Any, digits: int = 2) -> str:
    if x is None:
        return "查不到"
    return f"{float(x) * 100:.{digits}f}%"


def _pp(x: Any, digits: int = 2) -> str:
    if x is None:
        return "查不到"
    return f"{float(x):+.{digits}f}pp"


def _num(x: Any, digits: int = 4) -> str:
    if x is None:
        return "查不到"
    return f"{float(x):.{digits}f}"


def _pass_text(v: Any) -> str:
    if v is True:
        return "PASS"
    if v is False:
        return "FAIL"
    return "N/A"


def build_v2_report(
    result: Any,
    acceptance: Mapping[str, Any],
    *,
    exclusion_count: int = C.EXCLUSION_UNION_COUNT,
    estimated_tradeable: int = C.EXCLUSION_ESTIMATED_TRADEABLE,
    exclusion_share_pct: float = C.EXCLUSION_SHARE_PCT,
    extra_limitations: Sequence[str] = (),
) -> str:
    m = result.metrics
    lines: list[str] = []
    lines.append("# 价投 v2 全市场回测报告")
    lines.append("")
    lines.append(f"- 规则卡：`rules/value_investing_v2.md`（SHA256 `{C.RULE_CARD_SHA256}`）")
    lines.append(f"- 区间：{C.WINDOW_START}~{C.WINDOW_END}；初始资金 {C.INITIAL_CASH:,.0f} 元；现金收益 0%")
    lines.append(f"- 结论：**{'通过验收' if acceptance.get('overall_passed') else '未通过验收'}**")
    if acceptance.get("failed_rules"):
        lines.append(f"- 失败判据：{', '.join(acceptance['failed_rules'])}")
    if acceptance.get("stop_rule"):
        lines.append(f"- 停止规则：{acceptance['stop_rule']}")
    if acceptance.get("mechanical_reference_warning"):
        lines.append("")
        lines.append("> **参照警示（R2-08）**：未跑赢“36% 红利指数 + 64% 现金”机械对照，"
                     "主动选股相对简单配置无增量价值；是否改为指数化由使用者拍板。")
    lines.append("")
    lines.append("## 一、使用者拍板 A：19 只排除披露（R2-17）")
    lines.append("")
    lines.append(
        f"- 9 只退市整理期查不到 + 15 只 ST 历史查不到，取并集 **{exclusion_count} 只**，"
        "全部不买并披露；名单见 `v2_exclusions.csv`（列：代码、类别、原因、公告/证据）。"
    )
    lines.append(
        f"- 约 **{estimated_tradeable} 只**本来可交易的退市股被额外剔除，占全样本 "
        f"{estimated_tradeable}/{5438} = {estimated_tradeable / 5438 * 100:.4f}% ≈ "
        f"**{exclusion_share_pct:.2f}%**；方向未知。"
    )
    lines.append("- 原始 9+15 查不到口径未改动；仅在回测评估时跳过这 19 只。")
    detail = getattr(result.data, "exclusions_detail", {}) or {}
    if detail:
        lines.append("")
        lines.append("| 代码 | 类别 | 原因摘要 |")
        lines.append("|---|---|---|")
        for code in sorted(detail):
            row = detail[code]
            reason = (row.get("原因") or row.get("reason") or "").replace("|", "/")
            lines.append(f"| {code} | {row.get('类别') or row.get('category') or ''} | {reason[:80]} |")
    lines.append("")
    lines.append("## 二、逐条验收（R2-60 / R2-60A / R2-61~R2-64）")
    lines.append("")
    lines.append("| 编号 | 判据 | 阈值 | 实测 | 结果 | 备注 |")
    lines.append("|---|---|---|---|---|---|")
    for it in acceptance.get("items", []):
        actual = it.get("actual")
        if isinstance(actual, (int, float)) and it["rule_id"] in (
                "R2-60A", "R2-61", "R2-62", "R2-64"):
            actual_text = _pct(actual) if it["rule_id"] in ("R2-60A", "R2-61", "R2-62") else _num(actual, 4)
        elif isinstance(actual, dict):
            if "top3" in actual:
                actual_text = f"前三只 {_pct(actual.get('top3'))} / 单只 {_pct(actual.get('single'))}"
            elif "portfolio_annual" in actual:
                other = (actual.get("h00922_annual") if actual.get("h00922_annual") is not None
                         else actual.get("mechanical_annual"))
                actual_text = (f"组合年化 {_pct(actual.get('portfolio_annual'))} / "
                               f"对照 {_pct(other)}")
            else:
                actual_text = str(actual)
        elif isinstance(actual, list):
            actual_text = ", ".join(_pp(v) for v in actual)
        else:
            actual_text = str(actual)
        lines.append(
            f"| {it['rule_id']} | {it['name']} | {it['threshold']} | {actual_text} | "
            f"{_pass_text(it.get('passed'))} | {it.get('note') or ''} |"
        )
    lines.append("")
    lines.append(f"- 3 年滚动样本量：**N={acceptance.get('segment_n')}**；{acceptance.get('segment_note')}")
    lines.append("")
    if acceptance.get("rolling_segments"):
        lines.append("| 段 | 起始 | 结束 | 组合年化 | H00300 年化 | 超额 | 结果 |")
        lines.append("|---|---|---|---|---|---|---|")
        for i, seg in enumerate(acceptance["rolling_segments"], 1):
            lines.append(
                f"| {i} | {seg.get('start')} | {seg.get('end')} | "
                f"{_pct(seg.get('portfolio_annual_return'))} | {_pct(seg.get('h00300_annual_return'))} | "
                f"{_pp(seg.get('excess_annual_pp'))} | {_pass_text(seg.get('passed'))} |"
            )
    lines.append("")
    lines.append("## 三、关键指标")
    lines.append("")
    lines.append(f"- 全区间总收益：{_pct(m.get('total_return'))}；年化：{_pct(m.get('annual_return'))}"
                 f"（{_num(m.get('years'), 2)} 年）")
    lines.append(f"- 最大回撤：{_pct(m.get('max_drawdown'))}；夏普：{_num(m.get('sharpe'), 2)}；"
                 f"日均股票仓位：{_pct(m.get('avg_stock_position'))}")
    lines.append(f"- H00300：总收益 {_pct((m.get('benchmark_h00300') or {}).get('total_return'))}，"
                 f"年化 {_pct((m.get('benchmark_h00300') or {}).get('annual_return'))}")
    lines.append(f"- H00922：总收益 {_pct((m.get('benchmark_h00922') or {}).get('total_return'))}，"
                 f"年化 {_pct((m.get('benchmark_h00922') or {}).get('annual_return'))}")
    lines.append(f"- 机械对照 36% 红利 + 64% 现金：年化 "
                 f"{_pct((m.get('mechanical_36div_64cash') or {}).get('annual_return'))}（参照）")
    lines.append(f"- 收益集中度：前三只 {_pct(m.get('top3_contribution'))}，"
                 f"单只最高 {_pct(m.get('single_contribution'))}（N=1 组合）")
    lines.append(f"- 交易笔数：{m.get('trades')}；事件：{m.get('events')}")
    lines.append("")
    lines.append("## 四、季度调仓与仓位利用率")
    lines.append("")
    lines.append("| 调仓日 | 信号日 | N_pool | 硬门槛通过 | S>=60 | 买入候选 | 保留 | 新买候选 | 目标只数 | 单票权重 | 实际只数 | 实际股票仓位 | 现金 | 换手 | 成本 | 利用率不足 |")
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|")
    for st in result.rebalance_stats:
        lines.append(
            f"| {st['trade_date']} | {st['signal_date']} | {st['n_pool']} | {st['hard_pass']} | "
            f"{st['score_ge_60']} | {st['entry_candidates']} | {st['retained']} | {st['new_candidates']} | "
            f"{st['selected']} | {_pct(st['target_weight'])} | {st['actual_holdings']} | "
            f"{_pct(st['actual_stock_weight'])} | {_pct(st['cash_weight'])} | {_num(st['turnover'], 2)} | "
            f"{_num(st['costs'], 2)} | {'是' if st['utilization_insufficient'] else '否'} |"
        )
    lines.append("")
    lines.append(f"- 季度调仓日数：{len(result.rebalance_stats)}；"
                 f"“仓位利用率不足”季度数（N<16）："
                 f"{sum(1 for st in result.rebalance_stats if st['utilization_insufficient'])}")
    if result.rebalance_stats:
        last = result.rebalance_stats[-1]
        lines.append(f"- 最近调仓日行业权重（当前 EM2016，非 PIT）：{last.get('industry_weights')}")
    lines.append("")
    lines.append("## 五、数据限制与 N")
    lines.append("")
    limitations = [
        "行业分类：东财 F10 当前 EM2016 一级行业（27 个一级行业，5,438/5,438，金融 123 只），"
        "无历史 PIT 分类，**非 PIT**；不得据此调参（R2-12/R2-43/R2-70）。",
        "19 只排除：9 只退市整理期查不到 + 15 只 ST 历史查不到并集 19 只全部不买；"
        "约 12 只本来可交易退市股被额外剔除，12/5438=0.2207%≈0.22%，方向未知（使用者拍板 A）。",
        "216 只退市股：ST 覆盖 201/216（3 只巨潮公告补齐，15 只查不到）；"
        "退市整理期 120 只已解析、87 只公告明确不适用、9 只查不到；"
        "600145.SH 2011-10-28 *ST→ST 与 600705.SH 2012-08-30 *ST→ST 采用 pre-2021 合并记法，不影响 2021-2026。",
        "财务/公司行为：退市后报告按 delist_date 截断 818 条（816 条 notice_date>delist_date + "
        "600485.SH 2 条 notice_date 为空）；5 条重整计划转增按不调股数；4 条中报缺资产负债表字段"
        "仅当其为最新一期时不满足，不永久拉黑；7 只不足 3 份年报按资格不通过。",
        "审计意见非标、证监会立案调查、取消分红/分红政策重大变更：当前库查不到对应公告数据，"
        "未建模（R2-53 相关项）；不得用替代口径硬填。",
        "未进入退市整理期的退市股（含 87 只公告明确不适用）：若持有至退市日仍未能卖出，"
        "按 R2-55 剩余仓位按 0 计值。",
        "复权/停牌/公司行为：分红按除权除息日；送转股调整股数；滑点固定单边 0.1%；"
        "现金收益 0%；不建模冲击成本与容量（R2-77）。",
        "分红可持续分 P 的每股分红按 T-1 总股本折算为总额（未按历史股本变动逐年调整），"
        "属数据限制，不用于调参。",
        "3 年滚动 3 段：N=3 < 30，按纪律标注“不可用于调参”；精确起止交易日待陆核在开跑前冻结。",
        "H20269 红利低波全收益：当前未提供官方数据，查不到；仅 H00300/H00922 官方序列可用。",
        "回测只读现有全市场库/Release，不重抓历史；所有统计 N 随报表打印。",
    ]
    limitations.extend(extra_limitations)
    for text in limitations:
        lines.append(f"- {text}")
    lines.append("")
    lines.append("## 六、复现")
    lines.append("")
    lines.append("- 规则参数：`src/stockpassion/value_v2/config.py`（阈值/权重/成本写死，无调参入口）")
    lines.append("- 引擎：`src/stockpassion/value_v2/engine.py`；规则：`rules.py`；验收：`acceptance.py`")
    lines.append("- 排除名单：`v2_exclusions.csv`；数据：`data/value_market.db` + `data/v2_inputs.db` + `docs/v2_data/H00300_2021_2026.json` + `H00922_2021_2026.json`")
    lines.append("")
    return "\n".join(lines) + "\n"
