"""价投线 50 只数据 PoC 测试。

外部报文全部使用真实抓取样本（tests/fixtures/value_poc 与既有 announcements）；
不 mock 解析层。公式/规则用真实报文派生值或明确标注的合成算例。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date
from pathlib import Path

import pytest

from stockpassion.sources import ths
from stockpassion.value_poc import db, rules, sources

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures" / "value_poc"
ANN = ROOT / "tests" / "fixtures" / "announcements"
CAL = json.loads((ROOT / "tests" / "fixtures" / "calendar_ths_1A0001_2023_2026.json").read_text(encoding="utf-8"))
CAL_DAYS: list[str] = CAL["days"]
LIST_50 = json.loads((ROOT / "pilot" / "value_poc50.json").read_text(encoding="utf-8"))


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


# ---------- 名单 ----------


def test_fixed_list_50_cross_board_unique_and_frozen():
    assert LIST_50["frozen_before_fetch"] is True
    stocks = LIST_50["stocks"]
    assert len(stocks) == 50
    assert len({s["code"] for s in stocks}) == 50
    board_counts = {}
    for s in stocks:
        board_counts[s["board"]] = board_counts.get(s["board"], 0) + 1
    assert board_counts == {"沪主板": 24, "深主板": 9, "创业板": 10, "科创板": 7}
    groups = {}
    for s in stocks:
        groups[s["group"]] = groups.get(s["group"], 0) + 1
    assert groups == {"金融": 8, "ST": 4, "新股": 4, "退市": 4,
                      "沪主板": 10, "深主板": 8, "创业板": 8, "科创板": 4}
    tags = {tag for s in stocks for tag in s.get("tags", [])}
    assert {"银行", "保险", "券商", "ST", "历史ST", "新股", "退市"} <= tags
    # 非退市股应都在已提交的全 A 快照里（证明名单来自事前快照而非事后拼凑）
    snapshot_codes = set()
    for line in (ROOT / "pilot" / "universe_snapshot_20261219.csv").read_text(encoding="utf-8").splitlines()[1:]:
        snapshot_codes.add(line.split(",")[1])
    delisted = {s["code"] for s in stocks if s["group"] == "退市"}
    for s in stocks:
        if s["group"] != "退市":
            assert s["code"].split(".")[0] in snapshot_codes


# ---------- PIT / 公告日 T+1 ----------


def test_pit_t_plus_1_with_real_f10_payloads():
    code = "600519.SH"
    zyzb = sources.parse_zyzb_rows(load_json(FIX / "eastmoney_zyzb_SH600519.json"))
    statements = {
        "income": sources.parse_statement_rows(
            load_json(FIX / "eastmoney_lrb_SH600519_annual.json"), "income"),
        "balance": sources.parse_statement_rows(
            load_json(FIX / "eastmoney_zcfzb_SH600519_annual.json"), "balance"),
        "cashflow": sources.parse_statement_rows(
            load_json(FIX / "eastmoney_xjllb_SH600519_annual.json"), "cashflow"),
    }
    reports = sources.build_financial_reports(
        code, zyzb_rows=zyzb, statements=statements,
        calendar_days=CAL_DAYS, report_dates=("2022-12-31", "2023-12-31", "2024-12-31", "2025-12-31"))
    assert len(reports) == 4
    r2025 = next(r for r in reports if r["report_date"] == "2025-12-31")
    assert r2025["notice_date"] == "2026-04-17"
    # 2026-04-17 是周五，公告日 T+1 取下一个交易日 2026-04-20
    assert r2025["effective_date"] == "2026-04-20"
    assert r2025["notice_consistency"].startswith("consistent(2026-04-17")
    assert r2025["roe_weighted"] == pytest.approx(32.53)
    assert r2025["roic"] == pytest.approx(31.424532666193, abs=1e-9)
    assert r2025["debt_ratio"] == pytest.approx(16.4153621922, abs=1e-9)
    assert r2025["free_cash_flow"] == pytest.approx(61522204989.35 - 3127594916.41, abs=1e-2)

    # 公告日当天不可用（仍取到 2024 年报）；T+1 生效日当天才可用 2025 年报
    on_notice = rules.select_latest_report(reports, "2026-04-17")
    on_effective = rules.select_latest_report(reports, "2026-04-20")
    assert on_notice["report_date"] == "2024-12-31"
    assert on_effective["report_date"] == "2025-12-31"


def test_effective_trading_day_weekend_and_holiday():
    # 2025-03-29 是周六 → 下一交易日 2025-03-31
    assert rules.effective_trading_day("2025-03-29", CAL_DAYS) == "2025-03-31"
    # 2024-04-30 是交易日（劳动节前最后一天）→ 严格 T+1 为节后 2024-05-06
    assert rules.effective_trading_day("2024-04-30", CAL_DAYS) == "2024-05-06"
    # 公告日当天即使是交易日也不能当天生效
    assert rules.effective_trading_day("2026-04-17", CAL_DAYS) != "2026-04-17"


def test_sources_do_not_use_forbidden_rpt_dmsk_notice_date():
    text = (ROOT / "src" / "stockpassion" / "value_poc" / "sources.py").read_text(encoding="utf-8")
    # 仅允许在说明文字里提到禁用源，不允许真正请求它
    assert "reportName=RPT_DMSK" not in text
    assert '"RPT_DMSK_FN' not in text and "'RPT_DMSK_FN" not in text
    assert "RPT_VALUEANALYSIS_DET" in text
    assert "RPT_SHAREBONUS_DET" in text


# ---------- 停牌填充行剔除 ----------


def test_suspension_fill_removed_with_real_valuation_and_ths_payload():
    payload = load_json(FIX / "eastmoney_valuation_SZ600287_202407.json")
    valuation = [sources.parse_valuation_row(row, "600287.SH") for row in payload["result"]["data"]]
    rows = [row for row in valuation if row["trade_date"]]
    assert [r["trade_date"] for r in rows] == [
        "2024-07-04", "2024-07-05", "2024-07-08", "2024-07-09", "2024-07-10", "2024-07-11"]

    ths_text = (FIX / "ths_hs_600287_00_2024.js").read_text(encoding="utf-8")
    bars = ths.parse_payload(
        ths_text, code="600287.SH", adjust="raw",
        date_from=date(2024, 7, 4), date_to=date(2024, 7, 11), include_turnover_rate=False)
    raw_dates = {bar.trade_date.isoformat() for bar in bars}
    assert raw_dates == {"2024-07-04", "2024-07-05", "2024-07-09", "2024-07-10", "2024-07-11"}

    filtered = rules.filter_suspension_fills(rows, raw_dates)
    assert filtered["checked"] is True
    assert [r["trade_date"] for r in filtered["removed"]] == ["2024-07-08"]
    assert filtered["removed"][0]["close_price"] == pytest.approx(3.6)
    assert [r["trade_date"] for r in filtered["kept"]] == [
        "2024-07-04", "2024-07-05", "2024-07-09", "2024-07-10", "2024-07-11"]
    # 保留行与同花顺 raw 收盘逐日一致
    raw_close = {bar.trade_date.isoformat(): bar.close for bar in bars}
    for row in filtered["kept"]:
        assert row["close_price"] == pytest.approx(raw_close[row["trade_date"]])

    # raw 查不到时必须标为未检查，不能声称已剔除
    unknown = rules.filter_suspension_fills(rows, None)
    assert unknown["checked"] is False
    assert unknown["removed"] == []
    assert len(unknown["kept"]) == len(rows)


# ---------- 金融排除 ----------


def test_financial_exclusion_from_real_company_surveys():
    expected = {
        "SH600000": (True, "银行"),
        "SH601318": (True, "保险"),
        "SH600030": (True, "券商"),
        "SH600519": (False, None),
    }
    for prefixed, want in expected.items():
        payload = load_json(FIX / f"eastmoney_survey_{prefixed}.json")
        survey = sources.parse_company_survey(payload, prefixed)
        got = rules.classify_financial(survey["industry"], survey["industry_csrc"])
        assert got == want, (prefixed, survey["industry"], got)


def test_financial_excluded_before_stock_rules():
    results = rules.evaluate_stock_rules(
        code="600000.SH", as_of="2026-12-18",
        valuation_kept=[], financial_reports=[], corporate_actions=[],
        is_financial=True, financial_subtype="银行", actions_available=True)
    assert len(results) == len(rules.RULES)
    assert all(r["status"] == rules.EXCLUDED for r in results)
    assert all(r["status"] != rules.PASS for r in results)
    non_fin = rules.evaluate_stock_rules(
        code="600519.SH", as_of="2026-12-18",
        valuation_kept=[], financial_reports=[], corporate_actions=[],
        is_financial=False, financial_subtype=None, actions_available=True)
    first = non_fin[0]
    assert first["rule_name"] == "financial_exclusion"
    assert first["status"] == rules.PASS


# ---------- ST 生效/撤销日期 ----------


def test_st_effective_and_revocation_from_real_cninfo_texts():
    cases = [
        (ANN / "risk_600287_20240706_1220540316.txt",
         "江苏舜天关于股票被实施其他风险警示暨股票停牌的公告", "2024-07-09", True),
        (ANN / "risk_600287_20250715_1224164831.txt",
         "江苏舜天关于撤销其他风险警示暨停牌的公告", "2025-07-16", False),
        (ANN / "risk_600337_20260430_1225266726.txt",
         "美克国际家居用品股份有限公司关于实施其他风险警示的公告", "2026-05-06", True),
        (ANN / "risk_002198_20260430_1225265919.txt",
         "关于公司股票将被实施其他风险警示暨停复牌的公告", "2026-05-06", True),
        (FIX / "risk_688076_1224216611.txt",
         "诺泰生物：关于实施其他风险警示暨停牌的公告", "2025-07-22", True),
    ]
    entries: dict[str, list[dict]] = {}
    for path, title, want_date, want_st in cases:
        parsed = sources.parse_risk_announcement(title, path.read_text(encoding="utf-8"))
        assert parsed is not None, path
        assert parsed["effective_date"] == want_date
        assert parsed["is_st"] is want_st
        code = path.name.split("_")[1]
        entries.setdefault(code, []).append(parsed)

    # 688076 的“申请撤销”公告不是生效撤销，必须返回 None，as_of 仍为 ST
    apply_title = "ST诺泰：关于申请撤销对公司股票实施其他风险警示的公告"
    assert sources.parse_risk_announcement(
        apply_title, (FIX / "risk_688076_apply_1225732182.txt").read_text(encoding="utf-8")) is None
    assert rules.is_st_on(entries["688076"], "2026-12-18") is True
    assert rules.is_st_on(entries["688076"], "2025-07-21") is False
    assert rules.is_st_on(entries["688076"], "2025-07-22") is True

    # 600287：实施日当天起 ST，撤销日当天起非 ST；不使用当前简称“苏豪时尚”倒推
    assert rules.is_st_on(entries["600287"], "2024-07-08") is False
    assert rules.is_st_on(entries["600287"], "2024-07-09") is True
    assert rules.is_st_on(entries["600287"], "2025-07-15") is True
    assert rules.is_st_on(entries["600287"], "2025-07-16") is False
    assert rules.is_st_on([], "2026-12-18") is False


# ---------- 公司行为 ----------


def test_corporate_actions_parse_real_eastmoney_cash_and_transfer():
    payload = load_json(FIX / "eastmoney_sharebonus_SZ300274.json")
    actions = sources.parse_sharebonus_rows(payload["result"]["data"], "300274.SZ")
    by_key = {(a["ex_date"], a["action_type"]): a for a in actions}
    cash_2024 = by_key[("2024-06-13", "cash_dividend")]
    assert cash_2024["cash_per_share"] == pytest.approx(0.965)
    assert cash_2024["source"] == sources.SOURCE_SHAREBONUS
    transfer_2024 = by_key[("2024-06-13", "transfer_share")]
    assert transfer_2024["share_ratio"] == pytest.approx(0.4)
    assert by_key[("2026-09-21", "cash_dividend")]["cash_per_share"] == pytest.approx(0.64)
    # 预披露/无除权日的行不得入库
    assert all(a["ex_date"] for a in actions)
    assert all(("预披露" not in str(a.get("description") or "")) for a in actions)


def test_rights_issue_parse_real_cninfo_announcement():
    text = (ANN / "601916_rights_2023_1217034932.txt").read_text(encoding="utf-8")
    action = sources.extract_rights_action(text, "601916.SH", {
        "announcement_id": "1217034932", "date": "2023-06-12",
        "title": "浙商银行股份有限公司A股配股发行公告",
        "url": "https://static.cninfo.com.cn/finalpage/2023-06-12/1217034932.PDF",
    })
    assert action is not None
    assert action["action_type"] == "rights_issue"
    assert action["ex_date"] == "2023-06-27"
    assert action["rights_price"] == pytest.approx(2.02)
    assert action["rights_ratio"] == pytest.approx(0.3)
    assert action["record_date"] == "2023-06-14"


def test_dividend_yield_rule_with_real_actions_and_synthetic_prices():
    payload = load_json(FIX / "eastmoney_sharebonus_SZ300274.json")
    actions = [a for a in sources.parse_sharebonus_rows(payload["result"]["data"], "300274.SZ")
               if a["ex_date"] >= "2020-12-01"]
    valuation = [
        {"trade_date": "2023-12-18", "close_price": 50.0},
        {"trade_date": "2024-12-18", "close_price": 60.0},
        {"trade_date": "2026-12-18", "close_price": 100.0},
    ]
    result = rules.compute_dividend_yield_rule(valuation, actions, "2026-12-18")
    assert result["status"] == rules.PASS
    assert result["value"]["n"] == 3
    # 当前近 12 个月：2026-05-12 派 0.69 + 2026-09-21 派 0.64 = 1.33 元；价格 100 → 1.33%
    assert result["value"]["current_yield"] == pytest.approx(1.33 / 100.0)
    assert result["threshold_label"] == "候选，未批准"


# ---------- 规则可计算性与缺失原因 ----------


def test_roe_roic_ocf_debt_fcf_rules_with_real_600519_reports():
    zyzb = sources.parse_zyzb_rows(load_json(FIX / "eastmoney_zyzb_SH600519.json"))
    statements = {
        "income": sources.parse_statement_rows(load_json(FIX / "eastmoney_lrb_SH600519_annual.json"), "income"),
        "balance": sources.parse_statement_rows(load_json(FIX / "eastmoney_zcfzb_SH600519_annual.json"), "balance"),
        "cashflow": sources.parse_statement_rows(load_json(FIX / "eastmoney_xjllb_SH600519_annual.json"), "cashflow"),
    }
    reports = sources.build_financial_reports(
        "600519.SH", zyzb_rows=zyzb, statements=statements,
        calendar_days=CAL_DAYS, report_dates=("2022-12-31", "2023-12-31", "2024-12-31", "2025-12-31"))

    roe = rules.compute_roe_3y(reports, "2026-12-18")
    assert roe["status"] == rules.PASS
    assert [y["report_date"] for y in roe["value"]["years"]] == ["2023-12-31", "2024-12-31", "2025-12-31"]
    assert rules.compute_roic(reports, "2026-12-18")["status"] == rules.PASS
    ocf_rule = rules.compute_ocf_to_netprofit(reports, "2026-12-18")
    # 600519 2025 年：经营现金流 615.22 亿 / 归母净利润 823.20 亿 = 0.747 < 0.8 → 不通过
    assert ocf_rule["status"] == rules.FAIL
    assert ocf_rule["value"]["ratio"] == pytest.approx(61522204989.35 / 82320067101.68, abs=1e-5)
    assert rules.compute_debt_ratio(reports, "2026-12-18")["status"] == rules.PASS

    fcf_row = next(r for r in reports if r["report_date"] == "2025-12-31")
    fcf = fcf_row["free_cash_flow"]
    val_pass = {"trade_date": "2026-12-18", "total_market_cap": fcf / 0.04}
    assert rules.compute_fcf_yield(reports, val_pass, "2026-12-18")["status"] == rules.PASS
    val_fail = {"trade_date": "2026-12-18", "total_market_cap": fcf / 0.02}
    assert rules.compute_fcf_yield(reports, val_fail, "2026-12-18")["status"] == rules.FAIL
    missing = rules.compute_fcf_yield(reports, None, "2026-12-18")
    assert missing["status"] == rules.MISSING
    assert "总市值" in missing["missing_reason"] or "估值" in missing["missing_reason"]


def test_pe_pb_percentile_rule_and_missing_for_new_stock():
    # 合成的 5 年价格/估值序列：当前 PE/PB 都为最低 → 通过
    history = [
        {"trade_date": "2021-12-20", "pe_ttm": 20.0, "pb_mrq": 3.0},
        {"trade_date": "2022-06-01", "pe_ttm": 25.0, "pb_mrq": 4.0},
        {"trade_date": "2023-06-01", "pe_ttm": 18.0, "pb_mrq": 2.5},
        {"trade_date": "2024-01-02", "pe_ttm": 15.0, "pb_mrq": 2.0},
        {"trade_date": "2025-06-01", "pe_ttm": 14.0, "pb_mrq": 1.8},
    ]
    rows = [*history, {"trade_date": "2026-12-18", "pe_ttm": 10.0, "pb_mrq": 1.0}]
    result = rules.compute_pe_pb_percentile(rows, "2026-12-18")
    assert result["status"] == rules.PASS  # 分位 1/6 ≈ 16.7% ≤ 30%
    rows_high = [*history, {"trade_date": "2026-12-18", "pe_ttm": 40.0, "pb_mrq": 5.0}]
    assert rules.compute_pe_pb_percentile(rows_high, "2026-12-18")["status"] == rules.FAIL
    rows_loss = [*history, {"trade_date": "2026-12-18", "pe_ttm": -5.0, "pb_mrq": 1.0}]
    assert rules.compute_pe_pb_percentile(rows_loss, "2026-12-18")["status"] == rules.FAIL

    # 上市不足 5 年 → 缺失并写明原因
    short = [{"trade_date": "2026-09-09", "pe_ttm": 40.0, "pb_mrq": 8.0},
             {"trade_date": "2026-12-18", "pe_ttm": 35.0, "pb_mrq": 7.0}]
    miss = rules.compute_pe_pb_percentile(short, "2026-12-18")
    assert miss["status"] == rules.MISSING
    assert "上市不足5年" in miss["missing_reason"]


def test_debt_ratio_industry_branch_marks_unavailable():
    reports = [{"report_date": "2025-12-31", "report_type": "年报", "effective_date": "2026-04-01",
                "debt_ratio": 75.0}]
    missing = rules.compute_debt_ratio(reports, "2026-12-18", industry_available=False)
    assert missing["status"] == rules.MISSING
    assert "查不到" in missing["missing_reason"]
    failed = rules.compute_debt_ratio(reports, "2026-12-18", industry_available=True)
    assert failed["status"] == rules.FAIL


# ---------- 基准 / 公告日核对 / 退市 ----------


def test_h00985_real_payload_filters_non_trading_day():
    payload = load_json(FIX / "csindex_H00985_202401.json")
    parsed = sources.parse_h00985_payload(payload, CAL_DAYS)
    assert parsed["raw_rows"] == 8
    assert [r["trade_date"] for r in parsed["rows"]] == [
        "2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05",
        "2024-01-08", "2024-01-09", "2024-01-10"]
    assert parsed["rows"][0]["close"] == pytest.approx(5673.86)
    assert parsed["index_name"] == "中证全指全收益指数"


def test_cninfo_annual_date_parser_real_bank_response():
    payload = load_json(FIX / "cninfo_annual_601398_2025.json")
    items = sources.parse_cninfo_announcement_items(payload)
    parsed = sources.parse_cninfo_annual_dates(items, 2025)
    assert parsed == [("2026-03-28", "工商银行2025年度报告")]


def test_delisting_date_parser_real_cninfo_announcement_text():
    text = (FIX / "delist_601059_1225601913.txt").read_text(encoding="utf-8")
    assert sources.parse_delisting_date(text) == "2026-10-19"


# ---------- 临时库 schema 只做加法 ----------


def test_temp_db_schema_additive_and_idempotent(tmp_path):
    db_path = tmp_path / "value_poc.db"
    conn = db.connect(db_path)
    db.init_schema(conn)
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"stocks", "valuation_daily", "valuation_suspension_removed", "raw_bars",
            "financial_reports", "corporate_actions", "risk_status", "benchmark_h00985",
            "rule_results", "validation_log"} <= tables
    # 手工加一列/加表后再 init，不得被删或重建
    conn.execute("ALTER TABLE stocks ADD COLUMN extra_test_col TEXT")
    conn.execute("CREATE TABLE keep_me (x INTEGER)")
    conn.commit()
    db.init_schema(conn)
    cols = [row[1] for row in conn.execute("PRAGMA table_info(stocks)")]
    assert "extra_test_col" in cols
    assert conn.execute("SELECT name FROM sqlite_master WHERE name='keep_me'").fetchone()
    # upsert 幂等
    db.upsert_benchmark(conn, [{"trade_date": "2026-12-18", "close": 6802.89,
                                "change_pct": -0.45, "source": sources.SOURCE_CSINDEX}])
    db.upsert_benchmark(conn, [{"trade_date": "2026-12-18", "close": 6802.89,
                                "change_pct": -0.45, "source": sources.SOURCE_CSINDEX}])
    assert conn.execute("SELECT COUNT(*) FROM benchmark_h00985").fetchone()[0] == 1
    conn.close()
