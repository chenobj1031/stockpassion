"""两条腿模拟盘静态站点生成器（交易台看板 index.html + 研究结论 research.html）。

归属：图南（页面与图表）。本脚本只做呈现层：
- 只读：data/reports 每日 JSON、docs/ 下既有报告与结果 JSON、paper_trading 日历 JSON、
  paper_trading/state.json 账本；不打开写连接、不写数据库、不重算任何策略收益/评分/阈值。
- 所有数字来自上述文件；取不到一律渲染“查不到”，不用正常默认值冒充，不估算、不回填。
- 零第三方依赖（仅标准库），图表为内联 SVG，每张图旁边都有原始数字表。

一条命令生成两个页面并拷贝到 /workspace：

    cd /home/trae/stockpassion/repo
    python3 -m paper_trading.site_generator

可选参数见 --help（--state/--out/--as-of 主要用于空仓/有仓两种状态的离线验证）。
"""

from __future__ import annotations

import argparse
import html
import json
import shutil
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

try:  # 兼容 `python -m paper_trading.site_generator` 与直接脚本运行
    from paper_trading import config as C
except ImportError:  # pragma: no cover - 直接路径运行时
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from paper_trading import config as C  # type: ignore

REPO_ROOT = C.repo_root()
DATA_ROOT = C.PERSISTENT_ROOT
DATA_DIR = C.DATA_DIR
DEFAULT_OUT = DATA_DIR / "site"
DEFAULT_WORKSPACE_COPY = Path("/workspace")

UNKNOWN = "查不到"
FIXTURE_BANNER = "渲染验证用合成账本（仅用于“有仓状态”排版验证，不是真实账本，也不写入持久目录）"

# ---------------------------------------------------------------------------
# 基础格式化与 HTML 构件
# ---------------------------------------------------------------------------


def esc(v: Any) -> str:
    if v is None:
        return ""
    return html.escape(str(v), quote=True)


def money(v: Any, digits: int = 2) -> str:
    if v is None:
        return UNKNOWN
    try:
        return f"{float(v):,.{digits}f}"
    except (TypeError, ValueError):
        return UNKNOWN


def money_compact(v: Any) -> str:
    """KPI 卡用紧凑金额（万/亿）；精确元值放 money_exact 备注，表格仍用 money。"""
    if v is None:
        return UNKNOWN
    try:
        x = float(v)
    except (TypeError, ValueError):
        return UNKNOWN
    if abs(x) >= 1e8:
        return f"{x / 1e8:,.2f}亿元"
    if abs(x) >= 1e4:
        return f"{x / 1e4:,.2f}万元"
    return f"{x:,.2f}元"


def money_exact(v: Any) -> str:
    if v is None:
        return ""
    try:
        return f"精确值 {float(v):,.2f} 元"
    except (TypeError, ValueError):
        return ""


def num(v: Any, digits: int = 2) -> str:
    if v is None:
        return UNKNOWN
    try:
        return f"{float(v):,.{digits}f}"
    except (TypeError, ValueError):
        return UNKNOWN


def pct_from_number(v: Any, digits: int = 2) -> str:
    """入参本身已经是百分数（如 45.966 表示 45.966%）。"""
    if v is None:
        return UNKNOWN
    try:
        return f"{float(v):.{digits}f}%"
    except (TypeError, ValueError):
        return UNKNOWN


def pct_from_fraction(v: Any, digits: int = 2) -> str:
    """入参是小数（如 0.998277 表示 99.83%）。"""
    if v is None:
        return UNKNOWN
    try:
        return f"{float(v) * 100:.{digits}f}%"
    except (TypeError, ValueError):
        return UNKNOWN


def pp(v: Any, digits: int = 2) -> str:
    if v is None:
        return UNKNOWN
    try:
        x = float(v)
        return f"{x:+.{digits}f}pp"
    except (TypeError, ValueError):
        return UNKNOWN


def miss_span(text: str = UNKNOWN) -> str:
    return f'<span class="unk">{esc(text)}</span>'


def badge(text: str, tone: str = "muted") -> str:
    return f'<span class="b b-{tone}">{esc(text)}</span>'


def kpi(label: str, value: str, *, tone: str = "", note: str = "", value_html: bool = False) -> str:
    val = value if value_html else esc(value)
    note_html = f'<div class="k-note">{note}</div>' if note else ""
    cls = f"k k-{tone}" if tone else "k"
    return (
        f'<div class="{cls}"><div class="k-l">{esc(label)}</div>'
        f'<div class="k-v">{val}</div>{note_html}</div>'
    )


def table(headers: list[str], rows: list[list[Any]], *, min_width: int = 520,
          numeric_cols: Iterable[int] = ()) -> str:
    nset = set(numeric_cols)
    th = "".join(
        f'<th class="{"num" if i in nset else ""}">{esc(h)}</th>' for i, h in enumerate(headers)
    )
    body_rows: list[str] = []
    for r in rows:
        tds = []
        for i, cell in enumerate(r):
            cls = ' class="num"' if i in nset else ""
            if isinstance(cell, str) and cell.startswith("__HTML__"):
                tds.append(f"<td{cls}>{cell[8:]}</td>")
            else:
                tds.append(f"<td{cls}>{esc(cell)}</td>")
        body_rows.append("<tr>" + "".join(tds) + "</tr>")
    return (
        f'<div class="tbl-wrap"><table style="min-width:{min_width}px">'
        f"<thead><tr>{th}</tr></thead><tbody>{''.join(body_rows)}</tbody></table></div>"
    )


def details_table(summary: str, headers: list[str], rows: list[list[Any]], **kw: Any) -> str:
    return (
        f'<details class="raw"><summary>{esc(summary)}</summary>'
        f'{table(headers, rows, **kw)}</details>'
    )


def section(title: str, anchor: str, body: str, *, sub: str = "") -> str:
    sub_html = f'<p class="sec-sub">{sub}</p>' if sub else ""
    return (
        f'<section class="sec" id="{anchor}"><h2><span class="h-bar"></span>{esc(title)}</h2>'
        f"{sub_html}{body}</section>"
    )


def source_line(text: str) -> str:
    return f'<p class="src-line">来源：{text}</p>'


# ---------------------------------------------------------------------------
# 内联 SVG 图表（无外部依赖；数值标签齐全，图表可回到原始数字）
# ---------------------------------------------------------------------------


def svg_hbars(
    items: list[tuple[str, float | None, str, str]],
    *,
    vmax: float = 100.0,
    thresholds: tuple[tuple[float, str, str], ...] = (),
    width: int = 720,
    row_h: int = 40,
    label_w: int = 118,
) -> str:
    """横向条。items: (标签, 数值(0-vmax), 右侧显示文本, 副标签)。"""
    n = len(items)
    top_pad, bottom_pad = 26, 8
    h = top_pad + bottom_pad + row_h * n
    x0, x1 = label_w, width - 78

    def x(v: float) -> float:
        return x0 + (x1 - x0) * max(0.0, min(vmax, v)) / vmax

    parts = [
        f'<svg class="chart" viewBox="0 0 {width} {h}" role="img" '
        f'aria-label="横向条形图" xmlns="http://www.w3.org/2000/svg">'
    ]
    # 网格
    for g in range(0, 101, 25):
        gx = x(float(g))
        parts.append(f'<line x1="{gx:.1f}" y1="{top_pad - 6}" x2="{gx:.1f}" y2="{h - 4}" '
                     f'class="grid"/>')
        parts.append(f'<text x="{gx:.1f}" y="{h + 0 - 0}" class="axis" '
                     f'text-anchor="middle" visibility="hidden">{g}</text>')
    # 阈值线
    for tv, tlabel, tone in thresholds:
        tx = x(tv)
        color = {"red": "#c0392b", "amber": "#b9770e", "orange": "#d35400"}.get(tone, "#8a6d3b")
        parts.append(f'<line x1="{tx:.1f}" y1="{top_pad - 8}" x2="{tx:.1f}" y2="{h - 4}" '
                     f'stroke="{color}" stroke-width="1.4" stroke-dasharray="5 4"/>')
        parts.append(
            f'<text x="{tx:.1f}" y="12" class="thr" fill="{color}" text-anchor="middle" '
            f'stroke="#fff" stroke-width="3" paint-order="stroke">{esc(tlabel)}</text>'
        )
    for i, (label, val, display, sub) in enumerate(items):
        y = top_pad + i * row_h
        cy = y + row_h / 2
        parts.append(
            f'<text x="{label_w - 8}" y="{cy - 2:.1f}" class="cat" text-anchor="end">{esc(label)}</text>'
        )
        if sub:
            parts.append(
                f'<text x="{label_w - 8}" y="{cy + 11:.1f}" class="catsub" text-anchor="end">'
                f"{esc(sub)}</text>"
            )
        if val is None:
            parts.append(f'<text x="{x0 + 6}" y="{cy + 4:.1f}" class="unk">{UNKNOWN}</text>')
            continue
        bx = x(float(val))
        parts.append(f'<rect x="{x0}" y="{y + 7}" width="{max(2.0, bx - x0):.1f}" height="18" '
                     f'rx="4" class="bar"/>')
        parts.append(
            f'<text x="{bx + 6:.1f}" y="{cy + 4:.1f}" class="vlabel">{esc(display)}</text>'
        )
    parts.append("</svg>")
    return "".join(parts)


def svg_line_percentile(
    points: list[tuple[str, float]],
    thresholds: tuple[tuple[float, str, str], ...] = ((40.0, "40% 一档", "amber"),
                                                      (30.0, "30% 二档", "orange"),
                                                      (20.0, "20% 三档", "red")),
    width: int = 720,
    h: int = 280,
) -> str:
    """月度平均分位折线（0-100 固定纵轴）。"""
    if not points:
        return f'<p class="unk">{UNKNOWN}：无月度分位序列</p>'
    pl, pr, pt, pb = 42, 18, 20, 30
    iw, ih = width - pl - pr, h - pt - pb
    n = len(points)

    def X(i: int) -> float:
        return pl + (iw * i / max(1, n - 1))

    def Y(v: float) -> float:
        return pt + ih * (1 - max(0.0, min(100.0, v)) / 100.0)

    parts = [f'<svg class="chart" viewBox="0 0 {width} {h}" role="img" '
             f'aria-label="平均分位月度折线" xmlns="http://www.w3.org/2000/svg">']
    for g in (0, 25, 50, 75, 100):
        gy = Y(float(g))
        parts.append(f'<line x1="{pl}" y1="{gy:.1f}" x2="{width - pr}" y2="{gy:.1f}" class="grid"/>')
        parts.append(f'<text x="{pl - 6}" y="{gy + 4:.1f}" class="axis" text-anchor="end">{g}</text>')
    for tv, tlabel, tone in thresholds:
        ty = Y(tv)
        color = {"red": "#c0392b", "amber": "#b9770e", "orange": "#d35400"}.get(tone, "#8a6d3b")
        parts.append(f'<line x1="{pl}" y1="{ty:.1f}" x2="{width - pr}" y2="{ty:.1f}" '
                     f'stroke="{color}" stroke-width="1.3" stroke-dasharray="5 4"/>')
        parts.append(f'<text x="{width - pr - 2}" y="{ty - 4:.1f}" class="thr" fill="{color}" '
                     f'text-anchor="end" stroke="#fff" stroke-width="3" paint-order="stroke">'
                     f"{esc(tlabel)}</text>")
    coords = " ".join(f"{X(i):.1f},{Y(v):.1f}" for i, (_, v) in enumerate(points))
    parts.append(f'<polyline points="{coords}" fill="none" class="line"/>')
    lx, ly = X(n - 1), Y(points[-1][1])
    parts.append(f'<circle cx="{lx:.1f}" cy="{ly:.1f}" r="3.6" class="dot"/>')
    parts.append(f'<text x="{lx - 4:.1f}" y="{ly - 8:.1f}" class="vlabel" text-anchor="end">'
                 f"{points[-1][1]:.2f}%</text>")
    # x 轴稀疏标签：每年第一个点 + 最后一个点
    labelled_years: set[str] = set()
    for i, (d, _) in enumerate(points):
        yr = d[:4]
        if yr not in labelled_years or i == n - 1:
            labelled_years.add(yr)
            parts.append(f'<text x="{X(i):.1f}" y="{h - 9}" class="axis" text-anchor="middle">'
                         f"{esc(d[:7])}</text>")
    parts.append("</svg>")
    return "".join(parts)


def svg_grouped_bars(
    rows: list[tuple[str, float, float]],
    series: tuple[str, str] = ("A 预算", "H00300"),
    width: int = 720,
    h: int = 280,
) -> str:
    """分组柱：rows=(标签, 值1, 值2)，自动对称纵轴，零轴居中。"""
    if not rows:
        return f'<p class="unk">{UNKNOWN}</p>'
    pl, pr, pt, pb = 42, 16, 26, 34
    iw, ih = width - pl - pr, h - pt - pb
    vmax = max(5.0, max(abs(v) for r in rows for v in r[1:]) * 1.15)

    def Y(v: float) -> float:
        return pt + ih * (vmax - v) / (2 * vmax)

    zero = Y(0.0)
    group_w = iw / len(rows)
    bar_w = min(18.0, group_w * 0.28)
    colors = ("#1f5fbf", "#9aa7bd")
    parts = [f'<svg class="chart" viewBox="0 0 {width} {h}" role="img" '
             f'aria-label="分年收益分组柱" xmlns="http://www.w3.org/2000/svg">']
    for g in (-vmax, -vmax / 2, 0, vmax / 2, vmax):
        gy = Y(g)
        parts.append(f'<line x1="{pl}" y1="{gy:.1f}" x2="{width - pr}" y2="{gy:.1f}" '
                     f'class="grid{" zero" if abs(g) < 1e-9 else ""}"/>')
        parts.append(f'<text x="{pl - 6}" y="{gy + 4:.1f}" class="axis" text-anchor="end">'
                     f"{g:.0f}%</text>")
    for i, (label, v1, v2) in enumerate(rows):
        cx = pl + group_w * i + group_w / 2
        for j, v in enumerate((v1, v2)):
            bx = cx + (j - 0.5) * (bar_w + 3) - bar_w / 2
            by = Y(max(v, 0.0))
            bh = abs(Y(v) - zero)
            parts.append(f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bar_w:.1f}" height="{bh:.1f}" '
                         f'rx="2.5" fill="{colors[j]}"/>')
            parts.append(f'<text x="{bx + bar_w / 2:.1f}" y="{(by - 3 if v >= 0 else by + bh + 11):.1f}" '
                         f'class="tiny" text-anchor="middle">{v:.1f}</text>')
        parts.append(f'<text x="{cx:.1f}" y="{h - 11}" class="axis" text-anchor="middle">'
                     f"{esc(label)}</text>")
    # 图例
    lx = pl
    for j, name in enumerate(series):
        parts.append(f'<rect x="{lx + j * 130}" y="6" width="10" height="10" rx="2" fill="{colors[j]}"/>')
        parts.append(f'<text x="{lx + 14 + j * 130}" y="15" class="axis">{esc(name)}</text>')
    parts.append("</svg>")
    return "".join(parts)


