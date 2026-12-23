#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""概率基线 v1 计算：只读原始缓存，输出 CSV 与 JSON 结果。"""
import json, os, csv, math, bisect
from datetime import date, datetime

C = '/tmp/prob/cache'
OUT = '/tmp/prob/out'
os.makedirs(OUT, exist_ok=True)

def d(s):
    s = s[:10].replace('-', '')
    return date(int(s[:4]), int(s[4:6]), int(s[6:8]))

def add_years(dt, years):
    try:
        return dt.replace(year=dt.year + years)
    except ValueError:  # Feb 29
        return dt.replace(year=dt.year + years, day=28)

def iso(dt):
    return dt.isoformat()

# ---------- load raw ----------
def load_csi_perf(code):
    rows = json.load(open(f'{C}/csi_perf_{code}.json'))
    out = {}
    for r in rows:
        ds = r['tradeDate']
        if ds == '20050101':
            continue
        v = r.get('close')
        if v is None:
            continue
        out[d(ds)] = float(v)
    if code == '000688':
        out = {k: v for k, v in out.items() if k >= date(2020, 1, 2)}
    return dict(sorted(out.items()))

def load_sina():
    rows = json.load(open(f'{C}/sina_399673.json'))
    out = {}
    for r in rows:
        out[d(r['day'])] = float(r['close'])
    return dict(sorted(out.items()))

def load_csi_pe(code):
    rows = json.load(open(f'{C}/csi_pe_{code}.json'))
    out = {}
    for r in rows:
        if r['tradeDate'] == '20050101':
            continue
        v = r.get('peg')
        if v is None:
            continue
        dt = d(r['tradeDate'])
        if dt >= date(2018, 1, 1):
            out[dt] = float(v)
    return dict(sorted(out.items()))

def load_sw_val(code):
    rows = []
    for y in range(2021, 2027):
        rows += json.load(open(f'{C}/sw_val_{code}_{y}.json'))
    by = {}
    for r in rows:
        dt = d(r['bargaindate'])
        try:
            pe = float(r['pe']); pb = float(r['pb']); dp = float(r['dp'])
        except (TypeError, ValueError, KeyError):
            continue
        by[dt] = {'pe': pe, 'pb': pb, 'dp': dp}
    return dict(sorted(by.items()))

def load_yield():
    rows = []
    for p in range(1, 20):
        f = f'{C}/yield_{p:02d}.json'
        if not os.path.exists(f):
            break
        rows += json.load(open(f))['data']
    by = {}
    for r in rows:
        v = r.get('EMM00166466')
        if v is None:
            continue
        by[d(r['SOLAR_DATE'])] = float(v) / 100.0
    return dict(sorted(by.items()))

# ---------- build series ----------
perf = {c: load_csi_perf(c) for c in ['H00300','H00852','H00922','000300','000852','000922','000688',
                                      '000820','000819','000813','930606']}
sina = load_sina()
pe_raw = {c: load_csi_pe(c) for c in ['H00300','H00852','H00922','000688','000820','000819','000813','930606']}
sw_val = {c: load_sw_val(c) for c in ['801950','801050','801030','801040']}
yld = load_yield()

def common_composite(series_list, base=1000.0):
    """等权日再平衡组合，按共同交易日。series_list: list of dict(date->level)."""
    dates = set(series_list[0])
    for s in series_list[1:]:
        dates &= set(s)
    dates = sorted(dates)
    if not dates:
        return {}
    lv = {dt: [s[dt] for s in series_list] for dt in dates}
    out = {dates[0]: base}
    cur = base
    for i in range(1, len(dates)):
        r = sum(lv[dates[i]][j] / lv[dates[i-1]][j] - 1.0 for j in range(len(series_list))) / len(series_list)
        cur *= (1.0 + r)
        out[dates[i]] = cur
    return out

growth_price = common_composite([sina, perf['000688']])
period_price = common_composite([perf['000820'], perf['000819'], perf['000813'], perf['930606']])

