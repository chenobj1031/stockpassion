#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import csv, os, json, collections

OUT = '/tmp/prob/out'
DOC = '/workspace/stockpassion-91o8ukq3/docs/probability_baseline_v1.md'

summary = list(csv.DictReader(open(f'{OUT}/summary.csv', encoding='utf-8-sig')))
worst = list(csv.DictReader(open(f'{OUT}/worst3.csv', encoding='utf-8-sig')))
gaps = list(csv.DictReader(open(f'{OUT}/data_gaps.csv', encoding='utf-8-sig')))
meta = json.load(open(f'{OUT}/meta.json', encoding='utf-8'))
windows = list(csv.DictReader(open(f'{OUT}/signal_windows.csv', encoding='utf-8-sig')))

ASSETS = ['沪深300', '中证1000', '红利', '成长', '周期', '国债']

def num(v):
    if v is None or v == '':
        return None
    return float(v)

def fp(v, plus=True, digits=1, suffix='%'):
    x = num(v)
    if x is None:
        return '—'
    return (f'{x:+.{digits}f}' if plus else f'{x:.{digits}f}') + suffix

def cell_ci(ratio, lo, hi):
    r = num(ratio)
    if r is None:
        return '—'
    l = num(lo); h = num(hi)
    if l is None:
        return f'{r:.1f}%'
    return f'{r:.1f}% [{l:.1f}–{h:.1f}]'

def cell_mean_med(m, md):
    if num(m) is None:
        return '—'
    return f'{num(m):+.1f}% / {num(md):+.1f}%'

def ncell(n, days, ep):
    n = num(n)
    if n is None:
        return '—'
    return f'{int(n)}（日{int(num(days) or 0)}/段{int(num(ep) or 0)}）'

def row_available(r):
    return r.get('cheap_n_ind', '') != ''

def quick_tables():
    out = []
    specs = []
    for metric in ['PE_TTM']:
        for c, e in [(20,80),(30,70),(40,60)]:
            specs.append(('val', f'估值-{metric}-{c}/{e}', f'PE {c}/{e}'))
    for thr in [20,30,40]:
        specs.append(('dd', f'回撤≥{thr}% vs ≤5%', f'回撤≥{thr}%'))
    for c, e in [(70,30),(80,20),(90,10)]:
        specs.append(('sp', f'股债性价比≥{c}% vs ≤{e}%', f'性价比 {c}/{e}'))
    for h in [1, 3, 5]:
        lines = []
        lines.append(f'### 方向速查（持有期 {h} 年，单元格=便宜正收益比例−贵正收益比例，百分点）\n')
        head = '| 品种 | ' + ' | '.join(x[2] for x in specs) + ' |'
        sep = '|---|' + '|'.join(['---:'] * len(specs)) + '|'
        lines += [head, sep]
        for a in ASSETS:
            cells = []
            for _, combo, _ in specs:
                cand = [r for r in summary if r['asset'] == a and r['combo'] == combo and r['horizon_y'] == str(h)]
                if not cand:
                    cells.append('—'); continue
                r = cand[0]
                if not row_available(r):
                    cells.append('不适用' if a == '国债' else '查不到')
                    continue
                if r['robust_flag'] == '样本不足' or num(r['diff_pp']) is None:
                    cells.append('样本不足')
                else:
                    d = num(r['diff_pp'])
                    mark = ''
                    if d > 0:
                        mark = '*' if r['robust_flag'].startswith('是') else '†'
                    cells.append(f'{d:+.1f}{mark}')
            lines.append('| ' + a + ' | ' + ' | '.join(cells) + ' |')
        lines.append('\n> 图例：无标记 = 无优势（差值≤0）；`*` = 正差但剔除最强 1–2 次后消失；`†` = 正差且剔除最强 2 次后仍为正（仍须看 N）；`样本不足` = 任一侧 N<3 或缺一侧；`查不到/不适用` 见缺口清单。\n')
        out.append('\n'.join(lines))
    return '\n'.join(out)