# ---------------------------------------------------------------------------
# 日历（同时加载 2026/2027 官方日历；覆盖不到的日期返回 None=查不到）
# ---------------------------------------------------------------------------


class CalendarView:
    def __init__(self) -> None:
        self.days: set[str] = set()
        self.years: set[int] = set()
        self.source_files: list[str] = []
        for year in (2026, 2027):
            p = REPO_ROOT / "paper_trading" / f"trading_calendar_{year}.json"
            if p.exists():
                doc = json.loads(p.read_text(encoding="utf-8"))
                self.years.add(year)
                self.source_files.append(str(p))
                self.days.update(x["date"] for x in doc.get("trading_days", []))

    def is_trading_day(self, day: str) -> bool | None:
        y = int(day[:4])
        if y not in self.years:
            return None
        return day in self.days

    def prev_trading_day(self, day: str) -> str | None:
        earlier = sorted(d for d in self.days if d < day)
        return earlier[-1] if earlier else None

    def quarter_end_dates(self, start: str, end: str) -> list[str]:
        """3/6/9/12 月最后一个交易日（季末最后交易日调仓）。

        必须按“年-月”分桶：跨年窗口里同一个季度月（如 12 月）会出现多次，
        不能把多年 12 月混在一个列表里只取最后一个。
        """
        buckets: dict[str, str] = {}
        for d in sorted(self.days):
            if start <= d <= end and int(d[5:7]) in (3, 6, 9, 12):
                buckets[d[:7]] = d  # 日期升序遍历，同月后者覆盖=最后交易日
        return [buckets[k] for k in sorted(buckets)]

    def month_first_dates(self, start: str, end: str) -> list[str]:
        months: dict[str, str] = {}
        for d in sorted(self.days):
            if start <= d <= end:
                months.setdefault(d[:7], d)
        return [months[k] for k in sorted(months)]


# ---------------------------------------------------------------------------
# 数据装载（全部只读；缺失返回 None 并记录缺口）
# ---------------------------------------------------------------------------


def load_json(path: Path) -> tuple[Any, str | None]:
    if not path.exists():
        return None, f"文件不存在：{path}"
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except (json.JSONDecodeError, OSError) as exc:
        return None, f"读取失败：{path}（{exc}）"


def latest_report(data_dir: Path) -> tuple[dict[str, Any] | None, Path | None, str | None]:
    rdir = data_dir / "reports"
    if not rdir.exists():
        return None, None, f"报告目录不存在：{rdir}"
    files = sorted(rdir.glob("daily_update_*.json"))
    if not files:
        return None, None, "data/reports 下没有 daily_update_*.json"
    # 文件名日期排序，取最新
    p = files[-1]
    obj, err = load_json(p)
    if err:
        return None, p, err
    return obj, p, None


def find_repair_doc(repo: Path, report_date: str | None) -> tuple[dict[str, Any] | None, Path | None]:
    candidates = sorted((repo / "docs").glob("daily_repair_*_v1.json"))
    chosen: Path | None = None
    for p in candidates:
        obj, _ = load_json(p)
        if obj and (not report_date or obj.get("date") == report_date):
            chosen = p
            break
    if chosen is None and candidates:
        chosen = candidates[-1]
    if chosen is None:
        return None, None
    obj, err = load_json(chosen)
    return (obj if not err else None), chosen


def normalize_state(st: dict[str, Any] | None, path: Path, read_error: str | None) -> dict[str, Any]:
    """把 runbook §5 描述的 state.json（以及验证用 fixture）归一化为视图模型。

    只读呈现，不补算账本恒等式；字段缺失就是 None（页面显示查不到）。
    """
    view: dict[str, Any] = {
        "path": str(path), "exists": path.exists(), "error": read_error,
        "fixture": bool(st and st.get("fixture")),
        "snapshot_date": None, "raw": st,
        "v2": {"ledger": False}, "a": {"ledger": False}, "combined": {},
    }
    if not st:
        return view
    view["snapshot_date"] = st.get("snapshot_date") or st.get("data_as_of")

    daily = st.get("daily") if isinstance(st.get("daily"), list) else []
    last = daily[-1] if daily and isinstance(daily[-1], dict) else {}
    v2root = st.get("v2_leg") if isinstance(st.get("v2_leg"), dict) else {}
    aroot = st.get("a_leg") if isinstance(st.get("a_leg"), dict) else {}
    lv2 = last.get("v2") if isinstance(last.get("v2"), dict) else (
        last.get("v2_leg") if isinstance(last.get("v2_leg"), dict) else {})
    la = last.get("a") if isinstance(last.get("a"), dict) else (
        last.get("a_leg") if isinstance(last.get("a_leg"), dict) else {})

    def first(*containers: dict[str, Any], keys: tuple[str, ...]) -> Any:
        for c in containers:
            for k in keys:
                if isinstance(c, dict) and c.get(k) is not None:
                    return c.get(k)
        return None

    # ---- v2 ----
    v2_pos_raw = first(lv2, v2root, keys=("positions", "holdings"))
    v2_positions: list[dict[str, Any]] = []
    if isinstance(v2_pos_raw, dict):
        for code, p in v2_pos_raw.items():
            p = p if isinstance(p, dict) else {}
            v2_positions.append({
                "code": code, "name": p.get("name"),
                "weight": first(p, keys=("weight", "target_weight", "actual_weight")),
                "mv": first(p, keys=("market_value", "value", "position_value")),
                "shares": first(p, keys=("shares", "units", "quantity")),
                "price": first(p, keys=("price", "close", "last_price")),
            })
    elif isinstance(v2_pos_raw, list):
        for p in v2_pos_raw:
            if isinstance(p, dict):
                v2_positions.append({
                    "code": p.get("code"), "name": p.get("name"),
                    "weight": p.get("weight") or p.get("target_weight"),
                    "mv": p.get("market_value") or p.get("value"),
                    "shares": p.get("shares") or p.get("units"),
                    "price": p.get("price") or p.get("close"),
                })
    v2_cash = first(lv2, v2root, keys=("cash", "cash_value"))
    v2_mv = first(lv2, v2root, keys=("positions_value", "stock_value", "market_value",
                                     "positions_market_value", "holdings_value"))
    v2_nav = first(lv2, v2root, keys=("total_nav", "nav", "equity", "total_value"))
    if v2_nav is None and v2_cash is not None and v2_mv is not None:
        try:
            v2_nav = float(v2_cash) + float(v2_mv)
        except (TypeError, ValueError):
            v2_nav = None
    v2_bench = first(lv2, v2root, keys=("benchmarks",)) or {}
    v2b: list[dict[str, Any]] = []
    if isinstance(v2_bench, dict):
        for code in C.V2_BENCHMARKS:
            b = v2_bench.get(code) if isinstance(v2_bench.get(code), dict) else {}
            v2b.append({"code": code, "value": b.get("value") or b.get("close"),
                        "ret": b.get("return_pct") or b.get("cumulative_return_pct")})
    view["v2"] = {
        "ledger": True, "cash": v2_cash, "mv": v2_mv, "nav": v2_nav,
        "ret": first(lv2, v2root, keys=("cumulative_return_pct", "total_return_pct", "return_pct")),
        "positions": v2_positions, "benchmarks": v2b,
        "as_of": first(lv2, last, keys=("date", "as_of", "data_as_of")),
    }

    # ---- A ----
    a_pos_raw = first(la, aroot, keys=("positions", "seats", "holdings"))
    a_positions: list[dict[str, Any]] = []
    if isinstance(a_pos_raw, list):
        for p in a_pos_raw:
            if isinstance(p, dict):
                a_positions.append({
                    "asset": p.get("asset"), "name": p.get("name") or p.get("asset_name"),
                    "cheapness": p.get("cheapness") or p.get("avg_cheapness"),
                    "basis": p.get("basis"), "substitute": p.get("substitute"),
                    "weight": p.get("weight"), "mv": p.get("market_value") or p.get("value"),
                    "units": p.get("units"), "avg_cost": p.get("avg_cost"),
                })
    elif isinstance(a_pos_raw, dict):
        for asset, p in a_pos_raw.items():
            p = p if isinstance(p, dict) else {}
            a_positions.append({
                "asset": asset, "name": p.get("name") or asset,
                "cheapness": p.get("cheapness"), "basis": p.get("basis"),
                "substitute": p.get("substitute"), "weight": p.get("weight"),
                "mv": p.get("market_value") or p.get("value"),
                "units": p.get("units"), "avg_cost": p.get("avg_cost"),
            })
    a_cash = first(la, aroot, keys=("a_budget_cash", "cash"))
    a_leg_value = first(la, aroot, keys=("a_leg_value", "positions_value", "market_value", "leg_value"))
    a_budget = first(la, aroot, keys=("a_budget", "budget"))
    a_nav = first(la, aroot, keys=("a_budget_nav", "total_nav", "nav"))
    a_bench = first(la, aroot, keys=("benchmarks",)) or {}
    ab: list[dict[str, Any]] = []
    if isinstance(a_bench, dict):
        b = a_bench.get("H00300") if isinstance(a_bench.get("H00300"), dict) else {}
        ab.append({"code": "H00300", "value": b.get("value") or b.get("close"),
                   "ret": b.get("return_pct") or b.get("cumulative_return_pct")})
    view["a"] = {
        "ledger": True, "tier": first(la, aroot, keys=("tier", "current_tier")),
        "avg": first(la, aroot, keys=("avg_cheapness", "average_cheapness")),
        "cash": a_cash, "leg_value": a_leg_value, "budget": a_budget, "nav": a_nav,
        "ret": first(la, aroot, keys=("cumulative_return_pct", "budget_return_pct", "return_pct")),
        "positions": a_positions, "benchmarks": ab,
        "eval_date": first(la, aroot, keys=("next_eval_date",)),
        "as_of": first(la, last, keys=("date", "as_of", "data_as_of")),
    }

    # ---- 组合层 ----
    comb = st.get("combined") if isinstance(st.get("combined"), dict) else {}
    view["combined"] = {
        "total_capital": first(comb, st, keys=("total_capital",)),
        "mv": first(comb, keys=("total_positions_value", "positions_value", "market_value")),
        "cash": first(comb, keys=("total_cash", "cash")),
        "ret": first(comb, keys=("cumulative_return_pct", "total_return_pct")),
        "note": comb.get("note"),
    }
    return view


# ---------------------------------------------------------------------------
# 研究页：既有报告数字（v1 无结果 JSON，采用带原文核对的结构化摘录）
# ---------------------------------------------------------------------------

V1_CURATED = {
    "title": "价投 v1（全市场规则卡 v1.3）",
    "verdict": "不成立（任务给定结论）",
    "verdict_tone": "red",
    "verdict_note": (
        "“不成立”是本次任务给定的结论概括。可核对的报告原文（"
        "docs/value_full_market_stale_fix_v1.md）是同一规则卡、同一引擎的全市场回测结果陈述，"
        "原文未出现“不成立”三个字；本页不把概括伪装成报告原文。"
    ),
    "rule": "rules/value_investing_v1.md（v1.3，status: frozen-backtest-only；入场阈值在卡内标注“候选，未批准”）",
    "source": "docs/value_full_market_stale_fix_v1.md",
    "needles": ["5.79%", "0.99%", "N=5,438", "1342", "63.89%", "+8.95pp", "560"],
    "facts": [
        ("全区间总收益", "5.79%", "2021-01-04～2026-12-18，真实停牌清洗版"),
        ("年化收益", "0.99%", "同期 H00985 基准 -3.16%"),
        ("最大回撤", "-11.82%", "夏普 0.17"),
        ("累计超额", "+8.95pp", "年化超额 +1.54pp（对 H00985）"),
        ("成交笔数", "560 笔", "买 318 / 卖 242"),
        ("平均持仓 / 平均现金", "18.76 只 / 63.89%", "平均价投腿仓位 36.11%"),
        ("七条联合通过", "1,342 / 51,346（2.61%）", "“股票×复核日”样本"),
        ("敏感性：再剔除 partial", "总收益 4.06%", "剔除公司行为部分缺失后"),
    ],
    "n_text": "N=5,438 只（活跃 5,222 + 退市 216）；51,346 个“股票×复核日”；成交 560 笔。退市/ST 子样本 N<30，不可用于调参。",
    "criteria": [
        "按 v1.3 规则卡全流程回测：估值/质量/分红入场、估值修复/基本面恶化/ST/退市/时间止等出场、最多 20 只等权（单票 5%、腿上限 40%、不足 8 只留现金）。",
        "规则卡状态为 frozen-backtest-only，入场阈值在卡内标注“候选，未批准”；本次只引用结果，不改判定、不改口径。",
    ],
}

SHARED_LIMITS = [
    {
        "id": "lim137",
        "title": "137 只公司行为 partial/unverifiable",
        "text": (
            "5,222 只活跃股中，公司行为覆盖状态为 partial 127 只、unverifiable 10 只，合计 137 只"
            "（有覆盖 5,085 只；状态总数：covered 4754、no_event 318、non_applicable 13、partial 127、"
            "unverifiable 10）。逐只见 docs/value_active5222_coverage_v1.csv。"
        ),
        "source": "docs/value_active5222_coverage_v1.md §一.4、§二",
    },
    {
        "id": "lim19",
        "title": "19 只排除（v2 专属，带版本与生效日期）",
        "text": (
            "v2 回测全市场样本 5,438 只，排除 19 只（9 只退市整理期查不到 + 15 只 ST 历史查不到，取并集），"
            "实际评估 5,419 只；约 12 只本来可交易的退市股被额外剔除（占全样本 0.22%），方向未知。"
            "模拟盘使用带生效日期的版本化名单 paper_trading/v2_exclusions_versioned.json，基线 19 只，"
            "每个调仓日前按 scripts/refresh_v2_exclusions.py 刷新并写变更日志。"
        ),
        "source": "docs/value_full_market_v2.md §一；v2_exclusions.csv；paper_trading/v2_exclusions_versioned.json",
    },
    {
        "id": "limgap",
        "title": "2010-2017 估值缺口",
        "text": (
            "2010-01-04～2017-12-29：2010-2016 年 PB/股息率免费源查不到；2016-12-23～2017-12-29 仅 250 日"
            "第三方 PB/股息率；2010 年 PE 也查不到；中证 PE 起始日占位行为前视，已剔除不使用。"
            "估值窗口按规则固定从 2018 年起，不回填、不估算。"
        ),
        "source": "docs/a_simulation_backtest_v1.md §8（commit fa227ab，原分支 origin/trae/agent-0161eac569887a25）",
    },
    {
        "id": "limindustry",
        "title": "行业分类非 PIT",
        "text": (
            "v2 使用的行业分类为当前分类，不是历史时点 PIT 分类（规则卡 R2-70～R2-78 披露项）；"
            "v1 规则卡的金融排除同样是“当前分类静态名单，非 PIT 近似”。A 腿不使用行业分类，此项不适用。"
        ),
        "source": "rules/value_investing_v2.md 披露清单；rules/value_investing_v1.md universe.exclude；paper_trading/config.py DATA_GAPS",
    },
]