# bond total return synthetic
yield_dates = [dt for dt in sorted(yld) if dt >= date(2005, 1, 4)]
bond_tr = {}
if yield_dates:
    cur = 1000.0
    bond_tr[yield_dates[0]] = cur
    for i in range(1, len(yield_dates)):
        y0 = yld[yield_dates[i-1]]; y1 = yld[yield_dates[i]]
        D = (1.0 - (1.0 + y0) ** -10) / y0 if y0 > 1e-9 else 10.0
        r = y0 / 252.0 - D * (y1 - y0)
        cur *= (1.0 + r)
        bond_tr[yield_dates[i]] = cur

# composite PE (period, CSIndex 4 industries) on common dates
pe_com_codes = ['000820','000819','000813','930606']
pe_dates = set(pe_raw[pe_com_codes[0]])
for c in pe_com_codes[1:]:
    pe_dates &= set(pe_raw[c])
pe_period = {}
for dt in sorted(pe_dates):
    vals = [pe_raw[c][dt] for c in pe_com_codes]
    if all(v > 0 for v in vals):
        pe_period[dt] = len(vals) / sum(1.0 / v for v in vals)

# composite SW PB/DP (period, 4 SW industries) on common dates
sw_codes = ['801950','801050','801030','801040']
sw_dates = set(sw_val[sw_codes[0]])
for c in sw_codes[1:]:
    sw_dates &= set(sw_val[c])
pb_period = {}; dp_period = {}
for dt in sorted(sw_dates):
    vals = [sw_val[c][dt] for c in sw_codes]
    pb_period[dt] = sum(v['pb'] for v in vals) / 4.0
    dp_period[dt] = sum(v['dp'] for v in vals) / 4.0

# asset definitions
ASSETS = {
    '沪深300': {
        'ret': perf['H00300'], 'dd': perf['000300'],
        'pe': pe_raw['H00300'], 'pb': None, 'dp': None,
        'note': '收益H00300全收益；回撤000300价格'
    },
    '中证1000': {
        'ret': perf['H00852'], 'dd': perf['000852'],
        'pe': pe_raw['H00852'], 'pb': None, 'dp': None,
        'note': '收益H00852全收益；回撤000852价格'
    },
    '红利': {
        'ret': perf['H00922'], 'dd': perf['000922'],
        'pe': pe_raw['H00922'], 'pb': None, 'dp': None,
        'note': '收益H00922全收益；回撤000922价格'
    },
    '成长': {
        'ret': growth_price, 'dd': growth_price,
        'pe': None, 'pb': None, 'dp': None,
        'note': '创业板50(399673)+科创50(000688)等权价格组合，2020-01-02起'
    },
    '周期': {
        'ret': period_price, 'dd': period_price,
        'pe': pe_period, 'pb': pb_period, 'dp': dp_period,
        'note': '中证4行业价格等权2009-01-05起；PE中证4指数；PB/DP申万4行业2021-12-13起'
    },
    '国债': {
        'ret': bond_tr, 'dd': bond_tr,
        'pe': None, 'pb': None, 'dp': None,
        'note': '10年国债收益率合成总回报，2005起'
    },
}

# ---------- helpers ----------
def percentile_series(dates, vals, window_years=5, min_years=3, min_obs=500):
    """dates sorted list, vals list same length. Returns list of (date, pct) valid."""
    out = []
    n = len(dates)
    first = dates[0]
    for i in range(n):
        t = dates[i]
        if first > add_years(t, -min_years):
            continue
        lo_date = add_years(t, -window_years)
        lo = bisect.bisect_left(dates, lo_date)
        cnt = i - lo + 1
        if cnt < min_obs:
            continue
        cur = vals[i]
        w = vals[lo:i+1]
        pct = sum(1 for v in w if v <= cur) / cnt * 100.0
        out.append((t, pct))
    return out

def forward_return(dates, levels, i, years):
    target = add_years(dates[i], years)
    if target > dates[-1]:
        return None
    j = bisect.bisect_right(dates, target) - 1
    if j <= i:
        return None
    return levels[j] / levels[i] - 1.0