def overall_counts():
    lines = ['| 持有期 | 可算组合行数（不含查不到/不适用） | 无优势（差≤0） | 正差但仅靠1–2次 | 正差且剔除最强2次仍正 | 样本不足 | 查不到/不适用行数 |',
             '|---|---:|---:|---:|---:|---:|---:|']
    for h in ['1','3','5']:
        rows = [r for r in summary if r['horizon_y'] == h]
        av = [r for r in rows if row_available(r)]
        na = len(rows) - len(av)
        c = collections.Counter()
        for r in av:
            f = r['robust_flag']
            if f == '样本不足': c['ins'] += 1
            elif f == '无优势': c['no'] += 1
            elif f.startswith('是'): c['rel'] += 1
            elif f.startswith('否'): c['rob'] += 1
            else: c['ins'] += 1
        lines.append(f'| {h}年 | {len(av)} | {c["no"]} | {c["rel"]} | {c["rob"]} | {c["ins"]} | {na} |')
    return '\n'.join(lines)

def asset_section(a):
    lines = [f'### {a}\n']
    notes = {
        '沪深300': '收益 H00300 全收益（2005-01-04～2026-12-22，5,337 个交易日）；价格回撤用 000300（2005-01-04～2026-12-22）；PE_TTM 用中证 H00300（2018-01-02～2026-12-22，2,318 日）；PB/股息率历史查不到。',
        '中证1000': '收益 H00852 全收益（2005-01-04～2026-12-22，5,337 日；中证官网历史为回补数据）；价格回撤用 000852；PE_TTM 用中证 H00852（2018-2026）；PB/股息率历史查不到。',
        '红利': '收益 H00922 中证红利全收益（2005-01-04～2026-12-22，5,337 日）；价格回撤用 000922；PE_TTM 用中证 H00922（2018-2026）；PB/股息率历史查不到。',
        '成长': '价格/收益 = 创业板50（399673，新浪，2014-06-18 起，仅价格）与科创50（000688，中证，2020-01-02 起，仅价格）等权日再平衡，共同起点 2020-01-02（1,690 日）；回撤信号需 3 年历史，最早 2023-01-03。两者均无全收益序列；组合估值（PE/PB/股息率）与股债性价比查不到。',
        '周期': '价格/收益 = 中证 000820 煤炭、000819 有色、000813 化工、930606 钢铁等权日再平衡；共同起点 2009-01-05（4,366 日），回撤信号最早 2012-01-05。PE_TTM = 同 4 只中证指数 PE 调和平均（2018-2026，2,318 日）；PB/股息率 = 申万 801950/801050/801030/801040 等权平均（2021-12-13 起，1,209 日；与 PE/价格编制不同，见缺口清单）。',
        '国债': '10 年国债收益率（东财，2005-01-04～2026-12-22，5,493 日）按概率声明公式合成总回报；2005-2026 年化约 4.79%、最大回撤约 −10.04%；无 PE/PB/股息率，估值与股债性价比不适用。',
    }
    lines.append('数据口径：' + notes[a] + '\n')
    rows = [r for r in summary if r['asset'] == a and row_available(r)]
    lines.append('| 信号 / 阈值 | 持有期 | 便宜 N（独立；日/段） | 便宜 正收益比例（Wilson 95%区间） | 便宜 正收益 均值/中位 | 贵 N（独立；日/段） | 贵 正收益比例（Wilson 95%区间） | 贵 正收益 均值/中位 | 差（pp） | 剔除最强1/2次后差（pp） | 稳健性判定 | 样本量标注 |')
    lines.append('|---|---:|---|---|---|---|---|---|---:|---|---|---|')
    for r in rows:
        lines.append('| ' + ' | '.join([
            r['combo'], r['horizon_y'] + '年',
            ncell(r['cheap_n_ind'], r['cheap_n_days'], r['cheap_n_episodes']),
            cell_ci(r['cheap_pos_ratio_pct'], r['cheap_ci_lo_pct'], r['cheap_ci_hi_pct']),
            cell_mean_med(r['cheap_pos_mean_pct'], r['cheap_pos_median_pct']),
            ncell(r['exp_n_ind'], r['exp_n_days'], r['exp_n_episodes']),
            cell_ci(r['exp_pos_ratio_pct'], r['exp_ci_lo_pct'], r['exp_ci_hi_pct']),
            cell_mean_med(r['exp_pos_mean_pct'], r['exp_pos_median_pct']),
            (f"{num(r['diff_pp']):+.1f}" if num(r['diff_pp']) is not None else '—'), ((f"{num(r['diff_excl1_pp']):+.1f}" if num(r['diff_excl1_pp']) is not None else '—') + ' / ' + (f"{num(r['diff_excl2_pp']):+.1f}" if num(r['diff_excl2_pp']) is not None else '—')) if num(r['diff_pp']) is not None else '—',
            r['robust_flag'], r['sample_flag'],
        ]) + ' |')
    lines.append('\n> 注：N = 独立窗口（按持有期贪心去重，互不重叠）；括号内“日”= 该侧全部信号日数，“段”= 已到期信号日的连续段数。同一行两侧 N 均 <30 时一律标“不可用于调参，仅作案例”；所有信号的“全部信号日重叠正收益比例”见 `summary.csv` 的 `*_all_days_pos_ratio_pct` 列。\n')
    # unavailable families
    un = [r for r in summary if r['asset'] == a and not row_available(r) and r['horizon_y'] == '1']
    if un:
        grouped = collections.OrderedDict()
        for r in un:
            key = (r['signal'], r['note'])
            grouped.setdefault(key, []).append(r['combo'])
        lines.append('**查不到 / 不适用（全部阈值 × 1/3/5 年同此结论，明细见 CSV）：**\n')
        for (sig, note), combos in grouped.items():
            if sig == 'valuation' and a in ('国债', '成长'):
                lab = '估值-PE_TTM / PB / 股息率（三档阈值 20/80、30/70、40/60）'
            elif sig == 'valuation':
                lab = '估值-PB / 股息率（三档阈值 20/80、30/70、40/60）'
            elif sig == 'spread':
                lab = '股债性价比（三档阈值 70/30、80/20、90/10）'
            else:
                lab = sig
            lines.append(f'- {lab}：1/3/5 年全部 → {note}')
        lines.append('')
    # worst 3 table
    wrows = [w for w in worst if w['asset'] == a]
    if wrows:
        lines.append('**最差 3 次（独立窗口口径；格式：日期 当日持有期收益（该日之后 1y / 3y / 5y 收益，未到期标未到期））**\n')
        lines.append('| 信号 / 阈值 | 持有期 | 便宜侧最差 3 次 | 贵侧最差 3 次 |')
        lines.append('|---|---:|---|---|')
        keys = []
        seen = set()
        for w in wrows:
            k = (w['combo'], w['horizon_y'])
            if k not in seen:
                seen.add(k); keys.append(k)
        def wcell(combo, h, side):
            recs = [w for w in wrows if w['combo'] == combo and w['horizon_y'] == h and w['side'] == side]
            if not recs:
                return '—'
            parts = []
            for w in sorted(recs, key=lambda x: int(x['rank'])):
                def rv(k):
                    v = w.get(k, '')
                    if v is None or v == '':
                        return '未到期'
                    x = float(v)
                    return f'{x:+.2f}%'
                parts.append(f"{w['date']} {float(w['ret_h_pct']):+.2f}%（1y {rv('ret_1y_pct')} / 3y {rv('ret_3y_pct')} / 5y {rv('ret_5y_pct')}）")
            return '；'.join(parts)
        for combo, h in keys:
            lines.append(f'| {combo} | {h}年 | {wcell(combo,h,"cheap")} | {wcell(combo,h,"exp")} |')
        lines.append('')
    return '\n'.join(lines)