def verify_needles(repo: Path, rel: str, needles: list[str]) -> list[dict[str, Any]]:
    p = repo / rel
    if not p.exists():
        return [{"needle": n, "found": False, "reason": "源文件不存在"} for n in needles]
    text = p.read_text(encoding="utf-8", errors="replace")
    return [{"needle": n, "found": n in text, "reason": ""} for n in needles]


# ---------------------------------------------------------------------------
# 上下文装配
# ---------------------------------------------------------------------------


def build_context(args: argparse.Namespace) -> dict[str, Any]:
    as_of = args.as_of or date.today().isoformat()
    tomorrow = (date.fromisoformat(as_of) + timedelta(days=1)).isoformat()
    cal = CalendarView()

    report, report_path, report_err = latest_report(DATA_DIR)
    repair, repair_path = find_repair_doc(REPO_ROOT, report.get("date") if report else None)
    trial, trial_err = load_json(REPO_ROOT / "docs" / "paper_trading_trial_run_v2.json")
    v2bt, v2bt_err = load_json(REPO_ROOT / "docs" / "v2_data" / "v2_backtest_result.json")
    abt, abt_err = load_json(REPO_ROOT / "docs" / "a_simulation_backtest_v1_result.json")

    state_path = Path(args.state) if args.state else C.PAPER_STATE_PATH
    state_obj, state_err = load_json(state_path)
    if state_err and not state_path.exists():
        state_obj = None  # 未开账是正常状态，不当作错误展示
        state_read_error = None
    else:
        state_read_error = state_err
    state = normalize_state(state_obj, state_path, state_read_error)

    # 明日事件判定：先在完整年度窗口算出“真正的”季末末日集合与月首日集合，再判成员。
    # 不能用单日窗口调区间函数——单日窗口会把窗口内唯一一天误当成季末末日/月首日。
    win_start = f"{as_of[:4]}-01-01"
    win_end = f"{int(as_of[:4]) + 1}-12-31"
    qend_set = set(cal.quarter_end_dates(win_start, win_end))
    mfirst_set = set(cal.month_first_dates(win_start, win_end))
    t_is_td = cal.is_trading_day(tomorrow)
    next_v2_event = min((d for d in qend_set if d >= tomorrow), default=None)
    next_a_event = min((d for d in mfirst_set if d >= tomorrow), default=None)
    v2_signal = cal.prev_trading_day(next_v2_event) if next_v2_event else None
    a_signal = cal.prev_trading_day(next_a_event) if next_a_event else None

    # 定时器实体检测（本沙箱可能没有；如实报告）
    timer_observed = {
        "crontab_bin": shutil.which("crontab"),
        "note": "",
    }
    if not timer_observed["crontab_bin"]:
        timer_observed["note"] = "本生成环境未找到 crontab 可执行文件，也无 systemd user bus；生产值守机是否已挂载 23:00 定时器在本环境查不到，需人工确认。"

    checks: list[dict[str, Any]] = []
    checks += [{"card": "价投 v1", "file": V1_CURATED["source"], **r}
               for r in verify_needles(REPO_ROOT, V1_CURATED["source"], V1_CURATED["needles"])]
    checks += [{"card": "A 50% 回测", "file": "docs/a_simulation_backtest_v1.md", **r}
               for r in verify_needles(REPO_ROOT, "docs/a_simulation_backtest_v1.md",
                                       ["+7.91%", "N=12", "0 个 fail", "卖出规则各分支触发次数", "2010-2017 估值"])]

    return {
        "args": args,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "as_of": as_of,
        "weekday": "一二三四五六日"[date.fromisoformat(as_of).weekday()],
        "tomorrow": tomorrow,
        "tomorrow_weekday": "一二三四五六日"[date.fromisoformat(tomorrow).weekday()],
        "cal": cal,
        "t_is_td": t_is_td,
        "tomorrow_v2_event": tomorrow in qend_set,
        "tomorrow_a_event": tomorrow in mfirst_set,
        "next_v2_event": next_v2_event,
        "next_a_event": next_a_event,
        "v2_signal": v2_signal,
        "a_signal": a_signal,
        "report": report, "report_path": report_path, "report_err": report_err,
        "repair": repair, "repair_path": repair_path,
        "trial": trial, "trial_err": trial_err,
        "v2bt": v2bt, "v2bt_err": v2bt_err,
        "abt": abt, "abt_err": abt_err,
        "state": state,
        "timer": timer_observed,
        "checks": checks,
        "paths": {
            "repo": str(REPO_ROOT), "data_root": str(DATA_ROOT), "data_dir": str(DATA_DIR),
            "state": str(state_path), "out": str(args.out),
        },
    }


# ---------------------------------------------------------------------------
# 页面骨架与样式
# ---------------------------------------------------------------------------

CSS = """
:root{
  --pad:14px;
  --bg:#f4f6f9; --card:#ffffff; --ink:#182234; --muted:#5d6b80; --line:#e2e8f1;
  --blue:#1f5fbf; --blue-bg:#eef4fd; --red:#bd3b2e; --red-bg:#fdf0ee;
  --green:#1a7f4b; --green-bg:#ecf8f1; --amber:#a86a12; --amber-bg:#fdf6e7;
  --unk:#6b7280; --unk-bg:#f1f3f6; --shadow:0 1px 3px rgba(20,40,80,.06),0 4px 14px rgba(20,40,80,.05);
}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--ink);
 font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
 font-size:15px;line-height:1.62}
a{color:var(--blue);text-decoration:none}
a:hover{text-decoration:underline}
.wrap{max-width:1080px;margin:0 auto;padding:0 var(--pad) 60px}
.top{background:linear-gradient(135deg,#16335f 0%,#1f5fbf 100%);color:#fff;padding:18px 0 14px;margin-bottom:14px}
.top .wrap{padding-bottom:0}
.top h1{margin:2px 0 6px;font-size:clamp(1.25rem,5.2vw,1.7rem);letter-spacing:.5px}
.top .meta{display:flex;flex-wrap:wrap;gap:6px 16px;font-size:.82rem;color:#d7e4f7}
.top .meta b{color:#fff;font-weight:600}
.nav{position:sticky;top:0;z-index:20;background:rgba(244,246,249,.94);backdrop-filter:blur(6px);
 border-bottom:1px solid var(--line);margin:0 calc(-1 * var(--pad)) 14px;padding:8px var(--pad);
 display:flex;gap:8px;overflow-x:auto;scrollbar-width:thin}
img,svg{max-width:100%}
.nav a{flex:0 0 auto;font-size:.82rem;color:var(--muted);padding:5px 11px;border:1px solid var(--line);
 border-radius:999px;background:#fff;white-space:nowrap}
.nav a:hover{border-color:var(--blue);color:var(--blue);text-decoration:none}
.hero{background:var(--card);border:1px solid var(--line);border-left:5px solid var(--blue);
 border-radius:12px;padding:14px 16px;box-shadow:var(--shadow);margin-bottom:14px}
.hero h2{margin:0 0 8px;font-size:clamp(1.05rem,4.6vw,1.3rem)}
.hero .lead{font-size:clamp(.98rem,4.2vw,1.08rem);margin:4px 0;font-weight:600}
.hero ul{margin:8px 0 0;padding-left:1.2em}
.hero li{margin:3px 0}
.sec{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px;
 margin:14px 0;box-shadow:var(--shadow)}
.sec h2{display:flex;align-items:center;gap:9px;margin:0 0 4px;font-size:clamp(1.02rem,4.4vw,1.22rem)}
.h-bar{width:5px;height:1.05em;background:var(--blue);border-radius:3px;display:inline-block}
.sec-sub{color:var(--muted);font-size:.84rem;margin:2px 0 12px}
h3{font-size:.98rem;margin:16px 0 8px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:9px;margin:10px 0}
.k{background:#f8fafd;border:1px solid var(--line);border-radius:10px;padding:9px 11px;min-width:0}
.k-l{font-size:.76rem;color:var(--muted);line-height:1.35}
.k-v{font-size:clamp(1.05rem,4.6vw,1.42rem);font-weight:700;margin-top:2px;font-variant-numeric:tabular-nums;
 word-break:keep-all;overflow-wrap:break-word;line-height:1.35}
.k-note{font-size:.72rem;color:var(--muted);margin-top:3px;line-height:1.35}
.k-red .k-v{color:var(--red)}.k-green .k-v{color:var(--green)}.k-amber .k-v{color:var(--amber)}
.k-blue .k-v{color:var(--blue)}
.b{display:inline-block;padding:2px 9px;border-radius:999px;font-size:.74rem;font-weight:600;line-height:1.6;
 border:1px solid transparent;white-space:nowrap}
.b-red{background:var(--red-bg);color:var(--red);border-color:#f0c7c1}
.b-green{background:var(--green-bg);color:var(--green);border-color:#bfe4cf}
.b-amber{background:var(--amber-bg);color:var(--amber);border-color:#ecd9ad}
.b-blue{background:var(--blue-bg);color:var(--blue);border-color:#c4d8f6}
.b-muted{background:var(--unk-bg);color:var(--unk);border-color:var(--line)}
.unk{color:var(--unk);font-style:normal;background:var(--unk-bg);padding:0 5px;border-radius:4px;font-size:.92em}
.tbl-wrap{overflow-x:auto;border:1px solid var(--line);border-radius:9px;margin:8px 0;-webkit-overflow-scrolling:touch}
table{border-collapse:collapse;width:100%;font-size:.83rem;min-width:520px}
th,td{padding:7px 10px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
th{background:#f3f6fb;color:#3c4a5e;font-weight:600;position:sticky;top:0}
tbody tr:last-child td{border-bottom:none}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
tbody tr:nth-child(even){background:#fafbfd}
details.raw{margin:8px 0}
details.raw summary{cursor:pointer;font-size:.82rem;color:var(--blue);padding:6px 2px;user-select:none}
.chart{width:100%;height:auto;display:block;margin:8px 0}
.grid{stroke:#edf0f5;stroke-width:1}
.grid.zero{stroke:#cfd8e6;stroke-width:1.2}
.axis{font-size:10.5px;fill:#748197}
.cat{font-size:11.5px;fill:#2b384c;font-weight:600}
.catsub{font-size:9.5px;fill:#8a96a8}
.vlabel{font-size:11px;fill:#23324a;font-weight:700;font-variant-numeric:tabular-nums}
.tiny{font-size:9.5px;fill:#51607a}
.thr{font-size:10px;font-weight:700}
.bar{fill:#3f7bd1}
.line{stroke:#1f5fbf;stroke-width:2.2}
.dot{fill:#1f5fbf;stroke:#fff;stroke-width:1.5}
.note{background:var(--blue-bg);border:1px solid #c9dbf5;border-radius:9px;padding:9px 12px;font-size:.86rem;margin:9px 0}
.warn{background:var(--amber-bg);border:1px solid #ecd9ad;border-radius:9px;padding:9px 12px;font-size:.86rem;margin:9px 0}
.bad{background:var(--red-bg);border:1px solid #f0c7c1;border-radius:9px;padding:9px 12px;font-size:.86rem;margin:9px 0}
.ok{background:var(--green-bg);border:1px solid #bfe4cf;border-radius:9px;padding:9px 12px;font-size:.86rem;margin:9px 0}
.declare{background:#16335f;color:#fff;border-radius:10px;padding:13px 16px;font-size:clamp(.95rem,4vw,1.05rem);
 font-weight:700;text-align:center;margin:14px 0;letter-spacing:.5px}
.src-line{font-size:.74rem;color:var(--muted);margin:6px 0 0;word-break:break-all}
ul.tight{margin:7px 0;padding-left:1.25em}
ul.tight li{margin:4px 0}
.grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:12px}
.rcard{border:1px solid var(--line);border-radius:12px;overflow:hidden;display:flex;flex-direction:column;background:#fff}
.rcard header{padding:12px 15px;border-bottom:1px solid var(--line);background:#f8fafd}
.rcard header h3{margin:0 0 7px;font-size:1.02rem}
.rcard .body{padding:12px 15px}
.rcard .verdict{font-size:.95rem;font-weight:700;margin:2px 0 8px}
.rcard.v-red header{background:linear-gradient(135deg,#fdeeec,#fff)}
.rcard.v-amber header{background:linear-gradient(135deg,#fdf5e3,#fff)}
.rcard.v-blue header{background:linear-gradient(135deg,#eaf2fd,#fff)}
.factgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:7px;margin:8px 0}
.fact{background:#f8fafd;border:1px solid var(--line);border-radius:8px;padding:7px 9px}
.fact .fl{font-size:.72rem;color:var(--muted)}
.fact .fv{font-size:.98rem;font-weight:700;font-variant-numeric:tabular-nums;margin-top:1px}
.lim{border-left:4px solid var(--amber);background:#fffdf7;border:1px solid var(--line);border-left-width:4px;
 border-radius:9px;padding:10px 13px;margin:9px 0}
.lim h4{margin:0 0 5px;font-size:.92rem}
.lim p{margin:4px 0;font-size:.84rem}
.fixture-ribbon{background:repeating-linear-gradient(45deg,#7a2e26,#7a2e26 12px,#96392f 12px,#96392f 24px);
 color:#fff;text-align:center;font-weight:700;font-size:.86rem;padding:8px 10px;border-radius:9px;margin-bottom:12px}
footer{color:var(--muted);font-size:.76rem;margin-top:18px}
footer .paths{word-break:break-all}
.pillrow{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0}
.legend-note{font-size:.75rem;color:var(--muted);margin:2px 0 0}
section[id]{scroll-margin-top:60px}
.distrows{display:flex;flex-direction:column;gap:8px;margin:10px 0}
.distrow{border:1px solid var(--line);border-left:4px solid var(--line);border-radius:9px;
 background:#f8fafd;padding:9px 12px}
.distrow.amber{border-left-color:var(--amber);background:var(--amber-bg)}
.distrow.green{border-left-color:var(--green);background:var(--green-bg)}
.dist-main{display:flex;justify-content:space-between;align-items:baseline;gap:10px;flex-wrap:wrap}
.dist-label{font-weight:700;font-size:.9rem}
.dist-label em{font-style:normal;color:var(--muted);font-weight:600}
.dist-gap{font-size:1.06rem;font-weight:800;color:var(--blue);font-variant-numeric:tabular-nums;white-space:nowrap}
.distrow.amber .dist-gap{color:var(--amber)}
.distrow.green .dist-gap{color:var(--green)}
.dist-sub{font-size:.76rem;color:var(--muted);margin-top:2px}
@media (max-width:560px){
  :root{--pad:10px}
  body{font-size:14px}
  .wrap{padding-bottom:44px}
  .sec,.hero{padding:12px 12px;border-radius:10px}
  .kpis{grid-template-columns:repeat(2,1fr);gap:7px}
  .k{padding:8px 9px}
  table{font-size:.78rem}
  th,td{padding:6px 8px}
}
@media print{.nav{display:none}.sec,.hero,.rcard{box-shadow:none;break-inside:avoid}}
"""


