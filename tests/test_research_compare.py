"""三张对照表回归测试：point-in-time qfq 信号、指数对齐、等权基准、相对指标、可复现。"""

from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from stockpassion.adjust import actions_from_records, compute_qfq
from stockpassion.calendar import TradingCalendar
from stockpassion.models import (
    ACTION_CASH_DIVIDEND,
    ACTION_TRANSFER_SHARE,
    CorporateAction,
    CoverageEntry,
    DailyBar,
)
from stockpassion.research import DEFAULT_CONFIG, MarketData, build_report, run_engine
from stockpassion.research.compare import (
    load_index_fixture,
    metrics_959_from_daily,
    relative_metrics,
    run_comparison,
    run_equal_weight_benchmark,
)
from stockpassion.research.metrics import compute_metrics
from stockpassion.research.portfolio import DailySnapshot
from stockpassion.research.engine import BacktestResult
from stockpassion.research.engine import (
    build_qfq_factors,
    point_in_time_qfq_ratio,
    select_targets,
)
from stockpassion.sources import ths

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"
INDEX_FIXTURE = FIXTURE_DIR / "index_ths_000300_000905_2023_2026.json"
CALENDAR_FIXTURE = FIXTURE_DIR / "calendar_ths_1A0001_2023_2026.json"


def make_bar(code: str, day: date, open_: float, close: float | None = None) -> DailyBar:
    open_val = float(open_)
    close_val = float(close) if close is not None else open_val
    bar = DailyBar(
        code=code, trade_date=day, open=open_val,
        high=max(open_val, close_val), low=min(open_val, close_val),
        close=close_val, volume=100_000, amount=None, turnover_rate=None,
        adjust="raw", source="test",
    )
    bar.validate()
    return bar


def make_market(codes, bars, *, actions=None, days=None, coverage=None, names=None, risk_status=None):
    if days is None:
        days = sorted({b.trade_date for code_bars in bars.values() for b in code_bars})
    calendar = TradingCalendar.from_dates(days, source="test")
    return MarketData(
        codes=tuple(codes),
        coverage=coverage or {c: "no_event" for c in codes},
        names=names or {},
        bars={c: {b.trade_date: b for b in bars.get(c, [])} for c in codes},
        actions={c: tuple(actions.get(c, [])) if actions else () for c in codes},
        calendar=calendar,
        input_digest="test-input-digest",
        risk_status=risk_status or {},
    )


def cash_action(code, day, ex_rights, entitlement=None, action_id="A1"):
    return CorporateAction(
        code=code, ex_date=day, action_type=ACTION_CASH_DIVIDEND,
        cash_dividend_per_share_ex_rights=ex_rights,
        cash_dividend_per_share_entitlement=ex_rights if entitlement is None else entitlement,
        announcement_id=action_id, announcement_source="test",
    )


def transfer_action(code, day, ex_rights, entitlement=None, action_id="T1"):
    return CorporateAction(
        code=code, ex_date=day, action_type=ACTION_TRANSFER_SHARE,
        share_ratio_ex_rights=ex_rights,
        share_ratio_entitlement=ex_rights if entitlement is None else entitlement,
        announcement_id=action_id, announcement_source="test",
    )


# ---------- 003011 point-in-time qfq：2024-01-02 只看 21.50 ----------