def wilson(k, n, z=1.96):
    if n <= 0:
        return (None, None)
    p = k / n
    den = 1 + z*z/n
    center = (p + z*z/(2*n)) / den
    half = z * math.sqrt(p*(1-p)/n + z*z/(4*n*n)) / den
    return (max(0.0, center - half)*100.0, min(1.0, center + half)*100.0)

def episodes_count(dates_subset, all_dates):
    if not dates_subset:
        return 0, []
    idx = {dt: i for i, dt in enumerate(all_dates)}
    starts = []
    prev = None
    for dt in dates_subset:
        if prev is None or idx[dt] != idx[prev] + 1:
            starts.append(dt)
        prev = dt
    return len(starts), starts

def select_independent(signal_dates, years):
    sel = []
    last_target = None
    for dt in signal_dates:
        if last_target is None or dt >= last_target:
            sel.append(dt)
            last_target = add_years(dt, years)
    return sel

def win_stats(rets):
    n = len(rets)
    if n == 0:
        return {'n': 0}
    pos = [r for r in rets if r > 0]
    k = len(pos)
    lo, hi = wilson(k, n)
    return {
        'n': n, 'pos_n': k, 'pos_ratio': k / n,
        'ci_lo': lo, 'ci_hi': hi,
        'pos_mean': (sum(pos) / len(pos)) if pos else None,
        'pos_median': (sorted(pos)[len(pos)//2] if len(pos) % 2 == 1 else (sorted(pos)[len(pos)//2 - 1] + sorted(pos)[len(pos)//2]) / 2.0) if pos else None,
        'min': min(rets), 'max': max(rets),
    }

def compute_side(asset, side, sig_dates, horizon):
    series = ASSETS[asset]['ret']
    dates = list(series)
    levels = [series[x] for x in dates]
    dmap = {dt: i for i, dt in enumerate(dates)}
    # keep only dates in series and matured for horizon
    valid = []
    for dt in sig_dates:
        if dt not in dmap:
            continue
        r = forward_return(dates, levels, dmap[dt], horizon)
        if r is not None:
            valid.append((dt, r))
    n_days_all = len(sig_dates)
    n_matured = len(valid)
    sel = select_independent([x[0] for x in valid], horizon)
    ret_map = dict(valid)
    sel_rets = [ret_map[x] for x in sel]
    st = win_stats(sel_rets)
    # all-signal overlapping stats
    all_st = win_stats([x[1] for x in valid])
    ep_n, _ = episodes_count([x[0] for x in valid], dates)
    # worst 3 independent windows
    worst = []
    for dt, r in sorted(valid, key=lambda z: (z[1], z[0]))[:3] if len(valid) else []:
        pass
    # worst3 from independent windows, with all horizon returns
    sel_sorted = sorted(zip(sel, sel_rets), key=lambda z: (z[1], z[0]))
    worst = []
    for dt, r in sel_sorted[:3]:
        i = dmap[dt]
        rec = {'date': iso(dt), 'ret': r}
        for h in (1, 3, 5):
            rr = forward_return(dates, levels, i, h)
            rec['ret_%dy' % h] = rr
        worst.append(rec)
    return {
        'n_days_all': n_days_all, 'n_matured_days': n_matured, 'n_episodes': ep_n,
        'n_ind': st['n'],
        'pos_n': st.get('pos_n'), 'pos_ratio': st.get('pos_ratio'),
        'ci_lo': st.get('ci_lo'), 'ci_hi': st.get('ci_hi'),
        'pos_mean': st.get('pos_mean'), 'pos_median': st.get('pos_median'),
        'all_days_n': all_st.get('n'), 'all_days_pos_ratio': all_st.get('pos_ratio'),
        'worst3': worst, 'ind_dates': [iso(x) for x in sel], 'ind_rets': sel_rets,
    }

def diff_robust(cheap_rets, exp_ratio):
    """cheap_rets list; exp_ratio fraction or None. returns diff fields."""
    n = len(cheap_rets)
    if n < 3 or exp_ratio is None:
        return {'diff': None, 'diff_excl1': None, 'diff_excl2': None, 'flag': '样本不足'}
    k = sum(1 for r in cheap_rets if r > 0)
    diff = k / n - exp_ratio
    sr = sorted(cheap_rets, reverse=True)
    def ratio_after(m):
        rem = sr[m:]
        if not rem:
            return 0.0
        return sum(1 for r in rem if r > 0) / len(rem)
    d1 = ratio_after(1) - exp_ratio
    d2 = ratio_after(2) - exp_ratio
    if diff <= 0:
        flag = '无优势'
    elif d2 > 0:
        flag = '否（剔除最强2次后仍为正）'
    else:
        flag = '是（仅靠1–2次）'
    return {'diff': diff, 'diff_excl1': d1, 'diff_excl2': d2, 'flag': flag}

# ---------- build signals ----------
# Precompute percentile series
val_series = {}  # (asset, metric) -> list[(date,pct)] or None
for asset, cfg in ASSETS.items():
    for metric in ('pe', 'pb', 'dp'):
        s = cfg.get(metric)
        if not s:
            val_series[(asset, metric)] = None
        else:
            dates = sorted(s)
            vals = [s[x] for x in dates]
            val_series[(asset, metric)] = percentile_series(dates, vals)
# spread
spread_series = {}
for asset, cfg in ASSETS.items():
    pe = cfg.get('pe')
    if not pe:
        spread_series[asset] = None
        continue
    s = {}
    for dt, pev in sorted(pe.items()):
        if dt in yld and pev > 0:
            s[dt] = 1.0 / pev - yld[dt]
    if len(s) > 500:
        dates = sorted(s); vals = [s[x] for x in dates]
        spread_series[asset] = percentile_series(dates, vals)
    else:
        spread_series[asset] = None
# drawdown series
dd_series = {}
for asset, cfg in ASSETS.items():
    s = cfg['dd']
    dates = sorted(s); vals = [s[x] for x in dates]
    out = []
    first = dates[0]
    for i, t in enumerate(dates):
        if first > add_years(t, -3) or i + 1 < 500:
            continue
        lo = bisect.bisect_left(dates, add_years(t, -3))
        mx = max(vals[lo:i+1])
        ddv = 1.0 - vals[i] / mx
        out.append((t, ddv))
    dd_series[asset] = out

# combos: list of dicts
COMBOS = []
for asset in ASSETS:
    for metric, label in [('pe', 'PE_TTM'), ('pb', 'PB'), ('dp', '股息率')]:
        ser = val_series[(asset, metric)]
        if ser is not None:
            reason = ''
        elif asset == '国债':
            reason = '不适用（国债无PE/PB/股息率）'
        elif asset == '成长':
            reason = '查不到（创业板50估值历史缺失，组合无法构成；不以科创50单独替代）'
        elif metric in ('pb', 'dp'):
            reason = '查不到（中证官网历史接口只有PE_TTM；东财公开指数估值历史取不到）'
        else:
            reason = '查不到（估值历史序列缺失）'
        for thr_c, thr_e in [(20, 80), (30, 70), (40, 60)]:
            name = f"估值-{label}-{thr_c}/{thr_e}"
            COMBOS.append({'asset': asset, 'signal': 'valuation', 'metric': metric, 'label': name,
                           'thr_cheap': thr_c, 'thr_exp': thr_e,
                           'available': ser is not None,
                           'reason': reason})
    # drawdown
    for thr in (20, 30, 40):
        COMBOS.append({'asset': asset, 'signal': 'drawdown', 'metric': 'dd', 'label': f"回撤≥{thr}% vs ≤5%",
                       'thr_cheap': thr, 'thr_exp': 5, 'available': True, 'reason': ''})
    # spread
    for thr_c, thr_e in [(70, 30), (80, 20), (90, 10)]:
        if spread_series.get(asset) is not None:
            sreason = ''
        elif asset == '国债':
            sreason = '不适用（国债无PE）'
        else:
            sreason = '查不到（创业板50估值历史缺失，组合PE无法构成）'
        COMBOS.append({'asset': asset, 'signal': 'spread', 'metric': 'spread',
                       'label': f"股债性价比≥{thr_c}% vs ≤{thr_e}%",
                       'thr_cheap': thr_c, 'thr_exp': thr_e,
                       'available': spread_series.get(asset) is not None,
                       'reason': sreason})

def signal_dates_for(combo, side):
    asset = combo['asset']; sig = combo['signal']; thr = combo['thr_cheap'] if side == 'cheap' else combo['thr_exp']
    if not combo['available']:
        return []
    if sig == 'valuation':
        ser = val_series[(asset, combo['metric'])]
        metric = combo['metric']
        if metric in ('pe', 'pb'):
            return [dt for dt, p in ser if (p <= thr if side == 'cheap' else p >= thr)]
        else:
            return [dt for dt, p in ser if (p >= thr if side == 'cheap' else p <= thr)]
    if sig == 'drawdown':
        ser = dd_series[asset]
        if side == 'cheap':
            return [dt for dt, v in ser if v >= thr / 100.0]
        else:
            return [dt for dt, v in ser if v <= thr / 100.0]
    if sig == 'spread':
        ser = spread_series[asset]
        return [dt for dt, p in ser if (p >= thr if side == 'cheap' else p <= thr)]
    return []

# ---------- run ----------
summary_rows = []
worst_rows = []
detail_rows = []
for combo in COMBOS:
    for h in (1, 3, 5):
        if not combo['available']:
            summary_rows.append({
                'asset': combo['asset'], 'signal': combo['signal'], 'metric': combo['metric'],
                'combo': combo['label'], 'horizon_y': h,
                'cheap_n_days': '', 'cheap_n_matured_days': '', 'cheap_n_episodes': '', 'cheap_n_ind': '',
                'cheap_pos_n': '', 'cheap_all_days_pos_ratio_pct': '',
                'cheap_pos_ratio_pct': '', 'cheap_ci_lo_pct': '', 'cheap_ci_hi_pct': '',
                'cheap_pos_mean_pct': '', 'cheap_pos_median_pct': '',
                'exp_n_days': '', 'exp_n_matured_days': '', 'exp_n_episodes': '', 'exp_n_ind': '',
                'exp_pos_n': '', 'exp_all_days_pos_ratio_pct': '',
                'exp_pos_ratio_pct': '', 'exp_ci_lo_pct': '', 'exp_ci_hi_pct': '',
                'exp_pos_mean_pct': '', 'exp_pos_median_pct': '',
                'diff_pp': '', 'diff_excl1_pp': '', 'diff_excl2_pp': '', 'robust_flag': '',
                'note': combo['reason'],
            })
            continue
        cd = signal_dates_for(combo, 'cheap')
        ed = signal_dates_for(combo, 'exp')
        cs = compute_side(combo['asset'], 'cheap', cd, h)
        es = compute_side(combo['asset'], 'exp', ed, h)
        dr = diff_robust(cs['ind_rets'], es['pos_ratio']) if cs['n_ind'] > 0 else {'diff': None, 'diff_excl1': None, 'diff_excl2': None, 'flag': '样本不足'}
        def pct(v, mult=100.0):
            return None if v is None else round(v * mult, 2)
        row = {
            'asset': combo['asset'], 'signal': combo['signal'], 'metric': combo['metric'],
            'combo': combo['label'], 'horizon_y': h,
            'cheap_n_days': cs['n_days_all'], 'cheap_n_matured_days': cs['n_matured_days'],
            'cheap_n_episodes': cs['n_episodes'], 'cheap_n_ind': cs['n_ind'],
            'cheap_pos_n': cs['pos_n'],
            'cheap_all_days_pos_ratio_pct': round(cs['all_days_pos_ratio']*100, 2) if cs.get('all_days_pos_ratio') is not None else None,
            'cheap_pos_ratio_pct': round(cs['pos_ratio']*100, 2) if cs['pos_ratio'] is not None else None,
            'cheap_ci_lo_pct': round(cs['ci_lo'], 1) if cs['ci_lo'] is not None else None,
            'cheap_ci_hi_pct': round(cs['ci_hi'], 1) if cs['ci_hi'] is not None else None,
            'cheap_pos_mean_pct': round(cs['pos_mean']*100, 2) if cs['pos_mean'] is not None else None,
            'cheap_pos_median_pct': round(cs['pos_median']*100, 2) if cs['pos_median'] is not None else None,
            'exp_n_days': es['n_days_all'], 'exp_n_matured_days': es['n_matured_days'],
            'exp_n_episodes': es['n_episodes'], 'exp_n_ind': es['n_ind'],
            'exp_pos_n': es['pos_n'],
            'exp_all_days_pos_ratio_pct': round(es['all_days_pos_ratio']*100, 2) if es.get('all_days_pos_ratio') is not None else None,
            'exp_pos_ratio_pct': round(es['pos_ratio']*100, 2) if es['pos_ratio'] is not None else None,
            'exp_ci_lo_pct': round(es['ci_lo'], 1) if es['ci_lo'] is not None else None,
            'exp_ci_hi_pct': round(es['ci_hi'], 1) if es['ci_hi'] is not None else None,
            'exp_pos_mean_pct': round(es['pos_mean']*100, 2) if es['pos_mean'] is not None else None,
            'exp_pos_median_pct': round(es['pos_median']*100, 2) if es['pos_median'] is not None else None,
            'diff_pp': round(dr['diff']*100, 1) if dr['diff'] is not None else None,
            'diff_excl1_pp': round(dr['diff_excl1']*100, 1) if dr.get('diff_excl1') is not None else None,
            'diff_excl2_pp': round(dr['diff_excl2']*100, 1) if dr.get('diff_excl2') is not None else None,
            'robust_flag': dr['flag'],
            'note': '',
        }
        summary_rows.append(row)
        # worst 3 for cheap and exp (independent windows)
        for side_name, st in (('cheap', cs), ('exp', es)):
            for rank, w in enumerate(st['worst3'], 1):
                worst_rows.append({
                    'asset': combo['asset'], 'signal': combo['signal'], 'metric': combo['metric'],
                    'combo': combo['label'], 'horizon_y': h, 'side': side_name, 'rank': rank,
                    'date': w['date'],
                    'ret_h_pct': round(w['ret']*100, 2),
                    'ret_1y_pct': '' if w['ret_1y'] is None else round(w['ret_1y']*100, 2),
                    'ret_3y_pct': '' if w['ret_3y'] is None else round(w['ret_3y']*100, 2),
                    'ret_5y_pct': '' if w['ret_5y'] is None else round(w['ret_5y']*100, 2),
                })
        # detail per independent window
        for side_name, st, all_dates in (('cheap', cs, cd), ('exp', es, ed)):
            series = ASSETS[combo['asset']]['ret']
            dates = list(series); levels = [series[x] for x in dates]; dmap = {dt: i for i, dt in enumerate(dates)}
            for dt_s, r in zip(st['ind_dates'], st['ind_rets']):
                dt = d(dt_s)
                i = dmap.get(dt)
                rec = {
                    'asset': combo['asset'], 'signal': combo['signal'], 'metric': combo['metric'],
                    'combo': combo['label'], 'horizon_y': h, 'side': side_name, 'date': dt_s,
                    'ret_h_pct': round(r*100, 2),
                }
                for hh in (1, 3, 5):
                    rr = forward_return(dates, levels, i, hh) if i is not None else None
                    rec['ret_%dy_pct' % hh] = '' if rr is None else round(rr*100, 2)
                detail_rows.append(rec)

# ---------- write CSV ----------
def write_csv(name, rows, fieldnames=None):
    path = os.path.join(OUT, name)
    if fieldnames is None:
        fieldnames = list(rows[0].keys()) if rows else []
    with open(path, 'w', newline='', encoding='utf-8-sig') as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in rows:
            w.writerow(r)
    return path

write_csv('summary.csv', summary_rows)
write_csv('worst3.csv', worst_rows)
write_csv('signal_windows.csv', detail_rows)

# raw CSV copies
def write_wide_series(name, series_map):
    all_dates = sorted(set().union(*[set(s) for s in series_map.values()]))
    with open(os.path.join(OUT, name), 'w', newline='', encoding='utf-8-sig') as f:
        w = csv.writer(f)
        keys = list(series_map)
        w.writerow(['date'] + keys)
        for dt in all_dates:
            w.writerow([iso(dt)] + [series_map[k].get(dt, '') for k in keys])

write_wide_series('raw_levels.csv', {
    'H00300_total_return': perf['H00300'],
    '000300_price': perf['000300'],
    'H00852_total_return': perf['H00852'],
    '000852_price': perf['000852'],
    'H00922_total_return': perf['H00922'],
    '000922_price': perf['000922'],
    '399673_price': sina,
    '000688_price': perf['000688'],
    'growth_composite_price': growth_price,
    '000820_price': perf['000820'],
    '000819_price': perf['000819'],
    '000813_price': perf['000813'],
    '930606_price': perf['930606'],
    'period_composite_price': period_price,
    'bond_synthetic_tr': bond_tr,
})
write_wide_series('raw_valuation_pe_ttm.csv', {
    'H00300_PE_TTM': pe_raw['H00300'], 'H00852_PE_TTM': pe_raw['H00852'],
    'H00922_PE_TTM': pe_raw['H00922'], '000688_PE_TTM': pe_raw['000688'],
    'period_composite_PE_TTM': pe_period,
})
# SW valuation long
with open(os.path.join(OUT, 'raw_valuation_sw.csv'), 'w', newline='', encoding='utf-8-sig') as f:
    w = csv.writer(f); w.writerow(['date','sw_code','pe','pb','dp'])
    for c in sw_codes:
        for dt, v in sw_val[c].items():
            w.writerow([iso(dt), c, v['pe'], v['pb'], v['dp']])
with open(os.path.join(OUT, 'raw_valuation_period_composite_sw.csv'), 'w', newline='', encoding='utf-8-sig') as f:
    w = csv.writer(f); w.writerow(['date','period_composite_PB','period_composite_DP'])
    for dt in sorted(sw_dates):
        w.writerow([iso(dt), pb_period[dt], dp_period[dt]])
with open(os.path.join(OUT, 'raw_yield_10y.csv'), 'w', newline='', encoding='utf-8-sig') as f:
    w = csv.writer(f); w.writerow(['date','china_10y_yield_pct'])
    for dt, y in yld.items():
        if dt >= date(2005, 1, 4):
            w.writerow([iso(dt), round(y*100, 4)])


# data gaps
gap_rows = [
    {'asset':'沪深300','field':'PB历史、股息率历史','missing':'2018-2026 全部历史','reason':'中证官网历史接口 indexCsiDsPe 仅返回 PE_TTM；indexValuation 只有最新一日快照；东财公开报表 RPT_VALUEANALYSIS_DET 仅个股、指数代码返回空','impact':'估值信号只用 PE_TTM；PB/股息率整行标查不到'},
    {'asset':'中证1000','field':'PB历史、股息率历史','missing':'2018-2026 全部历史','reason':'同上','impact':'同上'},
    {'asset':'红利','field':'PB历史、股息率历史','missing':'2018-2026 全部历史','reason':'同上','impact':'同上'},
    {'asset':'成长','field':'创业板50估值（PE/PB/股息率）','missing':'全部历史','reason':'中证官网无 399673；新浪只有价格日K；国证/深证官网未取到历史估值接口','impact':'成长组合估值信号、股债性价比整行查不到；不以科创50单独替代'},
    {'asset':'成长','field':'组合价格/回撤/收益','missing':'2005-01-04 至 2019-12-31（科创50 2020-01-02 起；创业板50 2014-06-18 起）','reason':'科创50 指数 2019-12-31 发布、价格从 2020-01-02 起；新浪 399673 仅返回 2014-06-18 起','impact':'成长价格回撤信号最早 2023-01-03（需3年历史）；5年持有期无到期样本'},
    {'asset':'成长','field':'全收益（分红）','missing':'全部历史','reason':'创业板50/科创50 免费源仅取到价格指数，全收益序列未取到','impact':'成长收益与回撤用价格指数，不含分红，可能低估总回报'},
    {'asset':'周期','field':'组合价格/回撤/收益','missing':'2005-01-04 至 2009-01-02','reason':'中证钢铁 930606 价格数据从 2009-01-05 起（其余三只 2005 起）','impact':'周期价格回撤信号最早 2012-01-05（需3年历史）'},
    {'asset':'周期','field':'组合 PB、股息率历史','missing':'2018-01-01 至 2021-12-10','reason':'申万官网日度估值只从 2021-12-13（煤炭801950）/2021-01-04（其余三只）起；四只齐全从 2021-12-13 起','impact':'PB/股息率 5年分位不足3年，最早信号 2024-12-13；1年独立窗口约1–2个，3/5年无到期样本'},
    {'asset':'周期','field':'PB/股息率与价格/PE 的编制口径','missing':'—（口径差异，非缺失）','reason':'PB/股息率用申万 801950/801050/801030/801040；价格与 PE 用中证 000820/000819/000813/930606','impact':'两者行业定义接近但非同一条指数，已标注；不能把 PB/DP 结果与 PE 结果当同一资产精确可比'},
    {'asset':'科创50','field':'PE_TTM','missing':'2018-01-01 至 2019-12-31','reason':'科创50 指数 2019-12-31 发布，中证官网 PE 从 2020 起','impact':'科创50 单独 PE 最早分位信号 2023-01；成长组合未使用'},
    {'asset':'全部权益','field':'估值 2016-2017','missing':'2016-2017','reason':'按任务固定估值窗口 2018-2026；未回填（中证 PE 原始接口虽有更早年份，本报告不使用）','impact':'按要求标缺口；不估算、不回填'},
    {'asset':'国债','field':'估值、股债性价比','missing':'不适用','reason':'国债为 10 年国债收益率合成总回报，无 PE/PB/股息率','impact':'只参与价格回撤信号；且合成总回报 2005-2026 最大回撤约 10%，未触发 ≥20% 便宜阈值'},
    {'asset':'国债','field':'合成总回报口径','missing':'—（近似口径，非缺失）','reason':'按概率声明公式用 10Y 收益率与平价债券修正久期合成，非中债官方指数；2005-2026 年化约 4.79%、最大回撤约 -10.04%','impact':'仅用于历史频率比较；与真实可投资债券指数会有差异'},
    {'asset':'国债','field':'10年国债收益率','missing':'2005-2026 无缺口（2002-01-04 起）；与中证交易日对比仅 2018-06-18 一日缺失','reason':'东财 RPTA_WEB_TREASURYYIELD 字段 EMM00166466','impact':'股债性价比在 2018-06-18 跳过该日，不影响其他日期'},
]
write_csv('data_gaps.csv', gap_rows)

# meta diagnostics
meta = {
    'n_summary_rows': len(summary_rows),
    'n_worst_rows': len(worst_rows),
    'n_signal_windows': len(detail_rows),
    'series_ranges': {k: [iso(min(v)), iso(max(v)), len(v)] for k, v in {
        'H00300': perf['H00300'], '000300': perf['000300'], 'H00852': perf['H00852'],
        'H00922': perf['H00922'], '000688': perf['000688'], 'sina399673': sina,
        'growth': growth_price, 'period': period_price, 'bond': bond_tr,
        'pe_period': pe_period, 'pb_period': pb_period, 'dp_period': dp_period,
    }.items() if v},
    'yield_range': [iso(min(yld)), iso(max(yld)), len(yld)],
    'yield_missing_in_csi_dates': {},
}
# missing yield dates vs H00300 trading dates 2005+
h_dates = [dt for dt in perf['H00300'] if dt >= date(2005, 1, 4)]
meta['yield_missing_in_csi_dates'] = [iso(dt) for dt in h_dates if dt not in yld][:50]
meta['n_yield_missing_in_csi_dates'] = sum(1 for dt in h_dates if dt not in yld)
json.dump(meta, open(os.path.join(OUT, 'meta.json'), 'w'), ensure_ascii=False, indent=1)
print(json.dumps(meta, ensure_ascii=False, indent=1))
print('done summary rows', len(summary_rows), 'worst', len(worst_rows), 'windows', len(detail_rows))