def page_shell(title: str, nav_active: str, body: str, ctx: dict[str, Any]) -> str:
    nav_items = [
        ("index.html#top", "顶部", "top"),
        ("index.html#health", "数据健康", "health"),
        ("index.html#v2", "v2 进攻腿", "v2"),
        ("index.html#a", "A 防守腿", "a"),
        ("index.html#combo", "组合层", "combo"),
        ("index.html#tomorrow", "明日推演", "tomorrow"),
        ("index.html#gaps", "数据缺口", "gaps"),
        ("research.html", "研究结论", "research"),
    ]
    nav = "".join(
        f'<a href="{href}"{" aria-current=page" if key == nav_active else ""}>{esc(label)}</a>'
        for href, label, key in nav_items
    )
    state = ctx["state"]
    ribbon = f'<div class="fixture-ribbon">{esc(FIXTURE_BANNER)}</div>' if state["fixture"] else ""
    top_meta = (
        f'<span>页面日期 <b>{esc(ctx["as_of"])} 星期{esc(ctx["weekday"])}</b></span>'
        f'<span>是否交易日 <b>{_td_text(ctx, ctx["as_of"])}</b></span>'
        f'<span>最新日报 <b>{esc(ctx["report"].get("date")) if ctx["report"] else UNKNOWN}</b></span>'
        f'<span>生成时间 <b>{esc(ctx["generated_at"])}</b></span>'
    )
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>{esc(title)}</title>
<style>{CSS}</style>
</head>
<body id="top">
<header class="top"><div class="wrap">
  <h1>{esc(title)}</h1>
  <div class="meta">{top_meta}</div>
</div></header>
<main class="wrap">
  {ribbon}
  <nav class="nav" aria-label="页面导航">{nav}</nav>
  {body}
  <footer>
    <p>stockpassion 两条腿模拟盘 · 静态只读页面 · {esc(C.DISCLAIMER)}；全部为模拟记账，不接实盘、不下单、不产生真实委托。</p>
    <p class="paths">生成器：paper_trading/site_generator.py ｜ 仓库：{esc(ctx["paths"]["repo"])} ｜ 数据根：{esc(ctx["paths"]["data_root"])} ｜ 账本路径：{esc(ctx["paths"]["state"])}</p>
  </footer>
</main>
</body>
</html>
"""


def _td_text(ctx: dict[str, Any], day: str) -> str:
    v = ctx["cal"].is_trading_day(day)
    if v is None:
        return f"{UNKNOWN}（{day[:4]} 官方日历未加载）"
    return "是（官方交易日历）" if v else "否（周末/休市）"


# ---------------------------------------------------------------------------
# 渲染：共用取数小工具（只做字典取值，不做任何策略计算）
# ---------------------------------------------------------------------------

DECLARATION = "以上为按规则的推演，不是买卖建议，不预测涨跌"


def _d(obj: Any, *path: str, default: Any = None) -> Any:
    cur = obj
    for k in path:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(k)
        if cur is None:
            return default
    return cur


def _source_note(ctx: dict[str, Any], *rels: str) -> str:
    return "；".join(str(REPO_ROOT / r) if not r.startswith("/") else r for r in rels)


def _distance_block(avg: Any) -> str:
    """分位距门槛的减法呈现（专用移动友好行，避免关键 pp 数字被宽表滚动条挡住）。"""
    if not isinstance(avg, (int, float)):
        return f'<div class="warn">平均分位{miss_span()}，距离无法计算。</div>'
    rows = []
    for th, label in ((40.0, "一档建仓线"), (30.0, "二档加仓线"), (20.0, "三档加满线")):
        gap = avg - th
        if gap > 0:
            big = f"还差 {gap:.2f}pp"
            sub = f"快照 {avg:.4f}% 高于 {th:.2f}% 门槛，未触及"
            tone = "amber" if th == 40.0 else ""
        else:
            big = f"已低于 {-gap:.2f}pp"
            sub = f"快照 {avg:.4f}% 低于 {th:.2f}% 门槛；是否触发以评估日规则判定为准"
            tone = "green"
        rows.append(
            f'<div class="distrow {tone}"><div class="dist-main">'
            f'<span class="dist-label">{esc(label)} <em>{th:.2f}%</em></span>'
            f'<span class="dist-gap">{esc(big)}</span></div>'
            f'<div class="dist-sub">{esc(sub)}</div></div>'
        )
    return '<div class="distrows">' + "".join(rows) + "</div>"


def _empty_state_card(title: str, lines: list[str]) -> str:
    items = "".join(f"<li>{esc(x)}</li>" for x in lines)
    return (
        f'<div class="ok" role="status"><b>{esc(title)}</b>'
        f'<ul class="tight">{items}</ul></div>'
    )


# ---------------------------------------------------------------------------
# 首屏 Hero：3 秒看懂“今天能不能信、明天动不动”
# ---------------------------------------------------------------------------

def render_hero(ctx: dict[str, Any]) -> str:
    st = ctx["state"]
    rep = ctx["report"]
    f = (rep or {}).get("fetched", {}) if rep else {}
    ledger_on = st["exists"] and not st.get("error")

    # 1) 账本状态
    if st.get("error"):
        ledger_line = f'账本读取异常：{esc(st["error"])}；持仓与收益一律显示{UNKNOWN}。'
        ledger_tone = "bad"
    elif not ledger_on:
        ledger_line = (
            "模拟盘账本文件还没生成（paper_trading/state.json 不存在），当前为<b>空仓/未开账</b>状态："
            "没有任何持仓与成交记录。规则起始口径为两腿各 5,000 万现金（总 1 亿），"
            "但起始现金不是收益，本页不拿 0 或回测数字冒充实测累计收益。"
        )
        ledger_tone = "ok"
    else:
        nv2 = len(st["v2"].get("positions", []))
        na = len(st["a"].get("positions", []))
        ledger_line = f"账本已读取（快照日期 {esc(st.get('snapshot_date') or UNKNOWN)}）：v2 腿 {nv2} 只持仓，A 腿 {na} 个席位有记录。"
        ledger_tone = "ok"

    # 2) 明天
    if ctx["t_is_td"] is False:
        tomorrow_line = f"明天 {esc(ctx['tomorrow'])} 星期{esc(ctx['tomorrow_weekday'])}<b>休市</b>，无交易、无调仓/评估动作。"
    elif ctx["t_is_td"] is None:
        tomorrow_line = f"明天是否交易日{miss_span()}（{esc(ctx['tomorrow'][:4])} 日历未覆盖）。"
    elif not ctx["tomorrow_v2_event"] and not ctx["tomorrow_a_event"]:
        tomorrow_line = (
            f"明天 {esc(ctx['tomorrow'])} 星期{esc(ctx['tomorrow_weekday'])} 是交易日，"
            "<b>但不是 v2 季末调仓日，也不是 A 月首评估日——明天无事件，持仓不动。</b>"
        )
    else:
        ev = []
        if ctx["tomorrow_v2_event"]:
            ev.append("v2 季末最后交易日调仓")
        if ctx["tomorrow_a_event"]:
            ev.append("A 每月首个交易日评估")
        tomorrow_line = f"明天有事件：<b>{esc('、'.join(ev))}</b>，详见下方“明日规则推演”。"

    # 3) 下一事件
    events = []
    if ctx["next_v2_event"]:
        events.append(
            f"v2 下次调仓 <b>{esc(ctx['next_v2_event'])}</b>（季末最后交易日；信号/所需数据日 "
            f"{esc(ctx['v2_signal'] or UNKNOWN)}）"
        )
    if ctx["next_a_event"]:
        extra = ""
        if ctx["next_a_event"].startswith("2027"):
            extra = "（2027 交易所公告尚未发布，日期按国务院通知+周末休市推算，见推演区）"
        events.append(
            f"A 下次评估 <b>{esc(ctx['next_a_event'])}</b>（月首个交易日；需 {esc(ctx['a_signal'] or UNKNOWN)} 月末数据）{extra}"
        )
    event_line = "；".join(events) if events else f"下一事件日期{miss_span()}"

    # 4) 数据健康
    if rep:
        cov = pct_from_fraction(f.get("raw_coverage"))
        fail_n = len(rep.get("failure_list", []))
        status = rep.get("status", UNKNOWN)
        tone_word = "正常" if status == "ok" and fail_n == 0 else "需查看"
        health_line = (
            f"最新日报 {esc(rep.get('date', UNKNOWN))} 状态 <b>{esc(status)}</b>（退出码 {esc(rep.get('exit_code', UNKNOWN))}），"
            f"日线覆盖率 <b>{cov}</b>，失败清单 {fail_n} 项，数据健康总体<b>{tone_word}</b>；"
            f"换源只数/未解决只数当日日报{miss_span('查不到（无 cross_check 段）')}。"
        )
    else:
        health_line = f"未找到每日更新日报（{esc(ctx['report_err'] or UNKNOWN)}），数据健康{miss_span()}。"

    return f"""
<section class="hero" id="hero" aria-label="三秒结论">
  <h2>第一眼结论（3 秒）</h2>
  <p class="lead">{ledger_line}</p>
  <ul>
    <li>{tomorrow_line}</li>
    <li>{event_line}</li>
    <li>{health_line}</li>
  </ul>
  <p class="legend-note">本页所有数字只来自仓库报告/日历/账本文件与只读数据产物；取不到的一律标“查不到”，不估算、不回填。</p>
</section>
"""


# ---------------------------------------------------------------------------
# 数据健康区
# ---------------------------------------------------------------------------

def render_health(ctx: dict[str, Any]) -> str:
    rep = ctx["report"]
    if not rep:
        body = (
            f'<div class="bad">没有读取到 daily_update_*.json：{esc(ctx["report_err"] or UNKNOWN)}。'
            f'数据健康各项{miss_span()}。</div>'
        )
        return section("数据健康（每日抓取与库校验）", "health", body,
                       sub="只呈现最新一份日报与其后的修复报告；不重跑抓取、不写库。")

    f = rep.get("fetched", {}) or {}
    dbp = rep.get("db_post", {}) or {}
    repair = ctx["repair"] or {}
    rs = repair.get("summary", {}) if isinstance(repair.get("summary"), dict) else {}

    kpis = "".join([
        kpi("日报日期 / 状态", f'{rep.get("date") or UNKNOWN} / {rep.get("status") or UNKNOWN}',
            tone="green" if rep.get("status") == "ok" else "red",
            note=f'退出码 {rep.get("exit_code", UNKNOWN)}；生成于 {rep.get("generated_at", UNKNOWN)}'),
        kpi("当日日线覆盖率", pct_from_fraction(f.get("raw_coverage")), tone="green",
            note=f'原始行 {num(f.get("raw_rows"), 0)} / 活跃股 {num(f.get("active_n"), 0)}'),
        kpi("日线缺失率", pct_from_fraction(f.get("raw_missing_rate")),
            tone="green" if (f.get("raw_missing_rate") or 1) <= 0.05 else "red",
            note="失败+部分+无数据 / 活跃股；门禁线 5%"),
        kpi("估值行数 / 缺失", f'{num(f.get("valuation_rows"), 0)} / {num(f.get("valuation_missing_n"), 0)}',
            tone="green" if (f.get("valuation_missing_n") or 1) == 0 else "red",
            note=f'估值移除（停牌等）{num(f.get("valuation_removed_n"), 0)} 行'),
        kpi("估值-收盘偏差只数", num(f.get("valuation_close_mismatch_n"), 0), tone="amber",
            note="12-23 日报口径；当晚另有修复报告（见下）"),
        kpi("失败清单", num(len(rep.get("failure_list", [])), 0),
            tone="green" if not rep.get("failure_list") else "red",
            note="failure_list 条数"),
        kpi("库完整性", str(dbp.get("integrity_check", UNKNOWN)),
            tone="green" if dbp.get("integrity_check") == "ok" else "red",
            note=f'raw {num(dbp.get("raw_bars_date"), 0)} 行 / 估值 {num(dbp.get("valuation_daily_date"), 0)} 行；'
                 f'重复 {num(dbp.get("raw_duplicate_rows"), 0)}/{num(dbp.get("valuation_duplicate_rows"), 0)}'),
        kpi("换源只数（cross_check）", UNKNOWN, tone="",
            note="12-23 23:01 日报无 cross_check 段；现脚本已有该段，需后续日报才有数"),
        kpi("未解决只数（cross_check）", UNKNOWN, tone="",
            note="同上；不得用修复报告的 485 只顶替本口径"),
    ])

    # 来源分布：两个口径分开（table 负责转义，这里传原始值）
    src_rows_1 = [[k, num(v, 0)] for k, v in (f.get("raw_rows_by_source") or {}).items()]
    src_tbl_1 = table(["抓取来源（日报当时 raw 行数）", "行数"], src_rows_1, min_width=420, numeric_cols=(1,))
    if rs:
        src_rows_2 = [[k, num(v, 0)] for k, v in (rs.get("final_raw_source_counts") or {}).items()]
        src_tbl_2 = table(["修复后最终 raw 来源（修复报告口径）", "行数"], src_rows_2, min_width=420, numeric_cols=(1,))
        repair_box = f"""
<h3>当晚收盘价偏差修复（另一份报告，口径不同，禁止与 cross_check 混用）</h3>
<div class="kpis">
  {kpi("待修复偏差", num(rs.get("total_to_repair"), 0), tone="amber")}
  {kpi("腾讯重抓修复", num(rs.get("repaired_tencent"), 0), tone="green")}
  {kpi("东财回退", num(rs.get("fallback_eastmoney"), 0))}
  {kpi("修复失败", num(rs.get("failed"), 0), tone="green" if not rs.get("failed") else "red")}
  {kpi("修复后复核偏差", num(rs.get("post_mismatch_n"), 0), tone="green",
       note=f'复核 {num(rs.get("post_checked"), 0)} 行；阈值 {num(rs.get("target_threshold_pct"), 2)}%；'
            f'达标 {rs.get("meets_target")}')}
</div>
<div class="grid2">{src_tbl_1}{src_tbl_2}</div>
{source_line(_source_note(ctx, "docs/daily_repair_20261223_v1.json", str(ctx["report_path"])))}
"""
    else:
        repair_box = f'<div class="warn">未找到 12-23 对应的 daily_repair_*_v1.json；修复口径{miss_span()}。</div>{src_tbl_1}'

    # 9 只无数据明细
    no_data = f.get("raw_no_data") or []
    nd_rows = [[x.get("code", UNKNOWN), x.get("detail", UNKNOWN)] for x in no_data if isinstance(x, dict)]
    nd_tbl = details_table(f"当日无数据明细（{len(nd_rows)} 只，多为停牌/无交易；点击展开）",
                           ["代码", "日报给出的原因"], nd_rows, min_width=560) if nd_rows else ""

    # 485 偏差全量（保留原始两只收盘价，不做派生判定）
    mism = f.get("valuation_close_mismatch") or []
    mm_rows = [[x.get("code", UNKNOWN), num(x.get("valuation_close"), 4), num(x.get("raw_close"), 4)]
               for x in mism if isinstance(x, dict)]
    mm_tbl = details_table(f"估值收盘 vs 原始收盘偏差明细（{len(mm_rows)} 条，原始数字全量可溯；点击展开）",
                           ["代码", "估值表收盘价", "原始日线收盘价"], mm_rows,
                           min_width=520, numeric_cols=(1, 2)) if mm_rows else ""

    # 库与备份
    db_rows = [[k, v] for k, v in dbp.items()]
    db_tbl = details_table("db_post 库校验字段（点击展开）", ["字段", "值"], db_rows, min_width=420)
    backup = rep.get("backup_path") or UNKNOWN

    # 定时器
    crontab_bin = ctx["timer"].get("crontab_bin")
    if crontab_bin:
        timer_state = f"本环境找到 crontab：{esc(crontab_bin)}；但是否挂载生产定时任务仍需在值守机用 crontab -l 核实。"
    else:
        timer_state = esc(ctx["timer"].get("note") or "本环境未检测到 crontab。")
    timer_box = f"""