def test_003011_qfq_signal_2024_01_02_uses_2150_not_future_dividend():
    code = "003011.SZ"
    texts = {
        year: (FIXTURE_DIR / f"ths_hs_003011_00_{year}.js").read_text(encoding="utf-8")
        for year in (2023, 2024, 2025, 2026)
    }
    raw_bars = []
    for year in sorted(texts):
        raw_bars.extend(ths.parse_payload(texts[year], code=code, adjust="raw"))
    raw_bars.sort(key=lambda b: b.trade_date)
    actions = actions_from_records(
        json.loads((FIXTURE_DIR / "corporate_actions_003011_2023_2026.json").read_text(encoding="utf-8"))["events"])
    calendar = TradingCalendar.from_json(CALENDAR_FIXTURE)
    bars_by_date = {b.trade_date: b for b in raw_bars}
    signal_day = date(2024, 1, 2)
    days = calendar.trading_days(date(2023, 1, 3), signal_day)
    lookback_day = days[len(days) - 1 - 20]

    # 1) 基准日 2024-01-02 的 qfq 收盘 = raw 21.50（不是最新基准 19.67）
    qfq_pit = {b.trade_date: b for b in compute_qfq(
        raw_bars, actions, basis_date=signal_day, calendar=calendar)}
    qfq_latest = {b.trade_date: b for b in compute_qfq(
        raw_bars, actions, basis_date=date(2026, 12, 18), calendar=calendar)}
    assert qfq_pit[signal_day].close == 21.50
    assert qfq_latest[signal_day].close == 19.67
    assert any(a.ex_date == date(2024, 5, 31) for a in actions)

    # 2) 因子口径只含 ex_date <= 2024-01-02 的事件；未来 2024-05-31 分红不改变信号
    full_data = make_market(
        [code], {code: raw_bars}, actions={code: actions},
        days=list(calendar.trading_days(date(2023, 1, 3), date(2026, 12, 18))),
        coverage={code: "covered"})
    factors_full = build_qfq_factors(full_data)[code]
    truncated_actions = [a for a in actions if a.ex_date <= signal_day]
    trunc_data = make_market(
        [code], {code: raw_bars}, actions={code: truncated_actions},
        days=list(calendar.trading_days(date(2023, 1, 3), date(2026, 12, 18))),
        coverage={code: "covered"})
    factors_trunc = build_qfq_factors(trunc_data)[code]
    raw_t = Decimal(str(bars_by_date[signal_day].close))
    raw_l = Decimal(str(bars_by_date[lookback_day].close))
    ratio_full = point_in_time_qfq_ratio(
        factors_full, lookback_day, signal_day, raw_t, raw_l)
    ratio_trunc = point_in_time_qfq_ratio(
        factors_trunc, lookback_day, signal_day, raw_t, raw_l)
    assert ratio_full == ratio_trunc
    # 回看窗口内没有 003011 的除权事件，所以 qfq 20 日收益 == raw 20 日收益
    assert ratio_full == raw_t / raw_l
    assert not any(lookback_day < a.ex_date <= signal_day for a in actions)

    # 3) select_targets qfq_pit 与 raw 在 2024-01-02 的 20 日收益一致（只用 21.50 与过去价格）
    days_tuple = tuple(days)
    idx = len(days_tuple) - 1
    raw_targets, raw_returns = select_targets(
        trunc_data, days_tuple, idx, DEFAULT_CONFIG.__class__(
            start=days_tuple[0], end=days_tuple[-1], lookback_days=20,
            rebalance_every=20, top_n=1),
        signal_mode="raw")
    qfq_targets, qfq_returns = select_targets(
        full_data, days_tuple, idx, DEFAULT_CONFIG.__class__(
            start=days_tuple[0], end=days_tuple[-1], lookback_days=20,
            rebalance_every=20, top_n=1),
        signal_mode="qfq_pit", factors_by_code={code: factors_full})
    assert raw_targets == qfq_targets == (code,)
    assert qfq_returns == raw_returns
    assert raw_returns[0][1] == raw_t / raw_l - 1


# ---------- raw vs qfq 目标名单差异与可复现 ----------