def gaps_section():
    lines = ['| 品种/对象 | 字段 | 缺口或问题 | 原因（可复现来源核对） | 影响 |', '|---|---|---|---|---|']
    for g in gaps:
        lines.append(f"| {g['asset']} | {g['field']} | {g['missing']} | {g['reason']} | {g['impact']} |")
    return '\n'.join(lines)

def files_section():
    files = [
        ('raw_levels.csv', '价格/净值原始水平：H00300、000300、H00852、000852、H00922、000922、399673、000688、成长组合、000820/000819/000813/930606、周期组合、国债合成净值', '宽表，date + 15 列'),
        ('raw_valuation_pe_ttm.csv', '中证官网 PE_TTM 原始序列：H00300、H00852、H00922、000688、周期 PE 复合', '宽表，date + 5 列'),
        ('raw_valuation_sw.csv', '申万官网日度估值原始序列：801950/801050/801030/801040（pe/pb/dp）', '长表'),
        ('raw_valuation_period_composite_sw.csv', '周期 PB/股息率复合（申万 4 行业等权平均）', '宽表'),
        ('raw_yield_10y.csv', '东财 10 年国债收益率（%）2005-2026', 'date + yield'),
        ('summary.csv', '全部 270 行：品种×信号×指标×阈值×持有期；含独立窗口、全部信号日重叠比例、Wilson 区间、差值、稳健性、样本量标注', '机器可读总表（包含查不到/不适用行）'),
        ('signal_windows.csv', '每个独立窗口的日期与 1/3/5 年收益', '明细'),
        ('worst3.csv', '每个“品种×信号×阈值×持有期×便宜/贵”的最差 3 次（独立窗口）', '明细'),
        ('data_gaps.csv', '数据缺口清单', '机器可读'),
    ]
    lines = ['| 文件（相对 `data/probability_baseline_v1/`） | 内容 | 规模/说明 |', '|---|---|---|']
    for f, desc, sz in files:
        path = os.path.join('/workspace/stockpassion-91o8ukq3/data/probability_baseline_v1', f)
        rows = sum(1 for _ in open(path, encoding='utf-8-sig')) - 1 if os.path.exists(path) else 0
        lines.append(f'| `{f}` | {desc} | {rows:,} 行；{sz} |')
    return '\n'.join(lines)