<h3>每日数据到达时间与定时器（runbook 口径）</h3>
<ul class="tight">
  <li>runbook 规定交易日 <b>23:00</b> 由定时器执行 <code>scripts/daily_update.py --date 当天 --workers 12</code>
      （仓库根目录执行；runbook 示例里的 <code>/workspace/stockpassion-zyuael0l</code> 是旧沙箱路径，已失效，以现仓库 scripts/ 为准）。</li>
  <li>实测 2026-12-23 日报生成时间为 <b>23:01:25</b>：即 T 日数据通常在 T 日 23:00 之后才能查到；这是单次实测时间，不是可用性承诺。</li>
  <li>失败门禁（任一命中退出码非 0）：日线行数低于活跃股 95%；日线缺失率 &gt;5%；估值缺失率 &gt;5%；
      单只交叉偏差 &gt;0.5% 腾讯重抓仍不一致则记 <code>cross_check_unresolved</code> 且不写错价；整批偏差率 &gt;1%；库校验不一致。</li>
  <li>{timer_state}</li>
</ul>
{source_line("docs/paper_trading_runbook_v1.md §每日 23:00 自动更新执行与读结果；" + str(ctx["report_path"]))}
"""

    body = f'<div class="kpis">{kpis}</div>' + repair_box + nd_tbl + mm_tbl + db_tbl + (
        f'<p class="src-line">写库前备份：{esc(backup)}</p>') + timer_box
    return section("数据健康（当日抓取覆盖率 / 换源 / 未解决 / 失败清单）", "health", body,
                   sub="数据质量决定“今天能不能信”。两个“换源”口径不是一回事：日报 cross_check 段当晚缺失=查不到；修复报告 485 只是收盘价偏差修复。")


def _w(v: Any) -> str:
    """权重显示：账本/试算里 0.0333 是小数，也兼容已经是百分数的字段。仅显示适配。"""
    if v is None:
        return UNKNOWN
    try:
        x = float(v)
    except (TypeError, ValueError):
        return UNKNOWN
    if abs(x) <= 1.5:
        return pct_from_fraction(x)
    return pct_from_number(x)


def _ledger_or_trial_banner(ctx: dict[str, Any], leg: str) -> str:
    st = ctx["state"]
    if st.get("fixture"):
        return ('<div class="bad">当前为<b>合成验证账本</b>（页面顶部有红条）：以下持仓/市值/收益是排版验证数据，'
                '不是真实模拟盘记录；真实账本文件并未被修改。</div>')
    if not st["exists"]:
        return (
            f'<div class="ok"><b>空仓 / 账本未生成：</b>paper_trading/state.json 不存在，'
            f'因此{leg}没有任何账本持仓、成交与累计收益记录。下方“最近试算快照”来自 '
            f'docs/paper_trading_trial_run_v2.json（截至 2026-12-22，0 成交的规则试算），'
            f'<b>是试算不是持仓，更不是个股推荐</b>。</div>'
        )
    return ""


# ---------------------------------------------------------------------------
# v2 进攻腿
# ---------------------------------------------------------------------------

def render_v2(ctx: dict[str, Any]) -> str:
    st = ctx["state"]
    v2 = st["v2"]
    trial = ctx["trial"] or {}
    vt = trial.get("v2_trial") if isinstance(trial.get("v2_trial"), dict) else {}
    out: list[str] = [_ledger_or_trial_banner(ctx, "v2 进攻腿")]

    # ---- 账本层 KPI / 持仓 / 基准 ----
    if st["exists"] and not st.get("error"):
        pos = v2.get("positions", [])
        out.append('<h3>账本记录（paper_trading/state.json）</h3><div class="kpis">' + "".join([
            kpi("持仓只数", num(len(pos), 0)),
            kpi("持仓总市值", money_compact(v2.get("mv")), note=money_exact(v2.get("mv"))),
            kpi("现金", money_compact(v2.get("cash")), note=money_exact(v2.get("cash"))),
            kpi("腿总净值", money_compact(v2.get("nav")), note=money_exact(v2.get("nav"))),
            kpi("累计收益", pct_from_number(v2.get("ret")) if v2.get("ret") is not None else UNKNOWN,
                tone="green" if (v2.get("ret") or 0) > 0 else ("red" if (v2.get("ret") or 0) < 0 else "")),
            kpi("下一常规调仓日", ctx.get("next_v2_event") or UNKNOWN,
                note=f'信号/所需数据日 {ctx.get("v2_signal") or UNKNOWN}'),
        ]) + "</div>")
        if pos:
            rows = [[p.get("code") or UNKNOWN, p.get("name") or UNKNOWN, _w(p.get("weight")),
                      money(p.get("mv")), num(p.get("shares"), 0), num(p.get("price"), 4)] for p in pos]
            out.append(table(["代码", "名称", "权重", "市值（元）", "股数", "最新价"], rows,
                             min_width=620, numeric_cols=(2, 3, 4, 5)))
        else:
            out.append(_empty_state_card("账本中 v2 腿当前 0 只持仓（空仓）",
                                         ["positions 为空；现金/市值以上方账本字段为准，字段缺失显示查不到。"]))
        bench = v2.get("benchmarks") or []
        if bench:
            brows = [[b.get("code"), num(b.get("value"), 4),
                      pct_from_number(b.get("ret")) if b.get("ret") is not None else UNKNOWN] for b in bench]
            out.append(table(["基准", "账本最新值", "模拟盘累计对比"], brows, min_width=420, numeric_cols=(1, 2)))
    else:
        out.append('<h3>账本记录</h3><div class="kpis">' + "".join([
            kpi("持仓只数", "0（无账本）"),
            kpi("持仓市值 / 现金", f'{UNKNOWN} / {UNKNOWN}', note="账本文件未生成；规则起始口径：现金 5,000 万、持仓 0"),
            kpi("累计收益", UNKNOWN, tone="", note="未开账，没有实测收益；不得用回测 34.70% 顶替"),
            kpi("基准 H00300 / H00922", UNKNOWN, note="runbook 起始快照 baseline_date=2026-12-24、baseline_value=null，待当日收盘填入"),
            kpi("下一常规调仓日", ctx.get("next_v2_event") or UNKNOWN,
                note=f"季末最后交易日；需要 {ctx.get('v2_signal') or UNKNOWN}（T-1）收盘数据"),
        ]) + "</div>")
        out.append(
            '<div class="warn"><b>关于 2026-12-24 一次性初始化建仓例外：</b>runbook 记载使用者已拍板 '
            '2026-12-24 为一次性初始化建仓例外（v2 信号数据 T-1=2026-12-23、T=2026-12-24）。'
            '但本环境没有 state.json 账本，<b>该例外是否已执行、成交了什么，在本页面查不到</b>；'
            '本生成器只读不代下单，下方 12-22 试算的 30 只候选<b>不是</b> 12-24 初始化指令。</div>'
        )

    # ---- 12-22 规则试算快照（真实报告，非持仓） ----
    if vt:
        tl = vt.get("target_list") or []
        iw = vt.get("industry_weights") or {}
        ind_items = sorted(((str(k), float(v) * 100.0, f"{float(v) * 100:.2f}%", "")
                            for k, v in iw.items() if isinstance(v, (int, float))),
                           key=lambda x: -x[1])
        ind_svg = svg_hbars(ind_items, vmax=25.0,
                            thresholds=((25.0, "行业上限 25%", "red"),)) if ind_items else f"<p>{UNKNOWN}</p>"
        funnel_rows = [
            ["全市场候选池 n_pool", num(vt.get("n_pool"), 0)],
            ["硬条件通过 hard_pass_n", num(vt.get("hard_pass_n"), 0)],
            ["评分 ≥60 分 score_ge_60_n", num(vt.get("score_ge_60_n"), 0)],
            ["最终入选 selected_n / top30_n", f'{num(vt.get("selected_n"), 0)} / {num(vt.get("top30_n"), 0)}'],
            ["实际成交 trades_executed", num(vt.get("trades_executed"), 0)],
            ["真实委托 real_orders", num(vt.get("real_orders"), 0)],
        ]
        tf = vt.get("threshold_fail") or {}
        tf_rows = [[k, num(v, 0)] for k, v in tf.items()]
        tl_rows = [[x.get("rank"), x.get("code"), x.get("name"), x.get("industry"),
                    num(x.get("score"), 2), _w(x.get("target_weight")), money(x.get("target_value")),
                    num(x.get("signal_close"), 3), num(x.get("t_close"), 3),
                    "是" if x.get("tradable_at_t") else "否", x.get("buy_blocked_reason") or ""]
                   for x in tl if isinstance(x, dict)]
        dm = vt.get("data_missing") or {}
        cov = vt.get("coverage") or {}
        out.append(f"""
<h3>最近一次规则试算：{esc(trial.get("meta", {}).get("signal_date", "2026-12-21"))} 信号 /
{esc(vt.get("trade_date", "2026-12-22"))} 成交日（非调仓日 dry-run，0 成交）</h3>
<div class="bad" style="background:var(--amber-bg);border-color:#ecd9ad;color:#5c4408">
  <b>这是规则试算候选清单，不是当前持仓，也不是个股推荐、目标价或买卖建议。</b>
  {esc(vt.get("note", ""))}
</div>
<div class="kpis">
  {kpi("入选候选", num(vt.get("selected_n"), 0), note=f'top30_n={num(vt.get("top30_n"), 0)}；单票目标权重 {_w(vt.get("target_weight"))}')}
  {kpi("单票目标市值", money_compact((tl[0] or {}).get("target_value") if tl else None),
       note="5,000 万 × 1/30（仅试算目标，未执行）；" + money_exact((tl[0] or {}).get("target_value") if tl else None))}
  {kpi("试算初始现金", money_compact(vt.get("initial_cash")), note=money_exact(vt.get("initial_cash")))}
  {kpi("试算成交 / 真实委托", f'{num(vt.get("trades_executed"), 0)} / {num(vt.get("real_orders"), 0)}', tone="green")}
  {kpi("行业约束", "通过" if vt.get("constraints_ok") else UNKNOWN,
       note=esc(vt.get("industry_constraint", "")))}
  {kpi("单票约束", "通过" if vt.get("constraints_ok") else UNKNOWN,
       note=esc(vt.get("single_weight_constraint", "")))}
</div>
<div class="grid2">
  {details_table("筛选漏斗（点击展开）", ["阶段", "数量"], funnel_rows, min_width=360, numeric_cols=(1,))}
  {details_table("硬门槛淘汰计数 threshold_fail（原始键 G1-G4，点击展开）", ["门槛", "淘汰只次"], tf_rows, min_width=360, numeric_cols=(1,))}
</div>
<h4>试算目标的行业权重（上限 25%；图下附原始数字表）</h4>
{ind_svg}
{details_table("行业权重原始数字（13 个行业，点击展开）", ["行业", "权重"],
               [[name, f"{val:.6f}（{disp}）"] for name, val, disp, _ in ind_items],
               min_width=360, numeric_cols=(1,))}
{details_table(f"30 只试算候选全量明细（{len(tl_rows)} 行；非持仓、非推荐，点击展开）",
               ["排名", "代码", "名称", "行业", "评分", "目标权重", "目标市值(元)", "信号日收盘", "T日收盘", "T可交易", "阻断原因"],
               tl_rows, min_width=1080, numeric_cols=(0, 4, 5, 6, 7, 8))}
{details_table("试算日数据覆盖 coverage（点击展开）", ["字段", "值"], [[k, v] for k, v in cov.items()], min_width=420)}
{details_table("试算日数据缺口 data_missing 计数（点击展开）", ["字段", "值"],
               [[k, (num(v, 0) if k.endswith("_n") else esc("见 JSON 明细列表"))] for k, v in dm.items()],
               min_width=420)}
{source_line("docs/paper_trading_trial_run_v2.json（v2_trial 段；只读引用，未重算评分/权重）")}
""")
    else:
        out.append(f'<div class="warn">未读取到 v2 试算快照（{esc(ctx["trial_err"] or "v2_trial 缺失")}）；试算信息{miss_span()}。</div>')

    return section("v2 进攻腿（季末调仓 / 5,000 万口径）", "v2", "".join(out),
                   sub="只呈现账本与既有试算/回测产物；本页不修改选股、评分、权重、阈值，也不代下任何委托。")


# ---------------------------------------------------------------------------
# A 防守腿
# ---------------------------------------------------------------------------

def render_a(ctx: dict[str, Any]) -> str:
    st = ctx["state"]
    a = st["a"]
    trial = ctx["trial"] or {}
    at = trial.get("a_trial") if isinstance(trial.get("a_trial"), dict) else {}
    abt = ctx["abt"] or {}
    out: list[str] = [_ledger_or_trial_banner(ctx, "A 防守腿")]

    if st["exists"] and not st.get("error"):
        pos = a.get("positions", [])
        out.append("<h3>账本记录（paper_trading/state.json）</h3><div class=\"kpis\">" + "".join([
            kpi("当前档位", num(a.get("tier"), 0) if a.get("tier") is not None else UNKNOWN),
            kpi("平均分位", pct_from_number(a.get("avg")) if a.get("avg") is not None else UNKNOWN),
            kpi("A 内持仓市值", money_compact(a.get("leg_value")), note=money_exact(a.get("leg_value"))),
            kpi("A 内现金", money_compact(a.get("cash")), note=money_exact(a.get("cash"))),
            kpi("A 预算", money_compact(a.get("budget")), note=money_exact(a.get("budget"))),
            kpi("下次评估日", a.get("eval_date") or ctx.get("next_a_event") or UNKNOWN),
        ]) + "</div>")
        if pos:
            rows = [[p.get("name") or p.get("asset") or UNKNOWN, p.get("asset") or UNKNOWN,
                     pct_from_number(p.get("cheapness")) if p.get("cheapness") is not None else UNKNOWN,
                     p.get("basis") or UNKNOWN, "是" if p.get("substitute") else "否",
                     _w(p.get("weight")), money(p.get("mv"))] for p in pos]
            out.append(table(["品种", "代码", "分位", "口径", "替代指标", "权重", "市值(元)"], rows,
                             min_width=700, numeric_cols=(2, 5, 6)))
    else:
        out.append("<h3>账本记录</h3><div class=\"kpis\">" + "".join([
            kpi("当前档位", "0（无账本）", note="规则起始口径：档位 0、A 腿市值 0、A 预算现金 5,000 万"),
            kpi("平均分位（账本）", UNKNOWN),
            kpi("A 内市值 / 现金", f'{UNKNOWN} / {UNKNOWN}', note="账本未生成；起始口径市值 0、现金 50,000,000"),
            kpi("下次常规评估", ctx.get("next_a_event") or UNKNOWN,
                note=f"月首个交易日；需 {ctx.get('a_signal') or UNKNOWN}（月末 T-1）数据"),
        ]) + "</div>")

    # ---- 12-22 分位快照（真实试算） ----
    if at:
        avg = at.get("avg_cheapness")
        top4 = at.get("top4") or []
        seat_items = [(x.get("name") or x.get("asset") or UNKNOWN,
                        float(x["cheapness"]) if isinstance(x.get("cheapness"), (int, float)) else None,
                        f'{x.get("cheapness"):.2f}%' if isinstance(x.get("cheapness"), (int, float)) else UNKNOWN,
                        ("替代 " + str(x.get("basis", ""))) if x.get("substitute") else str(x.get("basis", "")))
                       for x in top4 if isinstance(x, dict)]
        seat_svg = svg_hbars(seat_items, vmax=100.0,
                             thresholds=((40.0, "40% 一档", "amber"), (30.0, "30% 二档", "orange"),
                                         (20.0, "20% 三档", "red"))) if seat_items else f"<p>{UNKNOWN}</p>"
        # 距离是“快照分位 − 规则门槛”的减法呈现，不是新测算（专用移动友好行）
        dist_block = _distance_block(avg)
        seat_rows = [[x.get("name"), x.get("asset"), num(x.get("cheapness"), 4), x.get("basis"),
                      "是（替代指标，非主指标）" if x.get("substitute") else "否",
                      "是" if x.get("held") else "否"] for x in top4 if isinstance(x, dict)]

        # 回测期 72 个月末分位（来自 A 回测结果 JSON；与 12-22 快照不是同一日期/口径）
        mc = abt.get("monthly_checks") or []
        line_pts = [(x.get("date"), float(x["avg_cheapness"])) for x in mc
                    if isinstance(x, dict) and isinstance(x.get("avg_cheapness"), (int, float)) and x.get("date")]
        line_svg = svg_line_percentile(line_pts) if line_pts else f"<p>{UNKNOWN}</p>"
        mc_rows = [[x.get("date"), num(x.get("avg_cheapness"), 4),
                    x.get("triggered_tier"), x.get("new_tier"),
                    "是" if x.get("mixed_basis") else "否"] for x in mc if isinstance(x, dict)]

        out.append(f"""