def _two_stock_market_with_dividend(*, extra_future_event=False):
    days = [date(2024, 1, 1) + timedelta(days=i) for i in range(25)]
    a, b = "000001.SZ", "000002.SZ"
    bars_a, bars_b = [], []
    for i, day in enumerate(days):
        if i < 10:
            pa = 10.0
        elif i == 10:
            pa = 9.0  # 除息日：前收 10，现金红利 1
        else:
            pa = 9.5
        bars_a.append(make_bar(a, day, pa))
        bars_b.append(make_bar(b, day, 10.0 + 0.3 * i / 20))
    actions = {a: [cash_action(a, days[10], 1.0)], b: []}
    if extra_future_event:
        actions[a].append(cash_action(a, days[23], 0.5, action_id="A2"))
    data = make_market(
        [a, b], {a: bars_a, b: bars_b}, actions=actions, days=days,
        coverage={a: "covered", b: "no_event"})
    config = DEFAULT_CONFIG.__class__(
        start=days[0], end=days[-1], initial_cash=Decimal("100000"),
        lookback_days=20, rebalance_every=100, top_n=1)
    return data, config, a, b, days


def test_qfq_signal_differs_from_raw_and_is_reproducible():
    data, config, a, b, days = _two_stock_market_with_dividend()
    raw = run_engine(data, config, signal_mode="raw")
    qfq = run_engine(data, config, signal_mode="qfq_pit")
    assert raw.rebalances[0].signal_date == days[20]
    assert raw.rebalances[0].targets == (b,)
    assert qfq.rebalances[0].targets == (a,)
    # raw A 收益 -5%；qfq 用 (10-1)=9 的过去价，收益 +5.56%，高于 B 的 +3%
    raw_a = Decimal("9.5") / Decimal("10") - Decimal("1")
    qfq_a = dict(qfq.rebalances[0].returns)[a]
    assert raw_a == pytest.approx(Decimal("-0.05"))
    assert qfq_a == pytest.approx(Decimal("9.5") / Decimal("9") - Decimal("1"))
    assert raw.rebalances[0].targets != qfq.rebalances[0].targets

    # 同输入两次：目标名单与报告指纹一致
    raw2 = run_engine(data, config, signal_mode="raw")
    qfq2 = run_engine(data, config, signal_mode="qfq_pit")
    assert [r.targets for r in raw.rebalances] == [r.targets for r in raw2.rebalances]
    assert [r.returns for r in qfq.rebalances] == [r.returns for r in qfq2.rebalances]
    assert build_report(raw, config)["result_digest"] == build_report(raw2, config)["result_digest"]
    assert build_report(qfq, config, extra={"signal_mode": "qfq_pit"})["result_digest"] == \
        build_report(qfq2, config, extra={"signal_mode": "qfq_pit"})["result_digest"]

    # 未来除权事件（day23）不改变 signal day20 的 qfq 信号
    data_future, config_f, a2, b2, days2 = _two_stock_market_with_dividend(extra_future_event=True)
    qfq_future = run_engine(data_future, config_f, signal_mode="qfq_pit")
    assert qfq_future.rebalances[0].targets == (a2,)
    assert dict(qfq_future.rebalances[0].returns)[a2] == qfq_a
    factors = build_qfq_factors(data_future)[a2]
    assert point_in_time_qfq_ratio(
        factors, days2[0], days2[20], Decimal("9.5"), Decimal("10")) == \
        Decimal("9.5") / Decimal("9")


# ---------- 指数 fixture 对齐与指标 ----------

