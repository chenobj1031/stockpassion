#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Fetch free-source raw data for probability baseline v1 (read-only)."""
import json, os, ssl, time, urllib.request, urllib.parse, sys

CACHE = '/tmp/prob/cache'
os.makedirs(CACHE, exist_ok=True)
UA = {'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36'}

def get(url, headers=None, timeout=30, retries=3, verify=True):
    ctx = ssl.create_default_context()
    if not verify:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={**UA, **(headers or {})})
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
                return r.read()
        except Exception as e:
            last = e
            time.sleep(1.5 * (i + 1))
    raise last

def save_json(name, obj):
    path = os.path.join(CACHE, name)
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    return path

def cached(name, fn):
    path = os.path.join(CACHE, name)
    if os.path.exists(path) and os.path.getsize(path) > 50:
        return json.load(open(path, encoding='utf-8'))
    obj = fn()
    save_json(name, obj)
    return obj

def csi_perf(code):
    url = ('https://www.csindex.com.cn/csindex-home/perf/index-perf?indexCode=%s'
           '&startDate=20050101&endDate=20261222' % code)
    d = json.loads(get(url))
    assert d.get('code') == '200', (code, d.get('msg'))
    return d['data']

def csi_pe(code):
    url = ('https://www.csindex.com.cn/csindex-home/perf/indexCsiDsPe?indexCode=%s'
           '&startDate=20050101&endDate=20261222' % code)
    d = json.loads(get(url))
    assert d.get('code') == '200', (code, d.get('msg'))
    return d['data']

def sina_kline(symbol):
    url = ('https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/'
           'CN_MarketData.getKLineData?symbol=%s&scale=240&datalen=10000' % symbol)
    d = json.loads(get(url))
    return d

def sw_trend(code):
    url = 'https://www.swsresearch.com/institute-sw/api/index_publish/trend/?swindexcode=%s&period=DAY' % code
    d = json.loads(get(url, verify=False, timeout=40))
    assert d.get('code') == '200', (code, d.get('message'))
    return d['data']

def sw_val(code, year):
    params = {
        'page': '1', 'page_size': '500', 'index_type': '一级行业',
        'start_date': '%d-01-01' % year, 'end_date': '%d-12-31' % year,
        'type': 'DAY', 'swindexcode': code,
    }
    url = 'https://www.swsresearch.com/institute-sw/api/index_analysis/index_analysis_report/?' + urllib.parse.urlencode(params)
    d = json.loads(get(url, verify=False, timeout=40))
    assert d.get('code') == '200', (code, year, d.get('message'))
    data = d.get('data') or {}
    rows = data.get('results') or []
    count = data.get('count') or 0
    assert len(rows) >= count, (code, year, len(rows), count)
    return rows

def treasury_yield(page):
    url = ('https://datacenter-web.eastmoney.com/api/data/v1/get?reportName=RPTA_WEB_TREASURYYIELD'
           '&columns=ALL&pageNumber=%d&pageSize=500&sortColumns=SOLAR_DATE&sortTypes=1' % page)
    d = json.loads(get(url))
    r = d.get('result') or {}
    return {'pages': r.get('pages'), 'data': r.get('data') or []}

if __name__ == '__main__':
    cs_codes = ['H00300','H00852','H00922','000300','000852','000922','000688',
                '000820','000819','000813','930606']
    for c in cs_codes:
        obj = cached('csi_perf_%s.json' % c, lambda c=c: csi_perf(c))
        print('perf', c, len(obj), obj[0]['tradeDate'], obj[-1]['tradeDate'])
    pe_codes = ['H00300','H00852','H00922','000688','000820','000819','000813','930606']
    for c in pe_codes:
        obj = cached('csi_pe_%s.json' % c, lambda c=c: csi_pe(c))
        print('pe', c, len(obj), obj[0]['tradeDate'], obj[-1]['tradeDate'])
    obj = cached('sina_399673.json', lambda: sina_kline('sz399673'))
    print('sina 399673', len(obj), obj[0]['day'], obj[-1]['day'])
    for c in ['801950','801050','801030','801040']:
        obj = cached('sw_trend_%s.json' % c, lambda c=c: sw_trend(c))
        print('sw trend', c, len(obj), obj[0]['bargaindate'], obj[-1]['bargaindate'])
        for y in range(2021, 2027):
            obj = cached('sw_val_%s_%d.json' % (c, y), lambda c=c, y=y: sw_val(c, y))
            print('  sw val', c, y, len(obj), (obj[0]['bargaindate'][:10], obj[-1]['bargaindate'][:10]) if obj else '')
    pages = []
    for p in range(1, 20):
        obj = cached('yield_%02d.json' % p, lambda p=p: treasury_yield(p))
        pages.append(obj)
        if p >= (obj.get('pages') or 0):
            break
    print('yield pages', len(pages), 'rows', sum(len(x['data']) for x in pages))
    # latest valuation snapshot (only for gap note)
    d = json.loads(get('https://www.csindex.com.cn/csindex-home/data-service/indexValuation'))
    save_json('csi_latest_valuation.json', d)
    print('latest valuation', d.get('data', {}).get('tradeDate'), len(d.get('data', {}).get('indexValuations') or []))