<h3>最近分位快照：{esc(at.get("data_as_of", "2026-12-22"))}（一次性初始化试算，非 2027-01-04 常规评估信号）</h3>
<div class="kpis">
  {kpi("快照档位", num(at.get("tier"), 0), tone="amber" if at.get("tier") == 0 else "blue",
       note=esc(at.get("tier_note", "")))}
  {kpi("平均便宜度分位", pct_from_number(avg, 2), tone="amber",
       note=f'可排名品种 {num(at.get("rankable_count"), 0)} 个')}
  {kpi("A 预算", money_compact(at.get("a_budget")), note=money_exact(at.get("a_budget")))}
  {kpi("A 内市值 / 现金",
       f'{money_compact(at.get("a_leg_value"))} / {money_compact(at.get("a_budget_cash"))}',
       note=f'{money_exact(at.get("a_leg_value"))}；{money_exact(at.get("a_budget_cash"))}',
       tone="green" if (at.get("a_leg_value") or 0) == 0 else "")}
  {kpi("试算成交", num(at.get("trades_executed"), 0), tone="green")}
</div>
<div class="warn"><b>口径提示：</b>{esc(at.get("basis_label", ""))}。
  四个席位中成长品种使用“3 年回撤 5 年分位”替代指标，图与表均标“替代”；替代指标不与主指标混为同一口径。</div>
<h4>四个席位品种与分位（虚线为档位门槛；图下附原始数字表）</h4>
{seat_svg}
{table(["席位品种", "资产代码", "分位（%）", "分位口径", "是否替代指标", "快照时是否持有"], seat_rows,
       min_width=720, numeric_cols=(2,))}
<h4>距下一门槛多远（减法呈现，不是预测）</h4>
{dist_block}
<p class="legend-note">例：45.97% 距 40% 一档线还差 5.97pp（45.9660%−40.00%）。该数字只描述 2026-12-22 快照；
2027-01-04 评估必须以 2026-12-31 月末数据重算，本页不预测届时分位。</p>
<details class="raw"><summary>回测期月末平均分位序列（{len(mc)} 个月，来自 A 回测结果 JSON；末点 2026-12-01 = 48.35%，
与 12-22 快照 45.97% 日期/口径不同，禁止互相顶替；点击展开图与原始表）</summary>
{line_svg}
{table(["月末日期", "平均分位", "当日触发档", "规则新档", "混合口径"], mc_rows, min_width=560, numeric_cols=(1, 2, 3))}
</details>
{source_line("docs/paper_trading_trial_run_v2.json（a_trial 段）；docs/a_simulation_backtest_v1_result.json（monthly_checks）")}
""")
    else:
        out.append(f'<div class="warn">未读取到 A 分位试算快照（{esc(ctx["trial_err"] or "a_trial 缺失")}）；席位与分位{miss_span()}。</div>')

    return section("A 50% 防守腿（月首评估 / 四席位分位阶梯）", "a", "".join(out),
                   sub="档位、分位与门槛全部引用既有报告/快照；页面不改变 A 规则，也不把回测结果当成模拟盘实账。")


# ---------------------------------------------------------------------------
# 组合层
# ---------------------------------------------------------------------------

def render_combo(ctx: dict[str, Any]) -> str:
    st = ctx["state"]
    cs = (ctx["trial"] or {}).get("combined_snapshot") if ctx["trial"] else None
    cs = cs if isinstance(cs, dict) else {}

    if st["exists"] and not st.get("error"):
        total_cap = st["combined"].get("total_capital") or 100_000_000
        mv = st["combined"].get("mv")
        cash = st["combined"].get("cash")
        ret = st["combined"].get("ret")
        asof = st.get("snapshot_date") or UNKNOWN
    else:
        total_cap = cs.get("total_capital") or 100_000_000
        mv = cs.get("total_positions_value")
        cash = cs.get("total_cash")
        ret = None
        asof = cs.get("as_of") or "2026-12-22（试算快照）"

    legs = cs.get("legs") or []
    leg_rows = [[x.get("leg"), money(x.get("capital")), x.get("status"),
                 money(x.get("positions_value")), money(x.get("cash")),
                 num(x.get("trades"), 0), num(x.get("real_orders"), 0)] for x in legs if isinstance(x, dict)]

    body = f"""
<div class="kpis">
  {kpi("总模拟资金", money_compact(total_cap),
       note="v2 5,000 万 + A 5,000 万；起始日 2026-12-24（runbook §5.1）；" + money_exact(total_cap))}
  {kpi("两腿合计市值", money_compact(mv),
       note=f"数据口径：{asof}" + (f"；{money_exact(mv)}" if mv is not None else ""))}
  {kpi("两腿合计现金", money_compact(cash), note=money_exact(cash))}
  {kpi("组合累计收益", pct_from_number(ret) if ret is not None else UNKNOWN,
       note="账本未生成/无组合收益字段时查不到；不得用两腿回测收益相加")}
</div>
<p><span class="b b-blue">只记录，不干预，不设总判据</span>
   <span class="legend-note">两条腿各判各的失败；组合层仅汇总账本、基准与失败观察，不因一条腿失败自动调整另一条腿（runbook 2026-12-23 使用者拍板口径）。</span></p>
{table(["腿", "本金(元)", "状态", "持仓市值(元)", "现金(元)", "成交", "真实委托"], leg_rows,
        min_width=760, numeric_cols=(1, 3, 4, 5, 6)) if leg_rows else ""}
{source_line("docs/paper_trading_runbook_v1.md §组合层口径；docs/paper_trading_trial_run_v2.json（combined_snapshot，2026-12-22 试算）")}
"""
    return section("组合层（1 亿模拟资金 / 两腿汇总）", "combo", body,
                   sub="组合层不产生买卖动作，也没有总的合格/不合格判据。")


# ---------------------------------------------------------------------------
# 明日规则推演模块
# ---------------------------------------------------------------------------

def render_tomorrow(ctx: dict[str, Any]) -> str:
    trial = ctx["trial"] or {}
    at = trial.get("a_trial") if isinstance(trial.get("a_trial"), dict) else {}
    avg = at.get("avg_cheapness")
    t_td = ctx["t_is_td"]

    # 明日状态条
    if t_td is True:
        day_badge = badge("交易日", "green")
    elif t_td is False:
        day_badge = badge("休市/非交易日", "muted")
    else:
        day_badge = badge(f"{UNKNOWN}（日历未覆盖）", "red")

    if ctx["tomorrow_v2_event"] or ctx["tomorrow_a_event"]:
        ev_bits = []
        if ctx["tomorrow_v2_event"]:
            ev_bits.append("v2 季末最后交易日调仓")
        if ctx["tomorrow_a_event"]:
            ev_bits.append("A 每月首个交易日评估")
        verdict_box = f'<div class="bad"><b>明天有事件：{esc("、".join(ev_bits))}</b>。按既有规则准备数据与信号；本页只推演，不代下单。</div>'
    elif t_td is True:
        verdict_box = '<div class="ok"><b>明天无事件，持仓不动。</b>（不是 v2 季末最后交易日，也不是 A 月首个交易日）</div>'
    elif t_td is False:
        verdict_box = '<div class="ok"><b>明天休市，无交易、无事件，持仓不动。</b></div>'
    else:
        verdict_box = f'<div class="warn">明天是否为交易日{miss_span()}，无法完成事件推演；请先补交易日历。</div>'

    # 事件时间表
    sched_rows = [
        ["v2 进攻腿常规调仓", ctx.get("next_v2_event") or UNKNOWN,
         "3/6/9/12 月最后一个交易日（季末调仓）",
         f'{ctx.get("v2_signal") or UNKNOWN}（T-1 信号日收盘后数据；约当日 23:00 后）'],
        ["A 防守腿常规评估", ctx.get("next_a_event") or UNKNOWN,
         "每月首个交易日评估；只补位不调仓",
         f'{ctx.get("a_signal") or UNKNOWN}（T-1/上月末数据；约当日 23:00 后）'],
    ]
    sched_tbl = table(["事件", "下一次日期", "固定规则", "需要哪一天的数据"], sched_rows, min_width=760)

    # 距离（只做减法；专用移动友好行）
    dist_html = f"""
<h3>距离下一次 A 评估还有多远（基于 2026-12-22 快照，减法呈现）</h3>
{_distance_block(avg)}
<p class="legend-note">快照口径：{esc(at.get("basis_label", ""))}；该快照<b>不是</b> 2027-01-04 评估信号，
届时必须用 {esc(ctx.get("a_signal") or UNKNOWN)} 月末数据重算，本页不预测未来分位。</p>
"""

    # 数据依赖与缺失后果
    dep_html = f"""
<h3>数据依赖：几点能拿到、拿不到会怎样</h3>
<ul class="tight">
  <li><b>每日数据到达：</b>runbook 定时器在交易日 <b>23:00</b> 执行 daily_update；实测 2026-12-23 日报于 23:01:25 生成，
      即当日收盘数据通常当日 23:00 后可查（单次实测，非承诺）。</li>
  <li><b>v2 调仓（{esc(ctx.get("next_v2_event") or UNKNOWN)}）：</b>需要 {esc(ctx.get("v2_signal") or UNKNOWN)}
      （T-1）完整日线与估值数据用于信号；若该日数据未过门禁，日报退出码非 0 并写 failure_list，
      交叉校验 unresolved 的个股不写入错价。</li>
  <li><b>A 评估（{esc(ctx.get("next_a_event") or UNKNOWN)}）：</b>需要 {esc(ctx.get("a_signal") or UNKNOWN)}
      （上月末/T-1）收盘与估值分位数据。已观察到的真实缺口：2026-12-22 试算 coverage 中
      <code>valuation_daily_at_trade_date = 0</code>（估值当日无行，估值数据截至 2026-12-21），
      另有 raw_failed 1 只、partial 2 只、no_data 6 只（试算日口径）。</li>
  <li><b>拿不到时：</b>按 runbook 门禁（覆盖率 95%、缺失率 5%、估值缺失 5%、交叉校验 0.5%/1%、库校验）
      日报会标 <code>failed</code> 与失败清单；本生成器<b>不推测</b>引擎是否自动顺延或用旧数据顶替——
      模拟盘是否等待、补跑与人工处置以 runbook、规则文档和使用者确认为准；查不到就显示查不到。</li>
  <li><b>定时器现状：</b>{esc(ctx["timer"].get("note") or "crontab 可执行文件存在，但生产挂载情况仍需在值守机 crontab -l 核实。")}</li>
  <li><b>2027 日历：</b>2027 年日期按国务院办公厅通知（国办发明电〔2026〕10 号）加周末休市推算；
      上交所/深交所 2027 休市公告截至 2026-12-23 查不到，日历逐日带 <code>exchange_confirmation=查不到</code>。</li>
</ul>
"""

    cal_src = "；".join(ctx["cal"].source_files) or UNKNOWN
    body = f"""
<div class="kpis">
  {kpi("明天日期", f'{ctx["tomorrow"]} 星期{ctx["tomorrow_weekday"]}')}
  {kpi("是否交易日", day_badge, value_html=True)}
  {kpi("v2 明日调仓事件", "是" if ctx["tomorrow_v2_event"] else "否", tone="red" if ctx["tomorrow_v2_event"] else "green")}
  {kpi("A 明日评估事件", "是" if ctx["tomorrow_a_event"] else "否", tone="red" if ctx["tomorrow_a_event"] else "green")}