def test_index_fixture_alignment_and_metrics():
    calendar = TradingCalendar.from_json(CALENDAR_FIXTURE)
    config = DEFAULT_CONFIG
    closes, digest = load_index_fixture(
        INDEX_FIXTURE, calendar, config.start, config.end)
    assert set(closes) == {"000300.SH", "000905.SH"}
    days = list(calendar.trading_days(config.start, config.end))
    assert len(days) == 960
    for code in closes:
        assert list(closes[code]) == days
        assert all(closes[code][d] > 0 for d in days)
    assert closes["000300.SH"][date(2023, 1, 3)] == Decimal("3887.9")
    assert closes["000300.SH"][date(2026, 12, 18)] == Decimal("3990.7")
    assert closes["000905.SH"][date(2023, 1, 3)] == Decimal("5955.9")
    assert closes["000905.SH"][date(2026, 12, 18)] == Decimal("6477.87")
    assert len(digest) == 64

    # 缺失/多余日期必须报错
    payload = json.loads(INDEX_FIXTURE.read_text(encoding="utf-8"))
    payload["indices"]["000300.SH"] = payload["indices"]["000300.SH"][:-1]
    bad = FIXTURE_DIR.parent / "tmp_bad_index.json"
    bad_path = Path("/tmp") / "tmp_bad_index.json"
    bad_path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="不对齐"):
        load_index_fixture(bad_path, calendar, config.start, config.end)
    bad_path.unlink(missing_ok=True)


# ---------- 等权基准：公司行为入账、晚上市处理、可复现 ----------

def test_equal_weight_benchmark_corporate_actions_and_late_listing():
    days = [date(2024, 1, 1) + timedelta(days=i) for i in range(6)]
    a, b, c = "000001.SZ", "000002.SZ", "000003.SZ"
    bars = {
        a: [make_bar(a, day, 10.0) for day in days],
        b: [make_bar(b, day, 20.0) for day in days],
        c: [make_bar(c, day, 30.0) for day in days[2:]],  # 晚上市
    }
    # ex-rights 与 entitlement 不同，验证等权基准只用 entitlement
    actions = {
        a: [
            cash_action(a, days[1], 0.40, entitlement=0.50),
            transfer_action(a, days[1], 0.20, entitlement=0.30),
        ],
        b: [], c: [],
    }
    data = make_market(
        [a, b, c], bars, actions=actions, days=days,
        coverage={a: "covered", b: "no_event", c: "covered"})
    config = DEFAULT_CONFIG.__class__(
        start=days[0], end=days[-1], initial_cash=Decimal("100000"))
    result, listed, excluded = run_equal_weight_benchmark(
        data, config, initial_cash=Decimal("100000"))
    assert listed == (a, b)
    assert excluded == (c,)
    assert all(f.code in listed for f in result.trades)
    assert len(result.trades) == 2 and all(f.side == "buy" for f in result.trades)
    assert not any(p.code == c for p in result.open_positions)
    # 公司行为按 entitlement 入账：分红 0.50/股、送转 0.30
    entry = result.corporate_actions[0]
    assert entry.code == a
    assert entry.action_types == ("cash_dividend", "transfer_share")
    shares_before = entry.shares_before
    assert entry.shares_after == int(Decimal(shares_before) * Decimal("1.30"))
    assert entry.cash_delta == (Decimal(shares_before) * Decimal("0.50")).quantize(Decimal("0.01"))
    assert not result.rejected
    # 同输入两次同指纹
    result2, _, _ = run_equal_weight_benchmark(
        data, config, initial_cash=Decimal("100000"))
    assert build_report(result, result.config)["result_digest"] == \
        build_report(result2, result2.config)["result_digest"]


# ---------- 相对指标与整张对照表可复现 ----------

def test_relative_metrics_formula():
    days = [date(2024, 1, 1) + timedelta(days=i) for i in range(4)]
    row = [(days[0], Decimal("100")), (days[1], Decimal("110")),
           (days[2], Decimal("99")), (days[3], Decimal("120"))]
    idx = [(days[0], Decimal("100")), (days[1], Decimal("105")),
           (days[2], Decimal("100")), (days[3], Decimal("110"))]
    row_metrics = {"total_return": 0.20, "sharpe": 0.5, "max_drawdown": 0.10}
    idx_metrics = {"total_return": 0.10, "sharpe": 0.2, "max_drawdown": 0.05}
    rel = relative_metrics(row, row_metrics, idx, idx_metrics)
    assert rel["excess_return"] == pytest.approx(0.10)
    assert rel["excess_sharpe"] == pytest.approx(0.30)
    # 相对净值：1, 110/105, 99/100, 120/110；峰值 110/105，谷值 99/100
    peak = Decimal("110") / Decimal("105")
    trough = Decimal("99") / Decimal("100")
    expected_dd = abs(float(trough / peak - 1))
    assert rel["relative_drawdown"] == pytest.approx(expected_dd, abs=1e-6)