# ---------- compose report ----------
report = f'''# 概率基线 v1：6 个品种“便宜信号 vs 贵信号”未来 1/3/5 年历史频率

- 日期：2026-12-23
- 数据截至：2026-12-22（各源最新交易日）
- 性质：历史频率基线；**不是规则卡，不冻结参数，不做策略回测，不调参**；只给历史频率和区间，不给“精确概率”。
- 事前声明：`docs/probability_statement_v1.md`（先行写入并单独提交，之后才跑数；口径未因结果改动）。
- 原始数据与明细：`data/probability_baseline_v1/`（按约束 `data/` 不入库）。

## 结论先行（白话）

**一句话回答：这版历史频率不能证明“便宜信号出现后未来 1/3/5 年正收益比例高于贵信号”。** 不是所有格子都看不到正差，而是：**所有可算组合的两侧独立窗口都少于 30 个（最大单侧 N=18），全部只能标“不可用于调参，仅作案例”**；少数正差要么只靠 1–2 次行情，要么“贵”侧只有 1 个窗口，不能当证据。

关键数字（先看这几条）：

1. 共 **90 个“品种×信号×阈值”组合 × 3 个持有期 = 270 行**；其中可算 **48 个组合（144 行）**，另 **42 个组合（126 行）查不到/不适用**。可算的 144 行里，**两侧独立窗口都 ≥30 的组合 = 0 个**；单侧最大 N=18（国债回撤“贵”侧 1 年），股票/成长/周期单侧最大 N=15。
2. **1 年持有期**（48 个可算组合）：**无优势（差≤0）23 个**、**样本不足 12 个**、**正差但只靠 1–2 次 10 个**、**正差且剔除最强 2 次后仍为正仅 3 个**——这 3 个是：沪深300 回撤≥40%（N=6 vs 5，+23.3pp）、红利股债性价比≥80%（N=4 vs 1，+100pp）、红利股债性价比≥90%（N=3 vs 1，+100pp），后两个“贵”侧各只有 1 个窗口。
3. **3 年持有期**：**样本不足 36/48**；正差仅靠 1–2 次 4 个；正差且剔除最强 2 次后仍正 2 个（中证1000 回撤≥30%：N=5 vs 4，+30.0pp；红利回撤≥40%：N=3 vs 4，+25.0pp）；无优势 6 个。
4. **5 年持有期**：**样本不足 43/48**；正差仅靠 1–2 次 2 个；正差且剔除最强 2 次后仍正 1 个（中证1000 回撤≥30%：N=3 vs 3，+33.3pp）；无优势 2 个。**5 年结论基本不能下**（估值信号 2021 年才开始，绝大多数到 2026-12-22 尚未到期）。
5. **分信号直白读法**：
   - **估值 PE_TTM**：沪深300 三档 1 年都是正差（+16.7～+66.7pp），但全部“仅靠 1–2 次”；中证1000 只有 20/80 正差且靠 1–2 次，30/70、40/60 无优势；红利仅 30/70 正差且靠 1–2 次，20/80、40/60 无优势；周期三档 1 年均为 **−33.3pp**（便宜侧低于贵侧），3/5 年各 1 个窗口、样本不足。PB/股息率只有周期有（2024-12 后才出信号，N≤2），其余查不到。
   - **价格回撤（便宜=回撤≥20/30/40%，贵=回撤≤5%）**：1 年三档**大多无优势**（沪深300 −13.3/−6.2pp；中证1000 −13.3/−21.2pp；红利 −9.9/−8.9/−11.4pp；周期 30%/40% −25.0/−4.2pp）；唯一 1 年正差且不靠 1–2 次的是沪深300 回撤≥40%（N=6 vs 5，+23.3pp）。3/5 年绝大多数样本不足或靠 1–2 次。**国债合成总回报最大回撤约 −10.04%，三档均无“便宜”信号（N=0）**。
   - **股债性价比**：沪深300 三档 1 年正差（+50.0～+66.7pp）但全部靠 1–2 次；红利 ≥80/90 正差 +100pp 但“贵”侧仅 1 个窗口；中证1000 70/30 为 −50.0pp，80/90 贵侧 N=0；周期三档 1 年 −33.3～−66.7pp；成长查不到。
6. **这意味着什么**：当前证据**不足以**把“便宜”当作“未来正收益比例更高”的可靠规律；更不能据此改阈值、权重或上线。要回答得更硬，需要更长的指数估值历史（尤其 PB、股息率）或前向跟踪，攒出更多互不重叠的行情段。
7. **要不要使用者做什么**：本版不需要拍板、不涉及生产库/模拟仓/影子仓/人工仓改动；是否补更长估值数据、是否做前向跟踪，由使用者决定。

## 0. 事前《概率声明》要点

完整一页纸见 `docs/probability_statement_v1.md`（先提交，后跑数）。要点：

- 三套信号分别算、不合并；样本 N 以**互不重叠持有期的独立窗口数**为主，另报信号日与连续段；N<30 一律“不可用于调参，仅作案例”。
- 估值分位：过去 5 年（最少 3 年且 ≥500 个有效日观测）；PE/PB 低分位便宜、高分位贵；**股息率方向相反**（高分位便宜、低分位贵）。
- 价格回撤：任务只给“便宜”阈值，事前补充“贵 = 距 3 年高点回撤 ≤5%”；股债性价比任务只给“便宜”阈值，事前补充对称“贵 = ≤30%/≤20%/≤10%”。
- 统计只报历史频率 + Wilson 95% 区间 + 正收益均值/中位数 + 最差 3 次 + 便宜−贵差值 + 剔除最强 1/2 次后的差值；不做显著性检验，不称“精确概率”。
- 查不到就写查不到；不估算、不回填；不碰生产库。

## 1. 结果总览

### 1.1 样本量与判定计数

{overall_counts()}

> 可算组合行数 = 有数据且两侧至少一侧能算的行；判定规则见概率声明：任一侧 N<3 为“样本不足”；差≤0 为“无优势”；差>0 且剔除便宜侧最强 2 个独立窗口后仍 >0 为“正差且剔除最强2次仍正”；否则“正差但仅靠1–2次”。**所有可算行 N<30，均不可用于调参。**

### 1.2 方向速查

{quick_tables()}

## 2. 分品种明细

{chr(10).join(asset_section(a) for a in ASSETS)}

## 3. 数据缺口清单

{gaps_section()}

补充说明：

- **2016–2017 估值**：按任务固定窗口 2018–2026，未回填；中证 PE_TTM 原始接口虽能取到更早年份，本报告按声明的窗口从 2018-01-01 起算，避免中途改口径。
- **现有库**：本工作区没有生产库；Release 中的 `value_market`/`pilot300` 库是**个股级**（`valuation_daily` 按股票代码、`pe_ttm/pb_mrq`），没有指数级估值历史表，因此指数估值全部走中证/申万/东财/新浪免费接口；全程未连接、未写入生产库，未用 Tushare。
- **中证 1000 全收益 H00852、红利全收益 H00922** 为官网官方序列（H00852 含官网回补历史）；**沪深300 H00300** 为官方全收益。成长/周期使用价格指数，不含分红，已在缺口清单标注。

## 4. 复核与口径校验

- 抽样复核（与原始 JSON 独立重算）：H00300 在 2022-03-15 的 PE=12.18，trailing 5 年窗口 2018-03-15～2022-03-15 共 1,027 个观测，分位=15.29%（≤20% → 便宜）；H00300 2022-03-15 收盘 5,283.06 → 2023-03-15 收盘 5,409.97，1 年收益 +2.40%，与 `worst3.csv` / `signal_windows.csv` 一致。
- 序列核对：2005-01-01 为官网重复基准行，已剔除；中证交易日期与 10 年国债收益率仅 2018-06-18 一日缺失（股债性价比该日跳过）；估值与价格均无 2018–2026 非正常缺失。
- 国债合成公式按声明固定（10 年平价券修正久期、年 252 日）；2005-2026 合成年化约 4.79%、最大回撤约 −10.04%，与 10 年国债收益率从 5.22%（2005-01-04）降至 1.52%（2026-12-22）的方向一致；它是近似，不是中债官方总回报指数。
- 变异/稳健性：`summary.csv` 同时保留 `diff_excl1_pp` / `diff_excl2_pp` 与全部信号日重叠正收益比例；例如沪深300 回撤≥20% 1 年，独立窗口 N=15、正收益 46.7%，而把 3,143 个重叠信号日全算会得到 55.0%，说明重叠窗口会夸大样本并改变比例，故主表只用独立窗口。

## 5. 原始 CSV 与文件

{files_section()}

- 计算脚本（临时/工作文件，不入库）：`data/probability_baseline_v1/scripts/fetch_data.py`、`analyze.py`；缓存原始 JSON 在 `/tmp/prob/cache`（临时目录，不交付）。
- 复现顺序：先 `fetch_data.py` 抓取免费源缓存，再 `analyze.py` 生成 `summary.csv` / `worst3.csv` / `signal_windows.csv` / `data_gaps.csv` 与原始数据 CSV。
- 独立窗口重叠说明：主表 N 已按持有期做非重叠去重；同一长期便宜区间内的多个独立窗口仍可能来自同一轮行情（例如 2022–2024 年低估值段），因此“独立窗口”只表示时间不重叠，不等于统计独立；这是本报告只作案例、不可调参的原因之一。
'''

with open(DOC, 'w', encoding='utf-8') as f:
    f.write(report)
print('written', DOC, len(report), 'chars')