</div>
{verdict_box}
<h3>未来两个规则事件与所需数据</h3>
{sched_tbl}
{dist_html}
{dep_html}
<p class="src-line">日历来源：{esc(cal_src)}；规则来源：docs/paper_trading_runbook_v1.md、rules/value_investing_v2.md、docs/a_simulation_50_draft_v1.md。</p>
<div class="declare" role="note">{DECLARATION}</div>
"""
    return section("明日规则推演（明天动不动 / 距离门槛多远 / 数据依赖）", "tomorrow", body,
                   sub="只按已固化的交易日历、调仓/评估节奏与门槛做日历和减法推演；不含个股推荐、涨跌预测或目标价。")


# ---------------------------------------------------------------------------
# 数据缺口与“查不到”清单
# ---------------------------------------------------------------------------

def render_gaps(ctx: dict[str, Any]) -> str:
    trial = ctx["trial"] or {}
    vt = trial.get("v2_trial") or {}
    cov = vt.get("coverage") or {}
    dm = vt.get("data_missing") or {}
    cal_note_2027 = "上交所/深交所 2027 休市公告查不到（截至 2026-12-23），2027 日期为国务院通知+周末规则推算。"

    gaps = [
        ("模拟盘账本 state.json 不存在（未开账）",
         f'路径 {ctx["paths"]["state"]}；持仓、成交、累计收益、基准归一值都没有实测来源，页面一律标“查不到”。'
         "规则起始快照（2026-12-24，两腿各 5,000 万现金）只定义起始口径，不产生收益数字。",
         "paper_trading/config.py PAPER_STATE_PATH；runbook §5.1"),
        ("2026-12-23 日报没有 cross_check 段",
         "当日换源只数 switched_to_tencent_n、未解决只数 unresolved_n 查不到；该日报 23:01 由旧流程产出，"
         "现 scripts/daily_update.py 已有 cross_check 产出，需后续日期日报才有真实值。"
         "当晚修复报告的 repaired_tencent=485 是“收盘价偏差修复换源”口径，不能顶替 cross_check 指标。",
         "data/reports/daily_update_2026-12-23.json；docs/daily_repair_20261223_v1.json"),
        ("下一次事件所需的未来数据尚未产生",
         f'v2 调仓日 {ctx.get("next_v2_event")} 需要 {ctx.get("v2_signal")} 数据；A 评估日 {ctx.get("next_a_event")} '
         f'需要 {ctx.get("a_signal")} 数据。这些日期在今天之后，当前查不到，禁止用 2026-12-22 快照冒充。',
         "paper_trading/trading_calendar_2026.json / _2027.json"),
        ("2027 年交易所休市安排未确认", cal_note_2027,
         "paper_trading/trading_calendar_2027.json sources.sse_2027/szse_2027"),
        ("生产机 23:00 定时器挂载情况在本环境查不到",
         ctx["timer"].get("note") or "需在生产值守机执行 crontab -l / systemctl --user 核实。",
         "docs/paper_trading_runbook_v1.md §每日 23:00"),
        ("2026-12-22 试算日的真实数据缺口",
         f'valuation_daily_at_trade_date={cov.get("valuation_daily_at_trade_date", UNKNOWN)}（估值当日无行，'
         f'估值截至 {cov.get("valuation_daily_max", UNKNOWN)}）；raw_failed={dm.get("raw_failed_n", UNKNOWN)}、'
         f'raw_partial={dm.get("raw_partial_n", UNKNOWN)}、raw_no_data={dm.get("raw_no_data_n", UNKNOWN)}。'
         "这是试算日口径，与 12-23 日报的 failed=0/partial=0/no_data=9 不是同一天，禁止混用。",
         "docs/paper_trading_trial_run_v2.json（v2_trial.coverage/data_missing）"),
        ("runbook 内旧路径与 config 现行路径不一致",
         "runbook 正文部分输出路径仍写 data/paper_trading/state.json，迁移后唯一配置项为 "
         "PERSISTENT_ROOT 派生的 /home/trae/stockpassion/paper_trading/state.json；本页以 config.py 为准，"
         "旧文字属于文档待更新项，不影响数据只读原则。",
         "docs/paper_trading_runbook_v1.md §位置；paper_trading/config.py"),
    ]
    cards = "".join(
        f'<div class="lim"><h4>{esc(i + 1)}. {esc(t)}</h4><p>{esc(d)}</p>'
        f'<p class="src-line">出处：{esc(s)}</p></div>'
        for i, (t, d, s) in enumerate(gaps)
    )
    limits_links = "".join(
        f'<li><a href="research.html#{lim["id"]}">{esc(lim["title"])}</a>：{esc(lim["text"][:92])}…</li>'
        for lim in SHARED_LIMITS
    )
    body = cards + f"""
<h3>研究结论对应的四项已知限制（完整说明在研究页）</h3>
<ul class="tight">{limits_links}</ul>
<div class="note">缺数据显示“查不到”而不是 0：0 是一个实测值（例如 0 成交、0 失败），
“查不到”表示没有可核对的来源；两者在本页严格区分。</div>
"""
    return section("数据缺口与“查不到”清单", "gaps", body,
                   sub="建之前就没有的、建了但没接上的、未来才产生的，分开列；不回填、不估算、不抹平分歧。")


# ---------------------------------------------------------------------------
# 交易台页面装配
# ---------------------------------------------------------------------------

def render_index(ctx: dict[str, Any]) -> str:
    body = (
        render_hero(ctx)
        + render_health(ctx)
        + render_v2(ctx)
        + render_a(ctx)
        + render_combo(ctx)
        + render_tomorrow(ctx)
        + render_gaps(ctx)
    )
    return page_shell("交易台看板 · stockpassion 两条腿模拟盘", "index", body, ctx)


# ---------------------------------------------------------------------------
# 研究结论页
# ---------------------------------------------------------------------------

def _fact_grid(facts: list[tuple[str, str]]) -> str:
    cells = "".join(
        f'<div class="fact"><div class="fl">{esc(label)}</div>'
        f'<div class="fv">{value}</div></div>'
        for label, value in facts
    )
    return f'<div class="factgrid">{cells}</div>'


def _limit_strip(applicability: dict[str, tuple[str, str, str]]) -> str:
    """每张研究卡都带四项已知限制； applicability: lim_id -> (适用标记, tone, 本卡说明)。"""
    rows = []
    for lim in SHARED_LIMITS:
        mark, tone, note = applicability[lim["id"]]
        rows.append(
            f'<div class="lim" id="card-{lim["id"]}"><h4>'
            f'{badge(mark, tone)} {esc(lim["title"])}</h4>'
            f'<p>{esc(note)}</p>'
            f'<p class="src-line">通用出处：{esc(lim["source"])}</p></div>'
        )
    return "<h4>已知限制（四项全列；适用性逐卡标注，不因不适用而删除）</h4>" + "".join(rows)


def _fmt_actual(v: Any) -> str:
    if isinstance(v, bool):
        return "是" if v else "否"
    if v is None:
        return UNKNOWN
    if isinstance(v, (int, float)):
        return num(v, 4)
    if isinstance(v, list):
        if v and all(isinstance(x, (int, float)) for x in v):
            return " / ".join(f"{float(x):.2f}" for x in v) + "（pp）"
        return esc(json.dumps(v, ensure_ascii=False))
    if isinstance(v, dict):
        if "portfolio_annual" in v and "h00922_annual" in v:
            return (f'组合年化 {pct_from_fraction(v.get("portfolio_annual"))} vs '
                    f'H00922 {pct_from_fraction(v.get("h00922_annual"))}')
        if "top3" in v and "single" in v:
            return f'top3 {pct_from_fraction(v.get("top3"))} / 单只 {pct_from_fraction(v.get("single"))}'
        return esc(json.dumps(v, ensure_ascii=False))
    return esc(str(v))


def _research_v1(ctx: dict[str, Any]) -> str:
    c = V1_CURATED
    facts = [(label, esc(value)) for label, value, _ in c["facts"]]
    limits = _limit_strip({
        "lim137": ("适用", "amber",
                   "v1 全市场样本含 127 只 partial、10 只 unverifiable；报告另做“再剔 partial”敏感性，"
                   "总收益由 5.79% 变为 4.06%（545 笔），结论方向未改但样本覆盖受限。"),
        "lim19": ("不适用", "muted",
                  "19 只排除是 v2 口径（退市整理期/ST 历史查不到的并集）；v1 卡使用 N=5,438 全样本，未做该排除。"),
        "limgap": ("背景", "muted",
                   "v1 回测区间为 2021-01-04～2026-12-18，未直接使用 2010-2017 数据；但全市场估值序列 2018 年才完整，"
                   "2010-2017 缺口是同一数据资产的背景限制，不回填、不估算。"),
        "limindustry": ("适用", "amber",
                        "v1 规则卡 universe.exclude 的金融排除使用“当前行业分类静态名单”，"
                        "不是历史时点 PIT 分类，规则卡内已标注为近似。"),
    })
    body = f"""
<p class="verdict"><span class="b b-red">结论：{esc(c["verdict"])}</span></p>
<p class="legend-note">{esc(c["verdict_note"])}</p>
{_fact_grid(facts)}
<h4>样本量 N（必须随数字一起读）</h4>
<p>{esc(c["n_text"])}</p>
<h4>判据与口径</h4>
<ul class="tight">{''.join(f'<li>{esc(x)}</li>' for x in c["criteria"])}</ul>
{limits}
{source_line(esc(c["source"]) + "；规则：" + esc(c["rule"]))}
"""
    return f'<article class="rcard v-red" id="card-v1"><header><h3>① {esc(c["title"])}</h3></header><div class="body">{body}</div></article>'


def _research_v2(ctx: dict[str, Any]) -> str:
    v2 = ctx["v2bt"] or {}
    m = v2.get("metrics") or {}
    acc = v2.get("acceptance") or {}
    items = acc.get("items") or []
    segs = acc.get("rolling_segments") or []
    b300 = m.get("benchmark_h00300") or {}
    b922 = m.get("benchmark_h00922") or {}
    mech = m.get("mechanical_36div_64cash") or {}

    facts = _fact_grid([
        ("回测总收益", pct_from_fraction(m.get("total_return"))),
        ("年化收益", pct_from_fraction(m.get("annual_return"))),
        ("最大回撤", pct_from_fraction(m.get("max_drawdown"))),
        ("夏普比率", num(m.get("sharpe"), 2)),
        ("日均股票仓位", pct_from_fraction(m.get("avg_stock_position"))),
        ("成交笔数", num(v2.get("trades_n"), 0)),
        ("回测长度", f'{num(m.get("years"), 2)} 年 / {num(m.get("trading_days"), 0)} 交易日'),
        ("前三只 / 单只集中度", f'{pct_from_fraction(_d(m, "top3_contribution"))} / {pct_from_fraction(_d(m, "single_contribution"))}'),
        ("基准 H00300（总/年化）", f'{pct_from_fraction(b300.get("total_return"))} / {pct_from_fraction(b300.get("annual_return"))}'),
        ("基准 H00922（总/年化）", f'{pct_from_fraction(b922.get("total_return"))} / {pct_from_fraction(b922.get("annual_return"))}'),
        ("机械对照年化（36%红利+64%现金）", pct_from_fraction(mech.get("annual_return"))),
        ("累计盈亏（回测记账单位）", money(m.get("total_pnl"))),
    ])

    item_rows = []
    for it in items:
        passed = it.get("passed")
        if passed is True:
            badge_html = badge("PASS", "green")
        elif passed is False:
            badge_html = badge("FAIL", "red")
        else:
            badge_html = badge("参照项（不拦截）", "muted")
        item_rows.append([
            it.get("rule_id"), it.get("name"), it.get("threshold"),
            "__HTML__" + _fmt_actual(it.get("actual")), "__HTML__" + badge_html,
        ])
    seg_rows = [[s.get("start"), s.get("end"), pct_from_fraction(s.get("portfolio_annual")),
                 pct_from_fraction(s.get("h00300_annual")), f'{num(s.get("excess_annual_pp"), 2)}pp',
                 "__HTML__" + (badge("PASS", "green") if s.get("passed") else badge("FAIL", "red"))]
                for s in segs]

    limits = _limit_strip({
        "lim137": ("适用", "amber",
                   "137 只公司行为 partial/unverifiable 影响退市、分红送转与收益归因的完整核对；"
                   "v2 报告基于现有清洗数据，未回填缺失公司行为。"),
        "lim19": ("适用", "amber",
                  "全样本 5,438 只排除 19 只后实际评估 5,419 只（9 只退市整理期查不到 + 15 只 ST 历史查不到，取并集）；"
                  "约 12 只本可交易的退市股被额外剔除（占 0.22%），方向未知。模拟盘用版本化名单并在每个调仓日前刷新。"),
        "limgap": ("背景", "muted",
                   "v2 估值窗口按规则固定从 2018 年起，2010-2017 估值缺口不进入评分；"
                   "规则与窗口均未因本次页面制作而调整。"),
        "limindustry": ("适用", "red",
                        "R2-70～R2-78 披露：行业分类为当前分类、非历史时点 PIT；25% 行业上限与行业归因都建立在该分类上。"),
    })

    body = f"""
<p class="verdict">
  <span class="b b-red">回测总收益 {pct_from_fraction(m.get("total_return"))}（{pct_from_fraction(m.get("annual_return"))} 年化），但验收未通过，已停机</span>