def test_comparison_reproducible_and_baseline_digest_unchanged():
    data, config, a, b, days = _two_stock_market_with_dividend()
    idx_closes = {}
    for code, base in (("000300.SH", Decimal("1000")), ("000905.SH", Decimal("2000"))):
        idx_closes[code] = {
            day: base * (Decimal("1") + Decimal("0.001") * i)
            for i, day in enumerate(days)
        }
    out1 = run_comparison(data, config, idx_closes, index_digest="test-index-digest")
    out2 = run_comparison(data, config, idx_closes, index_digest="test-index-digest")
    assert out1["result_digest"] == out2["result_digest"]
    assert out1["input_digest"] == out2["input_digest"]
    assert out1["rows"] == out2["rows"]
    # 表 1 原基线报告指纹保持 46a79ea9 口径（build_report 960 约定）；比较表两套视图另算
    raw_result = run_engine(data, config, signal_mode="raw")
    raw_report = build_report(raw_result, config)
    raw_row = out1["rows"]["raw_momentum"]
    assert raw_row["result_digest"] == raw_report["result_digest"]
    assert raw_row["actual_view"]["metrics"]["total_return"] == raw_report["metrics"]["total_return"]
    assert raw_row["actual_view"]["metrics"]["sharpe"] == raw_report["metrics"]["sharpe"]
    assert raw_row["unified_view"]["metrics"]["total_return"] == raw_report["metrics"]["total_return"]
    assert raw_row["unified_view"]["metrics"]["daily_returns"] == len(days) - 1
    # 诊断：1 次调仓变化，换入 A 有除权事件、换出 B 无事件
    diag = out1["raw_vs_qfq"]
    assert diag["rebalances"] == 1
    assert diag["changed_rebalances"] == 1
    assert diag["total_changed_slots"] == 2
    assert diag["total_changed_with_event"] == 1
    detail = diag["details"][0]
    assert detail["raw_targets"] == [b]
    assert detail["qfq_targets"] == [a]
    by_code = {item["code"]: item for item in detail["changed_detail"]}
    assert by_code[a]["had_ex_rights_in_window"] is True
    assert by_code[b]["had_ex_rights_in_window"] is False
    assert by_code[a]["qfq_return_20d"] > by_code[a]["raw_return_20d"]


# ---------- 起点统一：实际建仓视图 vs 统一比较视图 ----------

