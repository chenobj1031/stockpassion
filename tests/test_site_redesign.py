# -*- coding: utf-8 -*-
"""四条意见改版的展示层测试。

覆盖：
1. 标题统一为「模拟盘交易台」，研究页仍叫「模拟盘研究依据」且保留返回链接；
2. 过去 20 个交易日表格行数恒为 20，日期/温度/量能位置/方向与源数据一致；
3. 下一交易日推演三分支：event（有规则事件）/ watch（需要留意）/ nothing（没有要做的事）；
4. 图表 data-* 数值与源数据逐项一致（体温四项、量能柱+均值线、A 腿进度条、v2 堆叠条）。

判定层（选股/评分/阈值/权重/仓位/出场）不在本文件改动范围内；这里只验证呈现。
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from paper_trading import site_generator as SG  # noqa: E402


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _twenty_rows() -> list[dict]:
    """手工构造 20 个连续自然日的体温行（不依赖生产库快照）。"""
    start = dt.date(2026, 11, 25)
    rows = []
    for i in range(20):
        d = (start + dt.timedelta(days=i)).isoformat()
        rows.append({
            "date": d,
            "temperature": round(20.0 + i * 2.5, 2),
            "bucket": "cold" if i < 6 else ("mid" if i < 14 else "hot"),
            "direction": ("up" if i % 3 == 0 else ("down" if i % 3 == 1 else "flat")),
            "direction_ret20_pct": round((i - 10) * 0.31, 4),
            "volume_ytd_percentile": round(5.0 + i * 4.2, 4),
            "turnover_yuan": 1.0e12 + i * 1.0e10,
            "volume_ma20_yuan": 1.1e12,
        })
    return rows


def _brief_ctx(**overrides) -> dict:
    ctx = {
        "as_of": "2026-12-24",
        "tomorrow": "2026-12-25",
        "tomorrow_weekday": "五",
        "t_is_td": True,
        "tomorrow_v2_event": False,
        "tomorrow_a_event": False,
        "market_temperature": None,
        "cal": None,
    }
    ctx.update(overrides)
    return ctx


def _stale_doc() -> dict:
    return {
        "date": "2026-12-24",
        "latest": {
            "date": "2026-12-22",
            "volume_date": "2026-12-22",
            "temperature": {"value": 38.56},
        },
        "history20": {
            "rows": [
                {"date": "2026-12-21", "temperature": 73.24},
                {"date": "2026-12-22", "temperature": 38.56},
            ],
            "volume_bars": {
                "dates": ["2026-12-22"],
                "turnover_yuan": [1_420_494_752_330.5],
                "mean20_yuan": 1_600_331_203_920.97,
            },
        },
    }


def _fresh_doc() -> dict:
    doc = _stale_doc()
    doc["date"] = "2026-12-22"
    doc["latest"]["date"] = "2026-12-22"
    return doc


def _render_tomorrow_ctx(**overrides) -> dict:
    """render_tomorrow 需要的最小完整 ctx（日历/定时器用桩，不读外部资源）。"""
    ctx = {
        "trial": {},
        "as_of": "2026-12-24",
        "tomorrow": "2026-12-25",
        "tomorrow_weekday": "五",
        "t_is_td": True,
        "tomorrow_v2_event": False,
        "tomorrow_a_event": False,
        "next_v2_event": "2026-12-31",
        "next_a_event": "2027-01-04",
        "v2_signal": "2026-12-30",
        "a_signal": "2026-12-31",
        "timer": {"note": "测试桩"},
        "cal": SimpleNamespace(source_files=["trading_calendar_2026.json"],
                              is_trading_day=lambda day: True),
        "market_temperature": None,
    }
    ctx.update(overrides)
    return ctx


# ---------------------------------------------------------------------------
# 1. 标题
# ---------------------------------------------------------------------------

def test_page_shell_title_and_h1_unified():
    ctx = {"generated_at": "2026-12-24 23:30:00", "weekday": "四", "as_of": "2026-12-24",
           "state": {"fixture": False}, "report": None,
           "cal": SimpleNamespace(is_trading_day=lambda day: True),
           "paths": {"repo": "/repo", "data_dir": "/data", "state": "/state.json"}}
    html = SG.page_shell("模拟盘交易台", "index", "<p>正文</p>", ctx)
    assert "<title>模拟盘交易台</title>" in html
    assert "<h1>模拟盘交易台</h1>" in html


def _ledger_state():
    """最小有仓账本：v2 有 1 只持仓、A 档位 0 但带 top4 观察名单。"""
    return {
        "snapshot_type": "start", "snapshot_date": "2026-12-24",
        "disclaimer": SG.C.DISCLAIMER, "total_capital": 100_000_000.0,
        "v2_leg": {"initial_cash": 50_000_000.0, "cash": 50_000_000.0, "positions": {}},
        "a_leg": {"a_budget": 50_000_000.0, "a_budget_cash": 50_000_000.0,
                  "a_leg_value": 0.0, "tier": 0, "positions": []},
        "daily": [{
            "date": "2026-12-24", "data_as_of": "2026-12-24",
            "v2": {
                "cash": 1742.5, "positions_value": 49_935_230.0,
                "total_nav": 49_936_972.5, "cumulative_return_pct": -0.126055,
                "positions": [{"code": "000404.SZ", "name": "长虹华意", "weight": 0.0333,
                               "market_value": 1_664_700.0, "shares": 256900, "price": 6.48}],
                "benchmarks": {"H00300": {"value": 5928.32, "return_pct": 0.0}},
            },
            "a": {
                "tier": 0, "avg_cheapness": 47.880168, "a_budget": 50_000_000.0,
                "a_budget_cash": 50_000_000.0, "a_leg_value": 0.0, "positions": [],
                "top4": [{"asset": "growth", "name": "成长", "cheapness": 20.98,
                          "basis": "替代:3年回撤5年分位", "substitute": True},
                         {"asset": "zz1000", "name": "中证1000", "cheapness": 50.91,
                          "basis": "PE_TTM 5年分位", "substitute": False}],
                "next_eval_date": "2027-01-04",
                "benchmarks": {"H00300": {"value": 5928.32, "return_pct": 0.0}},
            },
            "combined": {"total_capital": 100_000_000.0, "total_positions_value": 49_935_230.0,
                         "total_cash": 50_001_742.5, "total_nav": 99_936_972.5,
                         "cumulative_return_pct": -0.0630275},
        }],
        "combined": {
            "total_capital": 100_000_000.0, "total_positions_value": 49_935_230.0,
            "total_cash": 50_001_742.5, "total_nav": 99_936_972.5,
            "cumulative_return_pct": -0.0630275,
            "legs": [
                {"leg": "v2 进攻腿", "capital": 50_000_000.0, "status": "已初始化建仓",
                 "positions_value": 49_935_230.0, "cash": 1742.5, "trades": 1, "real_orders": 0},
                {"leg": "A 50% 防守腿", "capital": 50_000_000.0, "status": "档位0，未建仓",
                 "positions_value": 0.0, "cash": 50_000_000.0, "trades": 0, "real_orders": 0},
            ],
        },
        "disclosures": [{"item": "v2 佣金口径差异", "detail": "冻结规则卡 R2-49 为万 2.5。"}],
    }


def test_normalize_state_reads_daily_positions_a_top4_and_combo_legs(tmp_path):
    path = tmp_path / "state.json"
    path.write_text(json.dumps(_ledger_state(), ensure_ascii=False), encoding="utf-8")
    view = SG.normalize_state(_ledger_state(), path, None)
    assert view["exists"] is True
    assert view["v2"]["positions"][0]["code"] == "000404.SZ"
    assert view["v2"]["cash"] == pytest.approx(1742.5)
    assert view["a"]["positions"] == []
    assert [x["asset"] for x in view["a"]["top4"]] == ["growth", "zz1000"]
    assert view["combined"]["legs"][0]["leg"] == "v2 进攻腿"
    # 有账本时观察席位用账本 top4（20.98%），不再回落到 12-22 试算值（23.49%）
    cards = SG._a_seat_cards({"state": view, "trial": {"a_trial": {"top4": [
        {"asset": "growth", "name": "成长", "cheapness": 23.49, "substitute": True}]}}})
    assert "20.98%" in cards and "23.49%" not in cards
    assert "50.91%" in cards


def test_render_gaps_and_combo_switch_to_ledger_when_state_exists(tmp_path):
    path = tmp_path / "state.json"
    path.write_text(json.dumps(_ledger_state(), ensure_ascii=False), encoding="utf-8")
    view = SG.normalize_state(_ledger_state(), path, None)
    ctx = {
        "state": view, "trial": {}, "report": {}, "timer": {"note": "测试桩"},
        "next_v2_event": "2026-12-31", "v2_signal": "2026-12-30",
        "next_a_event": "2027-01-04", "a_signal": "2026-12-31",
        "paths": {"state": "/state.json"},
    }
    gaps = SG.render_gaps(ctx)
    assert "state.json 不存在" not in gaps
    assert "账本披露：v2 佣金口径差异" in gaps
    combo = SG.render_combo(ctx)
    assert "已初始化建仓" in combo and "档位0，未建仓" in combo
    assert "以上数字来自正式账本" in combo


def test_render_gaps_keeps_not_opened_notice_without_state(tmp_path):
    view = SG.normalize_state(None, tmp_path / "state.json", None)
    ctx = {
        "state": view, "trial": {}, "report": {}, "timer": {"note": "测试桩"},
        "next_v2_event": "2026-12-31", "v2_signal": "2026-12-30",
        "next_a_event": "2027-01-04", "a_signal": "2026-12-31",
        "paths": {"state": "/state.json"},
    }
    gaps = SG.render_gaps(ctx)
    assert "模拟盘账本 state.json 不存在（未开账）" in gaps
    assert "正式模拟账本还没有建立" in gaps


def test_a_cannot_judge_state_renders_missing_indicator_and_exit(tmp_path):
    state = _ledger_state()
    state["daily"][-1]["a"].update({
        "can_judge": False, "judgment": "数据不全、不能判",
        "avg_cheapness": None, "top4": [],
        "missing_primary": [{
            "asset": "hs300", "name": "沪深300", "status": "数据不全、不能判",
            "missing_indicator": "PE_TTM 5年分位", "missing_date": "2026-12-23",
            "exit_ranking": True, "note": "未批准替代不做静默降级",
        }],
        "exited_ranking": ["hs300"],
    })
    path = tmp_path / "state.json"
    path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    view = SG.normalize_state(state, path, None)
    assert view["a"]["judgment"] == "数据不全、不能判"
    assert view["a"]["exited_ranking"] == ["hs300"]
    ctx = {
        "state": view, "trial": {}, "trial_err": None, "abt": {},
        "as_of": "2026-12-25", "next_a_event": "2027-01-04", "a_signal": "2026-12-31",
        "next_v2_event": "2026-12-31", "v2_signal": "2026-12-30",
    }
    plain = SG._plain_a(ctx)
    assert "数据不全、不能判" in plain and "沪深300" in plain
    assert "分位" not in SG.visible_plain_text(plain)
    full = SG.render_a(ctx)
    assert "缺失指标" in full and "PE_TTM 5年分位" in full
    assert "2026-12-23" in full and "退出排名" in full


def test_generated_pages_titles_and_research_back_link(tmp_path):
    """端到端：main 生成两页并自检通过；标题与研究页返回链接正确。"""
    db_path = Path(SG.C.VALUE_MARKET_DB_PATH)
    if not db_path.exists():
        pytest.skip("端到端生成需要只读行情库；本环境无该库，标题等由单元用例覆盖")
    out = tmp_path / "site"
    rc = SG.main(["--as-of", "2026-12-24", "--out", str(out), "--no-workspace-copy"])
    assert rc == 0
    index = (out / "index.html").read_text(encoding="utf-8")
    research = (out / "research.html").read_text(encoding="utf-8")

    assert "<title>模拟盘交易台</title>" in index
    assert "<h1>模拟盘交易台</h1>" in index
    assert "<title>模拟盘研究依据</title>" in research
    assert "返回模拟盘交易台" in research
    # 旧大标题不得残留
    assert "家庭模拟盘看板" not in index and "家庭模拟盘看板" not in research

    # 用户点名的五个自检违禁词在整页可见正文里必须为 0（N 按大写拉丁字母严格匹配）
    visible = SG.visible_plain_text(index)
    for term in ("分位", "等权", "N", "阈值", "JSON"):
        assert term not in visible, f"可见正文出现违禁词 {term!r}"
    # 免责声明原文保留
    assert SG.DECLARATION in index


# ---------------------------------------------------------------------------
# 2. 过去 20 个交易日表格
# ---------------------------------------------------------------------------

def test_history_table_renders_exactly_20_rows_with_source_values():
    rows = _twenty_rows()
    html = SG._mt_history_table({"rows": rows})
    trs = re.findall(r"<tr data-temp-row\b[^>]*>", html)
    assert len(trs) == 20
    for r in rows:
        assert f'data-date="{r["date"]}"' in html
        assert f'<td class="num" data-label="温度">{r["temperature"]:.1f}</td>' in html
        assert f'<td class="num" data-label="量能今年位置">{r["volume_ytd_percentile"]:.1f}%</td>' in html
    # 方向文案映射
    assert '<span class="dir-up">涨</span>' in html
    assert '<span class="dir-down">跌</span>' in html
    assert '<span class="dir-flat">平</span>' in html


def test_history_table_empty_is_safe():
    html = SG._mt_history_table({"rows": []})
    assert html.count("data-temp-row") == 0
    assert "<tbody></tbody>" in html


# ---------------------------------------------------------------------------
# 3. 图表数值与源数据一致
# ---------------------------------------------------------------------------

def test_component_bars_data_values_match_source():
    comps = {
        "turnover": {"percentile": 11.11},
        "limit_structure": {"percentile": 22.22},
        "limit_premium": {"percentile": 33.33},
        "breadth": {"percentile": 44.44},
    }
    html = SG._mt_component_chart({"components": comps})
    for key, value in comps.items():
        m = re.search(rf'data-component="{key}" data-value="([^"]+)"', html)
        assert m, f"缺少 {key} 条形锚点"
        assert float(m.group(1)) == pytest.approx(value["percentile"], abs=1e-9)
        assert f">{value['percentile']:.1f}</text>" in html


def test_volume_bars_rects_and_mean_line_match_source():
    dates = ["2026-12-18", "2026-12-21", "2026-12-22"]
    values = [1.50e12, 1.70e12, 1.42e12]
    mean = 1.54e12
    html = SG.svg_volume_bars(dates, values, mean)
    assert f'data-mean="{mean:.2f}"' in html
    rects = re.findall(r'<rect class="vbar"[^>]*data-date="([^"]+)" data-value="([^"]+)"', html)
    assert len(rects) == 3
    for (d, v), (ed, ev) in zip(rects, zip(dates, values)):
        assert d == ed
        assert float(v) == pytest.approx(ev, abs=0.01)


def test_temp_gauge_data_value_matches_source():
    html = SG.svg_temp_gauge(38.56, cold_max=SG.MT.BUCKET_COLD_MAX, hot_min=SG.MT.BUCKET_HOT_MIN)
    assert 'data-chart="temp-gauge"' in html
    assert 'data-value="38.5600"' in html
    # 分界标注仍在
    assert "偏冷" in html and "中性" in html and "偏热" in html
    missing = SG.svg_temp_gauge(None, cold_max=33.33, hot_min=66.67)
    assert 'data-value=""' in missing and SG.UNKNOWN in missing


def test_progress_marker_attrs_and_gap():
    avg = 45.96604727296561
    html = SG.svg_progress_marker(avg, 40.0)
    assert 'data-chart="a-distance"' in html
    assert f'data-value="{avg:.4f}"' in html
    assert 'data-threshold="40.00"' in html
    gap = avg - 40.0
    assert f'data-gap="{gap:.4f}"' in html
    assert "第一次买入线 40%" in html
    missing = SG.svg_progress_marker(None, 40.0)
    assert 'data-value=""' in missing and 'data-gap=""' in missing


def test_stacked_shares_fractions_match_source():
    items = [("公用事业", 0.2), ("基础化工", 0.166667), ("现金", 0.0)]
    html = SG.svg_stacked_shares(items)
    for name, frac in items:
        m = re.search(rf'data-label="{name}" data-fraction="([^"]+)"', html)
        assert m, f"缺少 {name} 分段"
        assert float(m.group(1)) == pytest.approx(frac, abs=1e-6)
    legend = SG.share_legend(items)
    assert "公用事业" in legend and "20.00%" in legend and "现金" in legend and "0.00%" in legend


def test_v2_structure_card_matches_real_trial_snapshot():
    trial = json.loads((ROOT / "docs" / "paper_trading_trial_run_v2.json").read_text(encoding="utf-8"))
    vt = trial["v2_trial"]
    card = SG._v2_structure_card(vt)
    assert 'data-chart-card="v2-structure"' in card
    for name, weight in (vt.get("industry_weights") or {}).items():
        m = re.search(rf'data-label="{re.escape(name)}" data-fraction="([^"]+)"', card)
        assert m, f"行业 {name} 未进入结构图"
        assert float(m.group(1)) == pytest.approx(float(weight), abs=1e-6)
    cash = float(vt.get("cash_ratio"))
    assert f'data-label="现金" data-fraction="{cash:.6f}"' in card
    # 必须明确标注是演练目标、不是持仓
    assert "不是当前真实持仓" in card


def test_a_progress_card_matches_real_trial_avg():
    trial = json.loads((ROOT / "docs" / "paper_trading_trial_run_v2.json").read_text(encoding="utf-8"))
    avg = float(trial["a_trial"]["avg_cheapness"])
    card = SG._a_progress_card(avg)
    assert f'data-value="{avg:.4f}"' in card
    assert f'data-gap="{avg - 40.0:.4f}"' in card
    assert f"{avg - 40.0:.2f} 个百分点" in card
    missing = SG._a_progress_card(None)
    assert "查不到" in missing


# ---------------------------------------------------------------------------
# 4. 下一交易日推演三分支
# ---------------------------------------------------------------------------

def test_health_brief_uses_latest_report_cross_check():
    ctx = {"report": {
        "date": "2026-12-24", "status": "ok", "failure_list": [],
        "cross_check": {"checked_ths_rows": 96, "switched_to_tencent_n": 0, "unresolved_n": 0},
    }}
    answer, meaning = SG._health_brief(ctx)
    assert "已通过" in answer
    assert "核对 96 只" in meaning and "改用备用来源 0 只" in meaning and "仍未对上 0 只" in meaning
    assert "查不到" not in meaning


def test_brief_event_branch():
    ctx = _brief_ctx(tomorrow_v2_event=True)
    brief = SG.derive_next_day_brief(ctx)
    assert brief["branch"] == "event"
    assert brief["tag"] == "有规则事件"
    assert "季末调仓" in brief["headline"]
    # 事件事实卡
    assert any(f["v"] == "有规则事件" and "季末调仓" in f["l"] for f in brief["facts"])


def test_brief_event_branch_a_leg():
    ctx = _brief_ctx(tomorrow_a_event=True)
    brief = SG.derive_next_day_brief(ctx)
    assert brief["branch"] == "event"
    assert "月初评估" in brief["headline"]


def test_brief_watch_branch_calendar_uncovered():
    ctx = _brief_ctx(t_is_td=None, market_temperature=_fresh_doc())
    brief = SG.derive_next_day_brief(ctx)
    assert brief["branch"] == "watch"
    assert brief["tag"] == "需要留意"
    assert "查不到" in brief["headline"]
    # 日历未覆盖的具体原因必须在说明里讲清
    assert any("日历" in note for note in brief["notes"])


def test_brief_watch_branch_stale_temperature():
    ctx = _brief_ctx(t_is_td=True, market_temperature=_stale_doc())
    brief = SG.derive_next_day_brief(ctx)
    assert brief["branch"] == "watch"
    assert "2026-12-22" in " ".join(brief["notes"])
    # 体温/量能事实仍要给出真实方向
    facts_text = json.dumps(brief["facts"], ensure_ascii=False)
    assert "降温 34.68 分" in facts_text
    assert "偏低 11.2%" in facts_text


def test_brief_nothing_branch_open_day_fresh_data():
    ctx = _brief_ctx(t_is_td=True, market_temperature=_fresh_doc())
    brief = SG.derive_next_day_brief(ctx)
    assert brief["branch"] == "nothing"
    assert brief["tag"] == "没有要做的事"
    assert "持仓不动" in brief["headline"]


def test_brief_nothing_branch_closed_day():
    ctx = _brief_ctx(t_is_td=False, market_temperature=None)
    brief = SG.derive_next_day_brief(ctx)
    assert brief["branch"] == "nothing"
    assert "休市" in brief["headline"]


@pytest.mark.parametrize("overrides,branch", [
    ({"tomorrow_v2_event": True}, "event"),
    ({"t_is_td": None}, "watch"),
    ({"t_is_td": False}, "nothing"),
])
def test_render_tomorrow_card_branch_and_disclaimer(overrides, branch):
    html = SG.render_tomorrow(_render_tomorrow_ctx(**overrides))
    assert f'data-deduce-branch="{branch}"' in html
    assert "这是按规则推演，不是买卖建议，不预测涨跌" in html
    # 原免责声明原文保留
    assert SG.DECLARATION in html
    # 原有三事实卡与技术细节没有丢
    assert 'id="tomorrow"' in html
    assert "未来两个规则事件与所需数据" in html
    assert "数据依赖：几点能拿到、拿不到会怎样" in html