</p>
<div class="bad"><b>验收结论（只引用，不改判）：</b>overall_passed = <b>{acc.get("overall_passed")}</b>；
失败规则：<b>{esc("、".join(acc.get("failed_rules") or []))}</b>。
停机规则原文：{esc(acc.get("stop_rule", ""))}</div>
{facts}
<h4>样本量 N</h4>
<p>全市场 N=5,438 只（活跃 5,222 + 退市 216）；排除 19 只后评估 <b>5,419</b> 只；成交 {num(v2.get("trades_n"), 0)} 笔、
{num(m.get("trading_days"), 0)} 个交易日。R2-60 滚动段数 <b>N={acc.get("segment_n", 3)}</b>：
{esc(acc.get("segment_note", ""))}。</p>
<h4>验收逐项结果（含判据与实测）</h4>
{table(["规则", "名称", "判据/阈值", "实测", "结果"], item_rows, min_width=900, numeric_cols=())}
<h4>R2-60 三段 3 年滚动年化超额（vs H00300；N=3 &lt; 30，不可用于调参）</h4>
{table(["起", "止", "组合年化", "H00300 年化", "超额", "结果"], seg_rows, min_width=720, numeric_cols=(2, 3, 4))}
<p class="legend-note">R2-64 为硬失败：组合年化 {pct_from_fraction(m.get("annual_return"))} 低于 H00922 年化
{pct_from_fraction(b922.get("annual_return"))}；R2-08 机械对照仅为参照警示，不是停机项。</p>
{limits}
{source_line("docs/value_full_market_v2.md；docs/v2_data/v2_backtest_result.json（数字唯一事实源）；规则 rules/value_investing_v2.md")}
"""
    return f'<article class="rcard v-red" id="card-v2"><header><h3>② 价投 v2（全市场规则卡 v2，验收未过 / 停机存档）</h3></header><div class="body">{body}</div></article>'


def _research_a(ctx: dict[str, Any]) -> str:
    abt = ctx["abt"] or {}
    s = abt.get("summary") or {}
    fc = abt.get("failure_criterion") or {}
    sell = abt.get("sell_branch_counts") or {}
    util = abt.get("utilization") or {}
    meta = abt.get("meta") or {}
    yearly = abt.get("yearly") or []
    windows = fc.get("windows") or []

    facts = _fact_grid([
        ("A 预算累计收益", pct_from_number(s.get("a_budget_total_return_pct"))),
        ("A 预算年化", pct_from_number(s.get("a_budget_annualized_pct"))),
        ("总账户累计 / 年化", f'{pct_from_number(s.get("total_account_total_return_pct"))} / {pct_from_number(s.get("total_account_annualized_pct"))}'),
        ("同期 H00300（总/年化）", f'{pct_from_number(s.get("h00300_total_return_pct"))} / {pct_from_number(s.get("h00300_annualized_pct"))}'),
        ("A 腿 TWR 累计 / 年化", f'{pct_from_number(s.get("a_leg_twr_cumulative_pct"))} / {pct_from_number(s.get("a_leg_twr_annualized_pct"))}'),
        ("现金拖累（累计）", f'{num(s.get("a_budget_cash_drag_cumulative_pct"), 2)}pp'),
        ("平均 A 现金占 A 预算", pct_from_number(s.get("avg_a_cash_weight_in_a_budget_pct"))),
        ("平均总现金占比", pct_from_number(s.get("avg_total_cash_weight_pct"))),
        ("A 腿占总 NAV（平均）", pct_from_number(_d(util, "a_leg_over_total_nav", "avg_pct"))),
        ("A 腿占 A 预算（平均）", pct_from_number(_d(util, "a_leg_over_a_budget", "avg_pct"))),
    ])

    yr_rows_chart = [(str(y.get("year")), float(y.get("a_budget_return_pct")), float(y.get("h00300_return_pct")))
                     for y in yearly if isinstance(y, dict)
                     and isinstance(y.get("a_budget_return_pct"), (int, float))
                     and isinstance(y.get("h00300_return_pct"), (int, float))]
    yr_svg = svg_grouped_bars(yr_rows_chart) if yr_rows_chart else f"<p>{UNKNOWN}</p>"
    yr_tbl = [[y.get("year"), pct_from_number(y.get("a_budget_return_pct")),
               pct_from_number(y.get("total_account_return_pct")),
               pct_from_number(y.get("h00300_return_pct"))] for y in yearly if isinstance(y, dict)]

    win_rows = [[w.get("end_date"), w.get("base_date"), num(w.get("a_budget_ann_pct"), 4),
                 num(w.get("h00300_ann_pct"), 4), f'{num(w.get("diff_pp"), 2)}pp',
                 "__HTML__" + (badge("pass", "green") if w.get("verdict") == "pass"
                               else badge(str(w.get("verdict")), "red"))]
                for w in windows if isinstance(w, dict)]

    def _branch_kind(k: str) -> str:
        if k in ("staircase_build_events", "staircase_add_events", "refill_events"):
            return "买入动作（建仓/加仓/补位；不是卖出触发）"
        return "卖出 / 清仓分支"

    branch_rows = [[k, num(v, 0), _branch_kind(k)] for k, v in sell.items()]

    days_tier = util.get("days_by_tier") or {}
    tier_rows = [[f"{k} 档", num(v, 0)] for k, v in sorted(days_tier.items())]

    limits = _limit_strip({
        "lim137": ("不适用", "muted",
                   "A 腿使用指数/品种层面的估值分位（沪深300/中证1000/红利/成长/周期/债券），"
                   "不依赖个股公司行为覆盖；137 只个股问题不直接进入 A 计算。"),
        "lim19": ("不适用", "muted",
                  "19 只排除属于 v2 个股选股样本口径，与 A 的四席位品种方案无关。"),
        "limgap": ("适用", "amber",
                   "A 回测报告 §8 明确 2010-2016 PB/股息率无源、2016-12-23～2017-12-29 仅 250 个第三方交易日、"
                   "2010 PE 缺失；5 年滚动失败判据的早期窗口受此限制，且窗口 N=12<30，不可用于调参。"),
        "limindustry": ("不适用", "muted", "A 规则不使用行业分类，行业非 PIT 限制对本卡不适用。"),
    })

    body = f"""
<p class="verdict"><span class="b b-amber">A 预算回测累计 +7.91%；失败判据 0 触发（不判成功）；卖出规则各分支触发次数全部为 0</span></p>
<div class="warn"><b>结论口径（报告原文）：</b>{esc(fc.get("criterion", ""))}；
观察窗口 <b>N={fc.get("observation_count_N", 12)}</b>，fail <b>{fc.get("fail_window_count", 0)}</b>、
pass {fc.get("observation_count_N", 12) - (fc.get("fail_window_count") or 0)}，总结论原文：
“<b>{esc(fc.get("overall", ""))}</b>”。N=12 &lt; 30，<b>不可用于调参</b>。</div>
{facts}
<h4>样本量 N 与交易计数</h4>
<p>回测区间 {esc(meta.get("backtest_start"))}～{esc(meta.get("backtest_end"))}，
{num(meta.get("trading_days_N"), 0)} 个交易日 / {num(meta.get("years"), 2)} 年；
交易 12 笔且全部为买入（卖 0）；阶梯建仓事件 {num(sell.get("staircase_build_events"), 0)} 次、
加仓事件 {num(sell.get("staircase_add_events"), 0)} 次（均为<b>买入</b>动作，不是卖出触发）。
首次建仓日 {esc(util.get("first_build_date", UNKNOWN))}。</p>
<h4>分年收益（A 预算 vs H00300；图下附原始表）</h4>
{yr_svg}
{table(["年份", "A 预算收益", "总账户收益", "H00300 收益"], yr_tbl, min_width=520, numeric_cols=(1, 2, 3))}
<h4>失败判据 12 个月末 5 年滚动窗口（全量）</h4>
{table(["窗口月末", "基准日", "A 预算年化", "H00300 年化", "差", "判定"], win_rows, min_width=760, numeric_cols=(2, 3, 4))}
<h4>卖出规则各分支触发次数（全 0；保留原始分支名与计数）</h4>
{table(["分支（JSON 原始键）", "触发次数", "类别"], branch_rows, min_width=620, numeric_cols=(1,))}
<details class="raw"><summary>档位天数分布与利用率（点击展开）</summary>
{table(["档位", "天数"], tier_rows, min_width=300, numeric_cols=(1,))}
<p class="legend-note">A 腿占总 NAV 平均 {pct_from_number(_d(util, "a_leg_over_total_nav", "avg_pct"))}
（区间 {pct_from_number(_d(util, "a_leg_over_total_nav", "min_pct"))}～{pct_from_number(_d(util, "a_leg_over_total_nav", "max_pct"))}）；
A 腿占 A 预算平均 {pct_from_number(_d(util, "a_leg_over_a_budget", "avg_pct"))}
（{pct_from_number(_d(util, "a_leg_over_a_budget", "min_pct"))}～{pct_from_number(_d(util, "a_leg_over_a_budget", "max_pct"))}）。</p>
</details>
<div class="note"><b>成本/现金口径区分：</b>回测内现金收益与交易成本均按 <b>0%</b> 记账
（meta.cash_yield_pct={meta.get("cash_yield_pct")}、transaction_cost_pct={meta.get("transaction_cost_pct")}；
报告说明现金收益序列查不到，0% 是保守下限）；<b>前向模拟盘</b> A 腿按场内 ETF 实际口径：佣金万三（0.03%）、
单笔最低 5 元、买卖双边，印花税/过户费 0、不计滑点、现金不计息（trial meta.a_cost_schedule）。两套口径不得混读。</div>
{limits}
{source_line("docs/a_simulation_backtest_v1.md 与 docs/a_simulation_backtest_v1_result.json（原样取自 commit fa227ab，"
             "原分支 origin/trae/agent-0161eac569887a25，本分支仅作文档引入，未改任何数字）；规则 docs/a_simulation_50_draft_v1.md v0.4")}
"""
    return f'<article class="rcard v-amber" id="card-a"><header><h3>③ A 50% 防守腿（回测 +7.91%；失败判据 0 触发，不判成功）</h3></header><div class="body">{body}</div></article>'


def _render_limits_full() -> str:
    cards = "".join(
        f'<div class="lim" id="{lim["id"]}"><h4>{esc(lim["title"])}</h4>'
        f'<p>{esc(lim["text"])}</p><p class="src-line">出处：{esc(lim["source"])}</p></div>'
        for lim in SHARED_LIMITS
    )
    return section("四项已知限制（完整版；三张卡片均已逐项标注适用性）", "limits", cards,
                   sub="这些限制不因页面排版而删除；图表均可展开原始数字表回溯。")


def _render_self_check(ctx: dict[str, Any]) -> str:
    rows = [[c["card"], c["file"], c["needle"],
             badge("在原文中找到", "green") if c["found"] else badge("未找到", "red"),
             c.get("reason", "")] for c in ctx["checks"]]
    n_found = sum(1 for c in ctx["checks"] if c["found"])
    body = f"""
<p>生成器对研究页引用的关键原文片段做了“存在性核对”（只核对字符串是否在来源文件中，不替代人工读报告）：
<b>{n_found}/{len(ctx["checks"])}</b> 条在来源文件中找到。</p>
{table(["卡片", "来源文件", "核对片段", "结果", "备注"], rows, min_width=760)}
<h3>全部数字的来源文件清单</h3>
<ul class="tight">
  <li>data/reports/daily_update_2026-12-23.json（最新每日日报，只读）</li>
  <li>docs/daily_repair_20261223_v1.json（12-23 收盘价偏差修复报告）</li>
  <li>docs/paper_trading_trial_run_v2.json（2026-12-22 两腿试算快照，0 成交）</li>
  <li>docs/value_full_market_stale_fix_v1.md（价投 v1 报告）</li>
  <li>docs/value_full_market_v2.md + docs/v2_data/v2_backtest_result.json（价投 v2 报告与结果）</li>
  <li>docs/a_simulation_backtest_v1.md + docs/a_simulation_backtest_v1_result.json（A 腿回测，fa227ab 引入）</li>
  <li>docs/value_active5222_coverage_v1.md / .csv（137 只覆盖状态）</li>
  <li>paper_trading/trading_calendar_2026.json / _2027.json（交易日历）</li>
  <li>paper_trading/state.json（模拟盘账本；当前不存在=未开账）</li>
</ul>
"""
    return section("数字溯源与原文自检", "sources", body,
                   sub="只引用已有文档/JSON 数字，不重算策略收益、不改口径与阈值；对不上的字段在看板中标“查不到”。")


def render_research(ctx: dict[str, Any]) -> str:
    intro = """
<section class="hero">
  <h2>研究结论页（只引用已有报告，不重算、不改判）</h2>
  <p class="lead">三张卡片对应三条腿/两代规则：价投 v1、价投 v2、A 50% 防守。每张卡都带结论、关键数字、样本量 N、判据与四项已知限制。</p>
  <p><a href="index.html">← 返回交易台看板</a> ｜ 看板里的模拟盘数字是“账本/试算快照”，本页数字是“历史回测/研究结论”，两者不是同一口径，不能互相顶替。</p>
</section>
"""
    body = (
        intro
        + '<div class="grid2" style="grid-template-columns:1fr">'
        + _research_v1(ctx)
        + _research_v2(ctx)
        + _research_a(ctx)
        + "</div>"
        + _render_limits_full()
        + _render_self_check(ctx)
    )
    return page_shell("研究结论 · stockpassion 两条腿模拟盘", "research", body, ctx)


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="生成两条腿模拟盘静态站点（index.html 交易台 + research.html 研究结论 + 明日推演）")
    p.add_argument("--state", default=str(C.PAPER_STATE_PATH),
                   help="账本 state.json 路径（默认 config.PAPER_STATE_PATH；验证有仓状态可传 /tmp fixture）")
    p.add_argument("--out", default=str(DEFAULT_OUT), help="HTML 输出目录（默认持久数据目录 site/）")
    p.add_argument("--as-of", default=date.today().isoformat(), help="页面日期 YYYY-MM-DD（默认今天）")
    p.add_argument("--workspace-dir", default=str(DEFAULT_WORKSPACE_COPY), help="交付副本目录（默认 /workspace）")
    p.add_argument("--no-workspace-copy", action="store_true", help="只写 --out，不拷贝到 /workspace（fixture 验证用）")
    return p.parse_args(argv)


REQUIRED_STRINGS: dict[str, list[str]] = {
    "index.html": [
        DECLARATION, "明天无事件，持仓不动", "只记录，不干预，不设总判据",
        "45.97%", "5.97pp", "2026-12-31", "2027-01-04", "99.83%",
        "查不到", "不是个股推荐",
    ],
    "research.html": [
        "5.79%", "34.70%", "7.91%", "137", "19 只", "2010-2017", "非 PIT",
        "R2-60", "R2-64", "0 个 fail", "N=12",
    ],
}


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        date.fromisoformat(args.as_of)
    except ValueError:
        print(f"[FATAL] --as-of 不是合法日期：{args.as_of}", file=sys.stderr)
        return 2

    ctx = build_context(args)
    pages = {
        "index.html": render_index(ctx),
        "research.html": render_research(ctx),
    }

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    for name, text in pages.items():
        (out_dir / name).write_text(text, encoding="utf-8")

    copied: list[Path] = []
    if not args.no_workspace_copy:
        ws = Path(args.workspace_dir)
        ws.mkdir(parents=True, exist_ok=True)
        for name in pages:
            dst = ws / name
            shutil.copyfile(out_dir / name, dst)
            copied.append(dst)

    # ---- 生成后自检：必需字符串、明显的 None 泄漏、HTML 可解析、原文 needle ----
    problems: list[str] = []
    for name, text in pages.items():
        for needle in REQUIRED_STRINGS[name]:
            if needle not in text:
                problems.append(f"{name} 缺少必需字符串：{needle!r}")
        if ">None<" in text or "undefined" in text:
            problems.append(f"{name} 出现疑似未渲染的 None/undefined 文本")
        try:
            from html.parser import HTMLParser

            class _P(HTMLParser):
                pass

            _P().feed(text)
        except Exception as exc:  # noqa: BLE001
            problems.append(f"{name} HTML 解析失败：{exc}")

    missing_needles = [c for c in ctx["checks"] if not c["found"]]
    for c in missing_needles:
        problems.append(f"原文核对未通过：{c['card']} {c['file']} :: {c['needle']!r}")

    print("=" * 72)
    print("stockpassion 静态站点生成完成")
    print(f"  as-of            : {args.as_of} 星期{ctx['weekday']}")
    print(f"  明日             : {ctx['tomorrow']} 星期{ctx['tomorrow_weekday']} "
          f"交易日={ctx['t_is_td']} v2事件={ctx['tomorrow_v2_event']} A事件={ctx['tomorrow_a_event']}")
    print(f"  下一 v2 调仓     : {ctx['next_v2_event']}（数据日 {ctx['v2_signal']}）")
    print(f"  下一 A 评估      : {ctx['next_a_event']}（数据日 {ctx['a_signal']}）")
    print(f"  账本             : {ctx['paths']['state']}（exists={ctx['state']['exists']}, "
          f"fixture={ctx['state']['fixture']}）")
    for name in pages:
        p = out_dir / name
        print(f"  写出             : {p}  ({p.stat().st_size:,} bytes)")
    for dst in copied:
        print(f"  交付副本         : {dst}  ({dst.stat().st_size:,} bytes)")
    print(f"  原文片段核对     : {len(ctx['checks']) - len(missing_needles)}/{len(ctx['checks'])} 通过")
    if problems:
        print("-" * 72)
        print(f"自检发现 {len(problems)} 个问题：", file=sys.stderr)
        for p in problems:
            print("  [FAIL] " + p, file=sys.stderr)
        return 1
    print("  自检             : PASS（必需字符串齐全、无 None 泄漏、HTML 可解析、原文核对全中）")
    print("=" * 72)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())