def test_two_start_views_return_difference_and_chain():
    days = [date(2024, 1, 1) + timedelta(days=i) for i in range(6)]
    a, b = "000001.SZ", "000002.SZ"
    bars = {
        # 首日开盘 10、收盘 12（首日 +20%），之后横盘 12；等权实际建仓视图含首日涨幅，统一视图不含
        a: [make_bar(a, days[0], 10.0, 12.0)] + [make_bar(a, d, 12.0) for d in days[1:]],
        b: [make_bar(b, days[0], 10.0, 12.0)] + [make_bar(b, d, 12.0) for d in days[1:]],
    }
    data = make_market([a, b], bars, days=days)
    config = DEFAULT_CONFIG.__class__(
        start=days[0], end=days[-1], initial_cash=Decimal("100000"),
        lookback_days=2, rebalance_every=2, top_n=1)
    ew_result, listed, _ = run_equal_weight_benchmark(
        data, config, initial_cash=Decimal("100000"))
    actual_total = float(ew_result.daily[-1].nav / config.initial_cash - 1)
    unified_total = float(ew_result.daily[-1].nav / ew_result.daily[0].nav - 1)
    # 统一视图从首日收盘起算，之后横盘 → 统一收益约 0；实际建仓视图含首日 +20% → 明显更高
    assert unified_total == pytest.approx(0.0, abs=1e-9)
    assert actual_total > 0.18
    assert actual_total - unified_total > 0.18
    # 同输入两次一致
    ew2, _, _ = run_equal_weight_benchmark(data, config, initial_cash=Decimal("100000"))
    assert ew_result.daily[-1].nav == ew2.daily[-1].nav

    # 策略 raw/qfq 首日空仓（nav=初始资金），两套视图总收益相同
    out = run_comparison(
        data, config,
        {code: {d: Decimal("1000") + i for i, d in enumerate(days)}
         for code in ("000300.SH", "000905.SH")},
        index_digest="test-index-digest", equal_weight_initial_cash=Decimal("100000"))
    for key in ("raw_momentum", "qfq_momentum"):
        row = out["rows"][key]
        assert row["actual_view"]["metrics"]["total_return"] == \
            row["unified_view"]["metrics"]["total_return"]
    # 等权：实际视图 != 统一视图；统一视图 36.5503% 类逻辑来自首日收盘基数
    ew_row = out["rows"]["equal_weight_50"]
    assert ew_row["actual_view"]["metrics"]["total_return"] == pytest.approx(actual_total, abs=1e-6)
    assert ew_row["unified_view"]["metrics"]["total_return"] == pytest.approx(unified_total, abs=1e-6)
    # 统一视图分年收益链式相乘 = 1 + 统一视图总收益（所有行）
    for key in ("raw_momentum", "qfq_momentum", "equal_weight_50", "csi300", "csi500"):
        view = out["rows"][key]["unified_view"]
        product = 1.0
        for item in view["yearly"]:
            product *= 1.0 + item["return"]
        assert product == pytest.approx(1.0 + view["metrics"]["total_return"], abs=1e-6), key


def test_index_959_returns_sharpe_and_960_difference():
    calendar = TradingCalendar.from_json(CALENDAR_FIXTURE)
    config = DEFAULT_CONFIG
    closes, _ = load_index_fixture(INDEX_FIXTURE, calendar, config.start, config.end)
    expected_959 = {"000300.SH": 0.126100, "000905.SH": 0.211544}
    expected_960 = {"000300.SH": 0.126034, "000905.SH": 0.211434}
    days = tuple(calendar.trading_days(config.start, config.end))
    for code in ("000300.SH", "000905.SH"):
        daily = tuple(
            DailySnapshot(d, Decimal("0"), closes[code][d], closes[code][d], 0)
            for d in days
        )
        result = BacktestResult(
            config=config.__class__(
                start=config.start, end=config.end,
                initial_cash=closes[code][days[0]]),
            codes=(code,), coverage={code: "index"}, trading_days=days,
            trades=(), daily=daily, corporate_actions=(), rejected=(),
            rebalances=(), open_positions=(), no_limit_days=(), input_digest="idx",
        )
        m959 = metrics_959_from_daily(daily, result.config)
        m960 = compute_metrics(result, result.config)
        assert m959["daily_returns"] == 959
        assert m959["total_return"] == pytest.approx(m960["total_return"], abs=1e-9)
        assert m959["sharpe"] == pytest.approx(expected_959[code], abs=1e-6)
        assert m960["sharpe"] == pytest.approx(expected_960[code], abs=1e-6)
        assert m959["sharpe"] != m960["sharpe"]
        assert m959["annualized_return"] != m960["annualized_return"]
        assert m959["annualized_return"] == pytest.approx(
            (1 + m959["total_return"]) ** (252 / 959) - 1, abs=1e-6)
    # 四舍五入到 4 位与用户给出的 0.1261 / 0.2115 一致
    assert round(expected_959["000300.SH"], 4) == 0.1261
    assert round(expected_959["000905.SH"], 4) == 0.2115
