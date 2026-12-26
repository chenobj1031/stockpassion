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
import csv
import html
import json
import re
import shutil
import sys
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterable

try:  # 兼容 `python -m paper_trading.site_generator` 与直接脚本运行
    from paper_trading import config as C
    from paper_trading import market_temperature as MT
    from paper_trading import valuation as PV
    from stockpassion import judgment_gate as JG
except ImportError:  # pragma: no cover - 直接路径运行时
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from paper_trading import config as C  # type: ignore
    from paper_trading import market_temperature as MT  # type: ignore
    from paper_trading import valuation as PV  # type: ignore
    from stockpassion import judgment_gate as JG  # type: ignore

PLAIN_GATE_REASON = {
    "primary_indicator_missing": "主要观察指标缺失",
    "before_field_start": "这一天早于该数据开始提供的日期",
    "not_applicable": "这种情况没有可用的历史资料或覆盖范围",
    "insufficient_sample": "样本数量太少，不足以得出结论",
}


def _plain_gate_reason(reason_code: Any) -> str:
    return PLAIN_GATE_REASON.get(str(reason_code or ""), "原因查不到")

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
# 改版新增图表（2026-12-24 四条意见）：温度刻度条 / 迷你走势 / 量能柱+均值线 /
# 门槛进度条 / 结构堆叠条。全部内联 SVG、无外部依赖；data-* 保留原始数值供核对。
# 这些函数只做呈现，不做任何策略计算。
# ---------------------------------------------------------------------------

def _yuan_axis_text(v: float) -> str:
    x = float(v)
    if abs(x) >= 1e12:
        return f"{x / 1e12:.1f}万亿"
    if abs(x) >= 1e8:
        return f"{x / 1e8:.0f}亿"
    return f"{x:.0f}"


def svg_temp_gauge(value: float | None, *, cold_max: float, hot_min: float,
                   width: int = 720, h: int = 104) -> str:
    """0-100 温度刻度条：一条冷→暖渐变，标出偏冷/中性/偏热三段与当前位置。"""
    pl, pr = 30, 30
    x0, x1 = pl, width - pr
    bar_y, bar_h = 46, 22

    def X(v: float) -> float:
        return x0 + (x1 - x0) * max(0.0, min(100.0, float(v))) / 100.0

    grad = (
        '<linearGradient id="tempGradGauge" x1="0" y1="0" x2="1" y2="0">'
        '<stop offset="0%" stop-color="#2f6db3"/>'
        '<stop offset="33.3%" stop-color="#86b6e6"/>'
        '<stop offset="50%" stop-color="#f2c14e"/>'
        '<stop offset="66.7%" stop-color="#ef8a3a"/>'
        '<stop offset="100%" stop-color="#c0392b"/>'
        '</linearGradient>'
    )
    parts = [
        f'<svg class="chart temp-gauge" data-chart="temp-gauge" '
        f'data-value="{("" if value is None else f"{float(value):.4f}")}" '
        f'viewBox="0 0 {width} {h}" role="img" aria-label="当前温度刻度条，范围0到100" '
        f'xmlns="http://www.w3.org/2000/svg">',
        f"<defs>{grad}</defs>",
    ]
    # 三段名称（居中于各自区间）
    zones = (("偏冷", cold_max / 2.0),
             ("中性", (cold_max + hot_min) / 2.0),
             ("偏热", (hot_min + 100.0) / 2.0))
    for name, zv in zones:
        parts.append(f'<text x="{X(zv):.1f}" y="22" class="gauge-zone" text-anchor="middle">{name}</text>')
    # 刻度条本体
    parts.append(f'<rect x="{x0}" y="{bar_y}" width="{x1 - x0:.1f}" height="{bar_h}" '
                 f'rx="11" fill="url(#tempGradGauge)"/>')
    # 分段分界白线 + 0/33/67/100 刻度数字
    for tv in (0.0, cold_max, hot_min, 100.0):
        tx = X(tv)
        if 0 < tv < 100:
            parts.append(f'<line x1="{tx:.1f}" y1="{bar_y - 3}" x2="{tx:.1f}" '
                         f'y2="{bar_y + bar_h + 3}" stroke="#ffffff" stroke-width="2"/>')
        label = str(int(round(tv)))
        parts.append(f'<text x="{tx:.1f}" y="{bar_y + bar_h + 17}" class="axis" '
                     f'text-anchor="middle">{label}</text>')
    if value is None:
        parts.append(f'<text x="{(x0 + x1) / 2:.1f}" y="{bar_y + 16}" class="gauge-na" '
                     f'text-anchor="middle">{UNKNOWN}</text>')
    else:
        mx = X(float(value))
        parts.append(f'<line x1="{mx:.1f}" y1="{bar_y - 9}" x2="{mx:.1f}" '
                     f'y2="{bar_y + bar_h + 9}" stroke="#182234" stroke-width="2.4" '
                     f'stroke-linecap="round"/>')
        parts.append(f'<circle cx="{mx:.1f}" cy="{bar_y + bar_h / 2:.1f}" r="6.5" '
                     f'fill="#182234" stroke="#fff" stroke-width="2.2"/>')
    parts.append("</svg>")
    return "".join(parts)


def svg_temp_spark(rows: list[dict[str, Any]], width: int = 720, h: int = 168) -> str:
    """过去 20 个温度日的迷你走势（纵轴固定 0-100，避免放大波动误导）。"""
    pts = [(str(r.get("date")), r.get("temperature")) for r in rows
           if isinstance(r, dict) and isinstance(r.get("temperature"), (int, float))]
    if not pts:
        return f'<p class="unk">{UNKNOWN}：没有可绘制的 20 日温度序列</p>'
    pl, pr, pt, pb = 32, 16, 20, 28
    iw, ih = width - pl - pr, h - pt - pb

    def X(i: int) -> float:
        return pl + iw * i / max(1, len(pts) - 1)

    def Y(v: float) -> float:
        return pt + ih * (1 - max(0.0, min(100.0, float(v))) / 100.0)

    vals_attr = ";".join(f"{float(v):.2f}" for _, v in pts)
    parts = [
        f'<svg class="chart temp-spark" data-chart="temp-spark" data-points="{vals_attr}" '
        f'viewBox="0 0 {width} {h}" role="img" aria-label="过去20个交易日温度迷你走势图" '
        f'xmlns="http://www.w3.org/2000/svg">'
    ]
    for g in (0.0, 33.33, 66.67, 100.0):
        gy = Y(g)
        parts.append(f'<line x1="{pl}" y1="{gy:.1f}" x2="{width - pr}" y2="{gy:.1f}" class="grid"/>')
        parts.append(f'<text x="{pl - 6}" y="{gy + 4:.1f}" class="axis" text-anchor="end">'
                     f'{int(round(g))}</text>')
    coords = " ".join(f"{X(i):.1f},{Y(v):.1f}" for i, (_, v) in enumerate(pts))
    area = (f"{pl},{pt + ih} " + coords + f" {X(len(pts) - 1):.1f},{pt + ih}")
    parts.append(f'<polygon points="{area}" fill="#1f5fbf" opacity="0.08"/>')
    parts.append(f'<polyline points="{coords}" fill="none" class="line" stroke-width="2.4"/>')
    for i, (_, v) in enumerate(pts):
        parts.append(f'<circle cx="{X(i):.1f}" cy="{Y(v):.1f}" r="2.3" class="dot"/>')
    lx, ly = X(len(pts) - 1), Y(pts[-1][1])
    parts.append(f'<circle cx="{lx:.1f}" cy="{ly:.1f}" r="4" class="dot"/>')
    parts.append(f'<text x="{lx - 5:.1f}" y="{ly - 9:.1f}" class="vlabel" text-anchor="end">'
                 f"{float(pts[-1][1]):.1f}</text>")
    parts.append(f'<text x="{pl}" y="{h - 8}" class="axis">{esc(pts[0][0][5:])}</text>')
    parts.append(f'<text x="{width - pr}" y="{h - 8}" class="axis" text-anchor="end">'
                 f"{esc(pts[-1][0][5:])}</text>")
    parts.append("</svg>")
    return "".join(parts)


def svg_volume_bars(dates: list[str], values: list[float], mean: float | None,
                    *, width: int = 720, h: int = 250) -> str:
    """近 20 日成交额柱状图 + 20 日均值虚线。"""
    if not values:
        return f'<p class="unk">{UNKNOWN}：没有可绘制的量能序列</p>'
    pl, pr, pt, pb = 50, 16, 30, 30
    iw, ih = width - pl - pr, h - pt - pb
    vmax = max(values) * 1.14
    n = len(values)
    group_w = iw / n
    bar_w = min(22.0, group_w * 0.62)

    def Y(v: float) -> float:
        return pt + ih * (1 - max(0.0, float(v)) / vmax)

    mean_attr = "" if mean is None else f"{float(mean):.2f}"
    parts = [
        f'<svg class="chart volume-bars" data-chart="volume-bars" data-mean="{mean_attr}" '
        f'viewBox="0 0 {width} {h}" role="img" aria-label="近20个交易日成交额柱状图与20日平均横线" '
        f'xmlns="http://www.w3.org/2000/svg">'
    ]
    for g in range(5):
        gv = vmax * g / 4.0
        gy = Y(gv)
        parts.append(f'<line x1="{pl}" y1="{gy:.1f}" x2="{width - pr}" y2="{gy:.1f}" class="grid"/>')
        parts.append(f'<text x="{pl - 6}" y="{gy + 4:.1f}" class="axis" text-anchor="end">'
                     f"{_yuan_axis_text(gv)}</text>")
    for i, (d, v) in enumerate(zip(dates, values)):
        cx = pl + group_w * i + group_w / 2
        by = Y(v)
        parts.append(
            f'<rect class="vbar" x="{cx - bar_w / 2:.1f}" y="{by:.1f}" '
            f'width="{bar_w:.1f}" height="{pt + ih - by:.1f}" rx="2.5" '
            f'data-date="{esc(d)}" data-value="{float(v):.2f}"><title>{esc(d)}：{float(v):.0f} 元</title></rect>'
        )
        if n <= 12 or i % 4 == 0 or i == n - 1:
            parts.append(f'<text x="{cx:.1f}" y="{h - 9}" class="axis" text-anchor="middle">'
                         f"{esc(d[5:])}</text>")
    if mean is not None:
        my = Y(float(mean))
        parts.append(f'<line x1="{pl}" y1="{my:.1f}" x2="{width - pr}" y2="{my:.1f}" '
                     f'stroke="#b9770e" stroke-width="1.6" stroke-dasharray="6 4"/>')
        parts.append(f'<text x="{width - pr}" y="{my - 5:.1f}" class="thr" fill="#b9770e" '
                     f'text-anchor="end" stroke="#fff" stroke-width="3" paint-order="stroke">'
                     f"20日平均 {_yuan_axis_text(float(mean))}</text>")
    parts.append("</svg>")
    return "".join(parts)


def svg_progress_marker(value: float | None, threshold: float = 40.0,
                        *, width: int = 720, h: int = 96,
                        chart: str = "a-distance") -> str:
    """0-100 进度条：当前平均位置 vs 规则第一次买入线；差多少由外层文字说明。"""
    pl, pr = 26, 26
    x0, x1 = pl, width - pr
    bar_y, bar_h = 42, 20

    def X(v: float) -> float:
        return x0 + (x1 - x0) * max(0.0, min(100.0, float(v))) / 100.0

    gap = None if value is None else float(value) - threshold
    parts = [
        f'<svg class="chart progress-marker" data-chart="{chart}" '
        f'data-value="{("" if value is None else f"{float(value):.4f}")}" '
        f'data-threshold="{threshold:.2f}" '
        f'data-gap="{("" if gap is None else f"{gap:.4f}")}" '
        f'viewBox="0 0 {width} {h}" role="img" aria-label="当前平均位置与第一次买入线进度条" '
        f'xmlns="http://www.w3.org/2000/svg">'
    ]
    parts.append(f'<rect x="{x0}" y="{bar_y}" width="{x1 - x0:.1f}" height="{bar_h}" rx="10" '
                 f'fill="#e8edf5"/>')
    if value is not None:
        vx = X(float(value))
        parts.append(f'<rect x="{x0}" y="{bar_y}" width="{max(3.0, vx - x0):.1f}" height="{bar_h}" '
                     f'rx="10" fill="#3f7bd1"/>')
        parts.append(f'<text x="{min(x1 - 4, vx + 7):.1f}" y="{bar_y + 15}" class="vlabel">'
                     f"{float(value):.2f}%</text>")
    tx = X(threshold)
    parts.append(f'<line x1="{tx:.1f}" y1="{bar_y - 8}" x2="{tx:.1f}" '
                 f'y2="{bar_y + bar_h + 8}" stroke="#b9770e" stroke-width="2.2" stroke-dasharray="5 4"/>')
    parts.append(f'<text x="{tx:.1f}" y="16" class="thr" fill="#b9770e" text-anchor="middle" '
                 f'stroke="#fff" stroke-width="3" paint-order="stroke">第一次买入线 {threshold:.0f}%</text>')
    for tv in (0.0, threshold, 100.0):
        parts.append(f'<text x="{X(tv):.1f}" y="{bar_y + bar_h + 18}" class="axis" '
                     f'text-anchor="middle">{int(tv)}</text>')
    parts.append("</svg>")
    return "".join(parts)


def svg_stacked_shares(items: list[tuple[str, float]], *,
                       width: int = 720, h: int = 64,
                       chart: str = "v2-structure") -> str:
    """100% 横向堆叠条：items=(名称, 占比0-1)；行业用蓝色阶，现金固定灰色。"""
    total = sum(max(0.0, frac) for _, frac in items)
    if total <= 0:
        return f'<p class="unk">{UNKNOWN}：没有可绘制的结构占比</p>'
    x0, x1 = 4, width - 4
    bar_y, bar_h = 14, 34
    blue_n = sum(1 for name, _ in items if name != "现金")
    blue_i = 0
    parts = [
        f'<svg class="chart stacked-shares" data-chart="{chart}" '
        f'viewBox="0 0 {width} {h}" role="img" aria-label="结构占比横向堆叠条" '
        f'xmlns="http://www.w3.org/2000/svg">'
    ]
    cx = x0
    for name, frac0 in items:
        frac = max(0.0, float(frac0)) / total
        w = (x1 - x0) * frac
        if name == "现金":
            color = "#9aa7bd"
        else:
            light = 30 + (26 * (blue_i / max(1, blue_n - 1))) if blue_n > 1 else 42
            color = f"hsl(214 62% {light:.0f}%)"
            blue_i += 1
        # 即使宽度为 0（例如现金占比 0）也输出带 data-* 锚点的 rect，保证逐项可回溯原始数字
        parts.append(
            f'<rect x="{cx:.2f}" y="{bar_y}" width="{max(0.0, w):.2f}" height="{bar_h}" '
            f'fill="{color}" stroke="#fff" stroke-width="1" '
            f'data-label="{esc(name)}" data-fraction="{frac0:.6f}">'
            f"<title>{esc(name)}：{frac * 100:.2f}%</title></rect>"
        )
        if w >= 42:
            txt_color = "#ffffff" if (name == "现金" or light < 52) else "#182234"
            parts.append(f'<text x="{cx + w / 2:.2f}" y="{bar_y + bar_h / 2 + 4:.1f}" '
                         f'class="stack-label" fill="{txt_color}" text-anchor="middle">'
                         f"{frac * 100:.1f}%</text>")
        cx += w
    parts.append("</svg>")
    return "".join(parts)


def share_legend(items: list[tuple[str, float]]) -> str:
    """堆叠条配套图例：名称 + 百分比，自动换行。"""
    blue_n = sum(1 for name, _ in items if name != "现金")
    blue_i = 0
    chips = []
    for name, frac0 in items:
        frac = max(0.0, float(frac0))
        if name == "现金":
            color = "#9aa7bd"
        else:
            light = 30 + (26 * (blue_i / max(1, blue_n - 1))) if blue_n > 1 else 42
            color = f"hsl(214 62% {light:.0f}%)"
            blue_i += 1
        chips.append(
            f'<span class="share-chip"><i style="background:{color}"></i>'
            f'{esc(name)} <b>{frac * 100:.2f}%</b></span>'
        )
    return f'<div class="share-legend">{"".join(chips)}</div>'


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

    def next_trading_day(self, day: str) -> str | None:
        later = sorted(d for d in self.days if d > day)
        return later[0] if later else None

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
        "valuation": {}, "valuation_date": None, "last_trade_date": None,
        "has_valuation": False, "missing_count": None, "valuation_gate": None,
        "v2": {"ledger": False}, "a": {"ledger": False}, "combined": {},
    }
    if not st:
        return view
    view["snapshot_date"] = st.get("snapshot_date") or st.get("data_as_of")
    val_block = st.get("valuation") if isinstance(st.get("valuation"), dict) else {}
    val_date = st.get("valuation_date") or val_block.get("valuation_date")
    last_trade_date = (st.get("last_trade_date") if "last_trade_date" in st
                       else val_block.get("last_trade_date"))
    if last_trade_date is None:
        try:
            last_trade_date = PV.find_last_trade_date(st)
        except Exception:  # noqa: BLE001
            last_trade_date = None
    view["valuation"] = val_block
    view["valuation_date"] = val_date or view["snapshot_date"]
    view["last_trade_date"] = last_trade_date
    view["has_valuation"] = bool(val_block)
    view["missing_count"] = val_block.get("missing_count")
    view["valuation_gate"] = val_block.get("judgment_gate")
    view["next_trading_day"] = val_block.get("next_trading_day")
    view["is_non_trading_day"] = val_block.get("is_non_trading_day")
    view["requested_date"] = val_block.get("requested_date")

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
    v2_val = val_block.get("v2") if isinstance(val_block.get("v2"), dict) else None
    if v2_val:
        if "positions" in v2_val and isinstance(v2_val.get("positions"), list):
            overlaid: list[dict[str, Any]] = []
            for p in v2_val["positions"]:
                if not isinstance(p, dict):
                    continue
                row = dict(p)
                row["mv"] = p["market_value"] if "market_value" in p else p.get("mv")
                row["price"] = p["price"] if "price" in p else p.get("close")
                row["shares"] = p.get("shares") if "shares" in p else p.get("units")
                row["missing"] = bool(
                    p.get("price_unavailable") or p.get("status") == "cannot_judge"
                    or p.get("missing_date")
                )
                overlaid.append(row)
            view["v2"]["positions"] = overlaid
        for src_key, dst_key in (("cash", "cash"), ("positions_value", "mv"),
                                 ("total_nav", "nav"),
                                 ("cumulative_return_pct", "ret")):
            if src_key in v2_val:
                view["v2"][dst_key] = v2_val[src_key]
        view["v2"]["as_of"] = view["valuation_date"]
        view["v2"]["valuation_date"] = v2_val.get("valuation_date") or view["valuation_date"]
        view["v2"]["last_trade_date"] = v2_val.get("last_trade_date") or view["last_trade_date"]
        view["v2"]["missing_count"] = v2_val.get("missing_count", 0)
        view["v2"]["missing"] = v2_val.get("missing") or []
        view["v2"]["gate"] = v2_val.get("judgment_gate")
        for key in ("previous_positions_value", "positions_value_change_amount", "price_change_sum",
                    "explained_by_price_change", "known_positions_value", "previous_total_nav",
                    "total_nav_change_amount", "previous_cumulative_return_pct"):
            if key in v2_val:
                view["v2"][key] = v2_val[key]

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
    a_gate = first(la, aroot, keys=("judgment_gate", "gate"))
    if not isinstance(a_gate, dict):
        a_gate = None
    a_reason_code = first(la, aroot, keys=("reason_code",))
    a_reason = first(la, aroot, keys=("reason",))
    if a_gate is None or a_reason_code is None:
        candidates: list[dict[str, Any]] = []
        for container in (la, aroot, last):
            if not isinstance(container, dict):
                continue
            checks = container.get("monthly_checks")
            if isinstance(checks, list):
                candidates.extend(x for x in checks if isinstance(x, dict))
            evs = container.get("events")
            if isinstance(evs, list):
                candidates.extend(x for x in evs if isinstance(x, dict))
        for item in reversed(candidates):
            if item.get("gate") or item.get("judgment_gate"):
                a_gate = a_gate or item.get("gate") or item.get("judgment_gate")
                a_reason_code = a_reason_code or item.get("reason_code")
                a_reason = a_reason or item.get("reason")
                if a_reason_code is not None:
                    break
            elif item.get("status") == "cannot_judge" and a_reason_code is None:
                a_reason_code = item.get("reason_code")
                a_reason = a_reason or item.get("reason")
    if a_gate and a_reason_code is None:
        a_reason_code = a_gate.get("reason_code")
    if a_gate and a_reason is None:
        a_reason = a_gate.get("reason")
    view["a"] = {
        "ledger": True, "tier": first(la, aroot, keys=("tier", "current_tier")),
        "avg": first(la, aroot, keys=("avg_cheapness", "average_cheapness")),
        "judgment": first(la, aroot, keys=("judgment",)),
        "gate": a_gate,
        "reason_code": a_reason_code,
        "reason": a_reason,
        "missing_primary": first(la, aroot, keys=("missing_primary",)) or [],
        "exited_ranking": first(la, aroot, keys=("exited_ranking",)) or [],
        "cash": a_cash, "leg_value": a_leg_value, "budget": a_budget, "nav": a_nav,
        "ret": first(la, aroot, keys=("cumulative_return_pct", "budget_return_pct", "return_pct")),
        "positions": a_positions, "benchmarks": ab,
        "top4": first(la, aroot, keys=("top4", "watchlist")) or [],
        "eval_date": first(la, aroot, keys=("next_eval_date",)),
        "as_of": first(la, last, keys=("date", "as_of", "data_as_of")),
    }
    a_val = val_block.get("a") if isinstance(val_block.get("a"), dict) else None
    if a_val:
        if "positions" in a_val and isinstance(a_val.get("positions"), list):
            overlaid_a: list[dict[str, Any]] = []
            for p in a_val["positions"]:
                if not isinstance(p, dict):
                    continue
                row = dict(p)
                row["asset"] = p.get("asset") or p.get("code")
                row["name"] = p.get("name") or row["asset"]
                row["mv"] = p["market_value"] if "market_value" in p else p.get("mv")
                row["units"] = p.get("units") if "units" in p else p.get("shares")
                row["missing"] = bool(
                    p.get("price_unavailable") or p.get("status") == "cannot_judge"
                    or p.get("missing_date")
                )
                overlaid_a.append(row)
            view["a"]["positions"] = overlaid_a
        for src_key, dst_key in (("cash", "cash"), ("positions_value", "leg_value"),
                                 ("leg_value", "leg_value"), ("total_nav", "nav"),
                                 ("a_budget_nav", "nav"),
                                 ("cumulative_return_pct", "ret"),
                                 ("budget_return_pct", "ret")):
            if src_key in a_val:
                view["a"][dst_key] = a_val[src_key]
        view["a"]["as_of"] = view["valuation_date"]
        view["a"]["valuation_date"] = a_val.get("valuation_date") or view["valuation_date"]
        view["a"]["last_trade_date"] = a_val.get("last_trade_date") or view["last_trade_date"]
        view["a"]["missing_count"] = a_val.get("missing_count", 0)
        view["a"]["missing"] = a_val.get("missing") or []
        view["a"]["valuation_gate"] = a_val.get("judgment_gate")
        for key in ("previous_positions_value", "positions_value_change_amount", "price_change_sum",
                    "explained_by_price_change", "known_positions_value", "previous_total_nav",
                    "total_nav_change_amount", "previous_cumulative_return_pct"):
            if key in a_val:
                view["a"][key] = a_val[key]

    # ---- 组合层 ----
    comb = st.get("combined") if isinstance(st.get("combined"), dict) else {}
    view["combined"] = {
        "total_capital": first(comb, st, keys=("total_capital",)),
        "mv": first(comb, keys=("total_positions_value", "positions_value", "market_value")),
        "cash": first(comb, keys=("total_cash", "cash")),
        "ret": first(comb, keys=("cumulative_return_pct", "total_return_pct")),
        "legs": comb.get("legs") or [],
        "note": comb.get("note"),
        "valuation_date": view["valuation_date"],
        "last_trade_date": view["last_trade_date"],
        "missing_count": view["missing_count"],
    }
    comb_val = val_block.get("combined") if isinstance(val_block.get("combined"), dict) else None
    if comb_val:
        for src_key, dst_key in (("total_positions_value", "mv"), ("total_cash", "cash"),
                                 ("total_nav", "nav"), ("cumulative_return_pct", "ret")):
            if src_key in comb_val:
                view["combined"][dst_key] = comb_val[src_key]
        for key in ("previous_total_positions_value", "total_positions_value_change_amount",
                    "previous_total_cash", "previous_total_nav", "total_nav_change_amount",
                    "price_change_sum", "explained_by_price_change", "known_total_positions_value"):
            if key in comb_val:
                view["combined"][key] = comb_val[key]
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

    # 市场体温：只读 value_market.db 的描述性仪表盘；失败不阻断页面，卡片写“查不到”
    mt_doc, mt_err = None, None
    try:
        mt_doc = MT.compute_market_temperature(as_of, db_path=C.VALUE_MARKET_DB_PATH)
    except Exception as exc:  # noqa: BLE001
        mt_err = f"{type(exc).__name__}: {exc}"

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
        "as_of_is_trading_day": cal.is_trading_day(as_of),
        "next_trading_day_from_as_of": cal.next_trading_day(as_of),
        "report": report, "report_path": report_path, "report_err": report_err,
        "repair": repair, "repair_path": repair_path,
        "trial": trial, "trial_err": trial_err,
        "v2bt": v2bt, "v2bt_err": v2bt_err,
        "abt": abt, "abt_err": abt_err,
        "state": state,
        "timer": timer_observed,
        "checks": checks,
        "market_temperature": mt_doc,
        "market_temperature_err": mt_err,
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
.dist-gap.dist-sentence{white-space:normal;overflow-wrap:break-word;word-break:break-word;min-width:0;line-height:1.6}
.distrow.amber .dist-gap{color:var(--amber)}
.distrow.green .dist-gap{color:var(--green)}
.dist-sub{font-size:.76rem;color:var(--muted);margin-top:2px}
.first-grid{display:grid;grid-template-columns:1fr;gap:9px;margin-top:10px}
.qcard{border:1px solid var(--line);border-left:5px solid var(--blue);border-radius:12px;
 background:#f8fafd;padding:10px 13px;box-shadow:none}
.qcard.q-money{border-left-color:var(--green);background:var(--green-bg)}
.qcard.q-action{border-left-color:var(--amber);background:var(--amber-bg)}
.qcard.q-trust{border-left-color:var(--blue);background:var(--blue-bg)}
.q-label{font-size:.78rem;font-weight:800;color:var(--muted);letter-spacing:.02em}
.q-answer{font-size:clamp(.98rem,4.3vw,1.12rem);font-weight:800;line-height:1.55;margin:2px 0}
.q-meaning{font-size:.84rem;line-height:1.55;color:var(--muted);margin:0}
.plain-body .story{font-size:.98rem;line-height:1.78;margin:9px 0}
.plain-body .say{background:#f8fafd;border:1px solid var(--line);border-radius:10px;padding:10px 13px;margin:9px 0}
.plain-body .say b{color:var(--blue)}
.holding-list{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:8px;margin:10px 0}
.holding{border:1px solid var(--line);border-radius:10px;background:#f8fafd;padding:9px 11px;min-width:0}
.holding .hn{font-weight:800;font-size:.92rem}
.holding .hm{font-size:.84rem;color:var(--muted);margin-top:2px;line-height:1.5}
.techbox{margin-top:14px;border-top:1px dashed var(--line);padding-top:7px}
.techbox>summary{cursor:pointer;user-select:none;font-size:.9rem;font-weight:800;color:var(--blue);
 padding:9px 10px;border:1px solid #c9dbf5;border-radius:9px;background:var(--blue-bg);list-style:none}
.techbox>summary::-webkit-details-marker{display:none}
.techbox>summary::before{content:"展开 ";font-weight:800}
.techbox[open]>summary::before{content:"收起 "}
.techbox[open]>summary{margin-bottom:12px}
.tech-inner .sec{border:none;box-shadow:none;padding:0;margin:0 0 12px}
.tech-inner .sec h2{font-size:1rem}
.tech-footer{margin-top:14px}
.plain-note{border-left:4px solid var(--blue);background:var(--blue-bg);border-radius:9px;padding:9px 12px;
 font-size:.9rem;line-height:1.65;margin:10px 0}
.plain-warn{border-left:4px solid var(--amber);background:var(--amber-bg);border-radius:9px;padding:9px 12px;
 font-size:.9rem;line-height:1.65;margin:10px 0}
.plain-ok{border-left:4px solid var(--green);background:var(--green-bg);border-radius:9px;padding:9px 12px;
 font-size:.9rem;line-height:1.65;margin:10px 0}
.meaning{color:var(--muted);font-size:.88rem;margin:4px 0 0;line-height:1.65}
.plain-h{font-size:1rem;margin:16px 0 7px}
.plain-facts{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:8px;margin:10px 0}
.plain-fact{border:1px solid var(--line);border-radius:10px;background:#f8fafd;padding:9px 11px;min-width:0}
.plain-fact .pf-v{font-size:1.12rem;font-weight:800;font-variant-numeric:tabular-nums;line-height:1.35}
.plain-fact .pf-l{font-size:.8rem;color:var(--ink);font-weight:700;margin-top:2px}
.plain-fact .pf-m{font-size:.82rem;color:var(--muted);line-height:1.55;margin-top:4px}
.plain-verdict{border-radius:12px;padding:12px 14px;font-size:1rem;line-height:1.7;margin:4px 0 12px}
.plain-verdict.red{background:var(--red-bg);border-left:5px solid var(--red)}
.plain-verdict.amber{background:var(--amber-bg);border-left:5px solid var(--amber)}
.plain-verdict.green{background:var(--green-bg);border-left:5px solid var(--green)}
.plain-limits{margin:10px 0;padding-left:1.2em}
.plain-limits li{margin:7px 0;line-height:1.65}
/* ===== 2026-12 四条意见改版：图表卡片 / 仪表盘 / 20日表 / 推演分支 ===== */
.viz-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;margin:12px 0}
.chart-card{background:#fbfcff;border:1px solid var(--line);border-radius:12px;padding:12px 14px;min-width:0}
.chart-card h3{margin:0 0 6px;font-size:.95rem;line-height:1.5}
.chart-card .cap{margin:8px 0 0;color:var(--muted);font-size:.82rem;line-height:1.65}
.chart{width:100%;height:auto;display:block}
.gauge-head{display:flex;align-items:center;gap:16px;flex-wrap:wrap;margin:2px 0 4px}
.gauge-big{font-size:3rem;font-weight:800;line-height:1;color:#182234;font-variant-numeric:tabular-nums}
.gauge-big small{font-size:.95rem;font-weight:700;color:var(--muted);margin-left:5px}
.gauge-head .gauge-text{min-width:200px;flex:1}
.gauge-seg{font-size:1.02rem;font-weight:800;line-height:1.5}
.gauge-sub{color:var(--muted);font-size:.85rem;margin:3px 0 0;line-height:1.6}
.gauge-zone{font-size:13px;font-weight:800;fill:#3c4a5e}
.gauge-na{font-size:14px;font-weight:800;fill:var(--red)}
.temp-gauge .axis,.temp-spark .axis,.volume-bars .axis,.progress-marker .axis{font-size:11px;fill:#7a869a}
.temp-spark .grid,.volume-bars .grid{stroke:#eef1f6;stroke-width:1}
.temp-spark .line{stroke:#1f5fbf}
.temp-spark .dot{fill:#1f5fbf}
.temp-spark .vlabel,.progress-marker .vlabel{font-size:12px;font-weight:800;fill:#1f5fbf}
.progress-marker .thr,.volume-bars .thr{font-size:12px;font-weight:800}
.vbar{fill:#3f7bd1}
.stack-label{font-size:11px;font-weight:800}
.share-legend{display:flex;flex-wrap:wrap;gap:6px 14px;margin-top:8px}
.share-chip{display:inline-flex;align-items:center;gap:6px;font-size:.8rem;color:#3c4a5e}
.share-chip i{width:10px;height:10px;border-radius:3px;display:inline-block;flex:none}
.share-chip b{font-variant-numeric:tabular-nums}
.scroll-hint{display:none;color:var(--muted);font-size:.76rem;margin:6px 2px 0}
table.temp20{min-width:0;font-size:.85rem}
table.temp20 th,table.temp20 td{padding:7px 10px}
table.temp20 td.num,table.temp20 th.num{text-align:right;font-variant-numeric:tabular-nums}
.dir-up{color:var(--red);font-weight:800;white-space:nowrap}
.dir-down{color:var(--green);font-weight:800;white-space:nowrap}
.dir-flat{color:var(--muted);font-weight:800;white-space:nowrap}
.branch-tag{display:inline-block;padding:3px 12px;border-radius:999px;font-size:.82rem;font-weight:800;margin-bottom:8px}
.branch-tag.event{background:var(--blue-bg);color:var(--blue)}
.branch-tag.watch{background:var(--amber-bg);color:#8a5a00}
.branch-tag.nothing{background:var(--green-bg);color:var(--green)}
.factstrip{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:8px;margin:10px 0}
.factstrip .f{background:#f6f8fc;border:1px solid var(--line);border-radius:10px;padding:8px 10px;min-width:0}
.factstrip .f .fv{font-weight:800;font-size:.94rem;line-height:1.45}
.factstrip .f .fl{color:var(--muted);font-size:.76rem;margin-top:2px;line-height:1.4}
.deduce-declare{margin:10px 0 2px;font-size:.86rem;color:#3c4a5e;background:#f6f8fc;border:1px dashed var(--line);border-radius:10px;padding:9px 12px;line-height:1.65}
.deduce-card{margin:4px 0 12px}
.deduce-head{margin:2px 0 8px;font-size:1.02rem;line-height:1.55}
.deduce-note{margin:8px 0 0;font-size:.88rem;line-height:1.65}
.plain-chart{margin:10px 0}
.plain-chart .cap{font-size:.84rem}
.factstrip .f .fv{font-size:.9rem}
.factstrip .f .fl{font-size:.78rem;line-height:1.5}
@media (max-width:640px){
  .viz-grid{grid-template-columns:1fr}
  .gauge-big{font-size:2.5rem}
  .gauge-head{gap:10px}
  /* 20 日表：窄屏不横向溢出，每行变两列紧凑卡片 */
  table.temp20 thead{display:none}
  table.temp20,table.temp20 tbody,table.temp20 tr,table.temp20 td{display:block;width:100%;box-sizing:border-box}
  table.temp20{border:1px solid var(--line);border-radius:10px}
  table.temp20 tr{border-bottom:1px solid var(--line);padding:5px 12px}
  table.temp20 tr:last-child{border-bottom:none}
  table.temp20 td{display:flex;justify-content:space-between;align-items:center;gap:14px;border:none;padding:5px 0;text-align:right}
  table.temp20 td::before{content:attr(data-label);color:var(--muted);font-size:.76rem;font-weight:700;text-align:left;flex:none}
  .scroll-hint{display:block}
}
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
        ("index.html#top", "今日结论", "top"),
        ("index.html#market-temp", "市场体温", "market-temp"),
        ("index.html#health", "数据可信吗", "health"),
        ("index.html#v2", "进攻策略", "v2"),
        ("index.html#a", "防守策略", "a"),
        ("index.html#combo", "总账", "combo"),
        ("index.html#tomorrow", "明天安排", "tomorrow"),
        ("index.html#gaps", "查不到的信息", "gaps"),
        ("research.html", "研究依据", "research"),
    ]
    nav = "".join(
        f'<a href="{href}"{" aria-current=page" if key == nav_active else ""}>{esc(label)}</a>'
        for href, label, key in nav_items
    )
    state = ctx["state"]
    ribbon = f'<div class="fixture-ribbon">{esc(FIXTURE_BANNER)}</div>' if state["fixture"] else ""
    today_status = "开市" if ctx["cal"].is_trading_day(ctx["as_of"]) is True else (
        "休市" if ctx["cal"].is_trading_day(ctx["as_of"]) is False else UNKNOWN)
    top_meta = (
        f'<span>今天 <b>{_cn_date(ctx["as_of"])} 星期{esc(ctx["weekday"])}</b></span>'
        f'<span>今日股市 <b>{today_status}</b></span>'
    )
    report_date = ctx["report"].get("date") if ctx["report"] else UNKNOWN
    footer_tech = f"""
<details class="raw techbox tech-footer"><summary>技术信息与生成时间</summary>
  <ul class="tight">
    <li>页面生成时间：{esc(ctx["generated_at"])}</li>
    <li>最新每日报告日期：{esc(report_date)}</li>
    <li>生成器文件：paper_trading/site_generator.py</li>
    <li>仓库位置：{esc(ctx["paths"]["repo"])}</li>
    <li>数据目录：{esc(ctx["paths"]["data_dir"])}</li>
    <li>账本位置：{esc(ctx["paths"]["state"])}</li>
  </ul>
</details>
"""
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
    <p>这里全部是模拟记账和历史研究，不接真实账户、不代下委托，也不构成投资建议。</p>
    {footer_tech}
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


def _cn_date(day: str | None) -> str:
    if not day:
        return UNKNOWN
    try:
        d = date.fromisoformat(day)
        return f"{d.year}年{d.month}月{d.day}日"
    except ValueError:
        return str(day)


def _cn_md(day: str | None) -> str:
    if not day:
        return UNKNOWN
    try:
        d = date.fromisoformat(str(day)[:10])
        return f"{d.month}月{d.day}日"
    except ValueError:
        return str(day)


def _valuation_dates(st: dict[str, Any]) -> tuple[str | None, str | None]:
    vd = st.get("valuation_date") or st.get("snapshot_date")
    return vd, st.get("last_trade_date")


def _valuation_date_plain(ctx: dict[str, Any], *, include_weekend: bool = True) -> str:
    """价格日期 / 最后成交日 / 非交易日下一交易日说明（纯白话，不含禁用词）。"""
    st = ctx.get("state") or {}
    vd, lt = _valuation_dates(st)
    bits: list[str] = []
    if vd:
        bits.append(f"价格截至{_cn_md(vd)}收盘")
    if lt:
        bits.append(f"最后一笔成交在{_cn_md(lt)}")
    if vd and lt and str(vd) > str(lt):
        bits.append(f"{_cn_md(lt)}之后没有新的买卖，"
                    f"{_cn_md(vd)}的市值和净值变化全部来自收盘价变动，不是新交易")
    if include_weekend:
        as_of = ctx.get("as_of")
        as_of_td = ctx.get("as_of_is_trading_day")
        if as_of_td is False and as_of:
            nxt = ctx.get("next_trading_day_from_as_of") or st.get("next_trading_day")
            if not nxt and ctx.get("cal") is not None and hasattr(ctx["cal"], "next_trading_day"):
                try:
                    nxt = ctx["cal"].next_trading_day(as_of)
                except Exception:  # noqa: BLE001
                    nxt = None
            note = f"{_cn_md(as_of)}休市，当天没有价格，沿用最近交易日{_cn_md(vd)}的收盘"
            if nxt:
                note += f"；下一交易日是{_cn_md(nxt)}"
            else:
                note += "；下一交易日查不到"
            bits.append(note)
    return "；".join(bits) + ("。" if bits else "")


def _missing_plain_html(leg_view: dict[str, Any], leg_label: str) -> str:
    missing = leg_view.get("missing") or []
    count = leg_view.get("missing_count")
    if count is None:
        count = len(missing) if isinstance(missing, list) else 0
    if not count:
        return ""
    names = []
    for m in missing if isinstance(missing, list) else []:
        if isinstance(m, dict):
            code = m.get("code") or UNKNOWN
            name = m.get("name") or code
            date = _cn_md(m.get("missing_date"))
            names.append(f"{name}（{code}，缺 {date}）")
    listed = "、".join(names) if names else "明细在下方技术区"
    return (
        f'<div class="plain-warn"><b>有 {num(count, 0)} 只持仓查不到当天收盘价：</b>{esc(listed)}。'
        f'这几只不用旧价格、也不估算，其他持仓已按当天收盘价更新；'
        f'因为缺口 {num(count, 0)} 只，{esc(leg_label)}的总市值和总净值暂时查不到。</div>'
    )


def tech_details(html_text: str, summary: str = "展开查看完整数字、来源与核对过程") -> str:
    return (
        f'<details class="raw techbox"><summary>{esc(summary)}</summary>'
        f'<div class="tech-inner">{html_text}</div></details>'
    )


def plain_section(anchor: str, title: str, plain_html: str, tech_html: str,
                  *, sub: str = "", tech_summary: str = "展开查看完整数字、来源与核对过程") -> str:
    sub_html = f'<p class="sec-sub">{esc(sub)}</p>' if sub else ""
    return (
        f'<section class="sec" id="{anchor}"><h2><span class="h-bar"></span>{esc(title)}</h2>'
        f"{sub_html}<div class=\"plain-body\">{plain_html}</div>"
        f"{tech_details(tech_html, tech_summary)}</section>"
    )


def _signed_money(v: Any) -> str:
    if v is None:
        return UNKNOWN
    try:
        x = float(v)
    except (TypeError, ValueError):
        return UNKNOWN
    sign = "赚 " if x > 0 else ("亏 " if x < 0 else "")
    return sign + money_compact(abs(x))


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


def _money_answer(ctx: dict[str, Any]) -> tuple[str, str]:
    """首屏第一问：只把账本里的现金、市值和起始资金讲成白话；缺字段就说查不到。"""
    st = ctx["state"]
    if st.get("error"):
        return ("账本现在读不出来，所以今天赚没赚、赚多少暂时查不到。",
                "页面不会用历史回测或试算数字代替真实账本。")
    if not st["exists"]:
        return ("正式模拟账本还没有生成，目前没有可核对的持仓和成交盈亏。",
                "最近一次规则演练发生在12月22日，当天没有成交，记录为1亿元现金；今天是否已经初始化建仓，要等账本出现后才能确认。")

    cs = st.get("combined") or {}
    total_cap = cs.get("total_capital") or 100_000_000
    mv, cash = cs.get("mv"), cs.get("cash")
    vd, lt = _valuation_dates(st)
    snap = f"{_cn_md(vd)}收盘" if vd else UNKNOWN
    missing_count = st.get("missing_count") or 0
    if missing_count:
        return (f"截至{snap}，有 {num(missing_count, 0)} 只持仓查不到当天收盘价，"
                "所以总市值、总净值和今天赚多少暂时查不到。",
                "缺价格的股票不用旧价、也不估算；其他股票已照常按当天收盘价更新。")
    if isinstance(mv, (int, float)) and isinstance(cash, (int, float)):
        assets = float(mv) + float(cash)
        profit = assets - float(total_cap)
        if profit > 0:
            result = f"相对起始1亿元，账面约赚 {money_compact(profit)}。"
        elif profit < 0:
            result = f"相对起始1亿元，账面约亏 {money_compact(abs(profit))}。"
        else:
            result = "相对起始1亿元，账面差额为0，暂时没赚也没亏。"
        answer = (f"截至{snap}，持仓约值{money_compact(mv)}，现金约{money_compact(cash)}，"
                  f"账户合起来约{money_compact(assets)}。{result}")
        meaning = "这是模拟账本按最近交易日收盘价汇总的结果，不是实盘钱，也不预测以后涨跌。"
        if vd and lt and str(vd) > str(lt):
            meaning += (f"最后一笔成交在{_cn_md(lt)}；{_cn_md(vd)}没有新买卖，"
                        "差额来自收盘价变动。")
        return answer, meaning

    ret = cs.get("ret")
    if ret is not None:
        return (f"截至{snap}，账本记录的累计收益率是 {pct_from_number(ret)}。",
                "现金和持仓市值记录不全，具体赚了多少元查不到；收益率只按账本已有记录展示。")
    return ("账本已经出现，但现金、持仓市值或收益记录不全，所以今天赚多少查不到。",
            "缺数字会保留“查不到”，不用0或历史回测代替。")


def _tomorrow_plain(ctx: dict[str, Any]) -> tuple[str, str]:
    """首屏第二问与明日板块共用的三句话口径。"""
    day = _cn_date(ctx.get("tomorrow"))
    wd = ctx.get("tomorrow_weekday") or UNKNOWN
    if ctx["t_is_td"] is False:
        return (f"明天{day}（周{wd}）股市休市，不开市，也没有要做的事。",
                "按规则明天持仓不动。")
    if ctx["t_is_td"] is None:
        return (f"明天{day}是否开市查不到，因为日历没有覆盖这一天。",
                "在交易日历补齐前，不能判断明天有没有安排。")
    if not ctx["tomorrow_v2_event"] and not ctx["tomorrow_a_event"]:
        return (f"明天{day}（周{wd}）开市，但没有安排季度换股，也没有安排月度便宜程度检查。",
                "明天无事件，持仓不动。")
    events = []
    if ctx["tomorrow_v2_event"]:
        events.append("进攻策略在季度最后一个交易日换一次股票")
    if ctx["tomorrow_a_event"]:
        events.append("防守策略在每月第一个交易日检查价格位置")
    return (f"明天{day}（周{wd}）开市，并且有按规则排到的事项：{'；'.join(events)}。",
            "页面只做日历和规则推演，不代下单，也不预测涨跌。")


def _health_brief(ctx: dict[str, Any]) -> tuple[str, str]:
    rep = ctx["report"]
    if not rep:
        return ("最近一份每日数据检查报告没有找到，今天的数据可靠程度查不到。",
                "页面不会把缺报告说成检查通过。")
    fail_n = len(rep.get("failure_list", [])) if isinstance(rep.get("failure_list"), list) else None
    cc = rep.get("cross_check") if isinstance(rep.get("cross_check"), dict) else None
    if rep.get("status") == "ok" and fail_n == 0:
        if cc is not None:
            return ("最近一晚的数据检查已通过，没有留下需要人工处理的失败项。",
                    f"两个数据来源的核对已记录在最新日报里：核对 {num(cc.get('checked_ths_rows'), 0)} 只，"
                    f"改用备用来源 {num(cc.get('switched_to_tencent_n'), 0)} 只，"
                    f"仍未对上 {num(cc.get('unresolved_n'), 0)} 只；发现的价格偏差当晚已修复。")
        return ("最近一晚的数据检查已通过，没有留下需要人工处理的失败项。",
                f"最新日报（{rep.get('date') or UNKNOWN}）未记录两个数据来源的核对汇总，这一项仍标为查不到。")
    return ("最近一晚的数据检查存在未通过或失败记录，今天的数字需要先看下方技术明细。",
            "在失败项解释清楚前，不应把异常数据当成已确认结果。")


def _raw_levels_index_close(day: str) -> dict[str, float]:
    """只读取数用：从 raw_levels.csv 取指定日期的 H00300/H00922 收盘。"""
    path = REPO_ROOT / "tests" / "fixtures" / "paper_trading" / "raw" / "raw_levels.csv"
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                if row.get("date") != day:
                    continue
                out: dict[str, float] = {}
                for key in ("H00300_total_return", "H00922_total_return"):
                    raw = (row.get(key) or "").strip()
                    if raw:
                        out[key] = float(raw)
                return out
    except (OSError, ValueError):
        return {}
    return {}


# ---------------------------------------------------------------------------
# 首屏 Hero：三句话回答赚没赚、明天动不动、数据靠不靠谱
# ---------------------------------------------------------------------------

def render_hero(ctx: dict[str, Any]) -> str:
    money_answer, money_meaning = _money_answer(ctx)
    action_answer, action_meaning = _tomorrow_plain(ctx)
    trust_answer, trust_meaning = _health_brief(ctx)

    return f"""
<section class="hero" id="hero" aria-label="今天最重要的三句话">
  <h2>先看三句话</h2>
  <div class="first-grid">
    <div class="qcard q-money">
      <div class="q-label">第一句 · 现在赚没赚、赚多少</div>
      <p class="q-answer">{esc(money_answer)}</p>
      <p class="q-meaning">{esc(money_meaning)}</p>
    </div>
    <div class="qcard q-action">
      <div class="q-label">第二句 · 明天要不要动手</div>
      <p class="q-answer">{esc(action_answer)}</p>
      <p class="q-meaning">{esc(action_meaning)}</p>
    </div>
    <div class="qcard q-trust">
      <div class="q-label">第三句 · 今天的数据靠不靠谱</div>
      <p class="q-answer">{esc(trust_answer)}</p>
      <p class="q-meaning">{esc(trust_meaning)}</p>
    </div>
  </div>
  <!--FIRST_SCREEN_END-->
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
    cc = rep.get("cross_check") if isinstance(rep.get("cross_check"), dict) else None
    index_daily = rep.get("index_daily") if isinstance(rep.get("index_daily"), dict) else None
    jgate = rep.get("judgment_gate") if isinstance(rep.get("judgment_gate"), dict) else None
    jgate_codes = list((jgate or {}).get("cannot_judge_codes") or [])
    jgate_blocking = list((jgate or {}).get("blocking_codes") or [
        c for c in jgate_codes if c != JG.REASON_NOT_APPLICABLE])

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
            note=f'{rep.get("date") or "当日"} 日报口径；当晚另有修复报告（见下）'),
        kpi("失败清单", num(len(rep.get("failure_list", [])), 0),
            tone="green" if not rep.get("failure_list") else "red",
            note="failure_list 条数"),
        kpi("库完整性", str(dbp.get("integrity_check", UNKNOWN)),
            tone="green" if dbp.get("integrity_check") == "ok" else "red",
            note=f'raw {num(dbp.get("raw_bars_date"), 0)} 行 / 估值 {num(dbp.get("valuation_daily_date"), 0)} 行；'
                 f'重复 {num(dbp.get("raw_duplicate_rows"), 0)}/{num(dbp.get("valuation_duplicate_rows"), 0)}'),
        kpi("换源只数（cross_check）",
            num(cc.get("switched_to_tencent_n"), 0) if cc is not None else UNKNOWN,
            tone="green" if cc is not None and not cc.get("switched_to_tencent_n") else "",
            note=(f'核对同花顺 {num(cc.get("checked_ths_rows"), 0)} 只；批闸门'
                  + ("适用" if cc.get("batch_gate_applicable") else "不适用")
                  if cc is not None else f'{rep.get("date") or "最新"} 日报无 cross_check 段')),
        kpi("未解决只数（cross_check）",
            num(cc.get("unresolved_n"), 0) if cc is not None else UNKNOWN,
            tone="green" if cc is not None and not cc.get("unresolved_n") else (
                "red" if cc is not None else ""),
            note=("不得用修复报告的 485 只顶替本口径" if cc is None
                  else f'并进入失败清单的门禁项：cross_check_unresolved')),
        kpi("指数日线（每日更新）",
            str((index_daily or {}).get("status") or UNKNOWN),
            tone="green" if (index_daily or {}).get("ok") else ("red" if index_daily is not None else ""),
            note=(f'上一交易日 {(index_daily or {}).get("previous_day") or UNKNOWN}；'
                  f'H00300={((index_daily or {}).get("values") or {}).get("H00300_total_return") or UNKNOWN}；'
                  f'更新={((index_daily or {}).get("updated"))}'
                  if index_daily is not None else "日报未记录指数日线字段")),
        kpi("不能判检查",
            f'{len(jgate.get("gates") or [])} 项' if jgate else UNKNOWN,
            tone="amber" if jgate_blocking else ("green" if jgate else ""),
            note=("原因码：" + "、".join(jgate_codes)) if jgate_codes else "当日没有触发不能判检查"),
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

    jgate_rows = [[
        g.get("scope") or g.get("field") or "日级",
        g.get("status"),
        g.get("reason_code") or "",
        g.get("reason_label") or "",
        g.get("reason") or "",
    ] for g in ((jgate or {}).get("gates") or []) if isinstance(g, dict)]
    jgate_block = details_table(
        f"不能判闸门明细（{len(jgate_rows)} 项；原因码与原因原文，点击展开）",
        ["范围", "状态", "原因码", "类型", "原因"], jgate_rows, min_width=720,
    ) if jgate_rows else ""
    tech_body = f'<div class="kpis">{kpis}</div>' + jgate_block + repair_box + nd_tbl + mm_tbl + db_tbl + (
        f'<p class="src-line">写库前备份：{esc(backup)}</p>') + timer_box

    repair_n = rs.get("total_to_repair") if rs else None
    repaired_n = rs.get("repaired_tencent") if rs else None
    post_bad_n = rs.get("post_mismatch_n") if rs else None
    no_data_n = len(no_data)
    plain_bits = [
        '<p class="story">这一块回答“今天的数据能不能信”。系统会把当天的交易价格和判断贵贱所需的数据收齐后互相核对；如果两个数据来源的价格对不上，会重新抓取核对，不会直接把可疑价格写进账本。</p>'
    ]
    if rep.get("status") == "ok" and not rep.get("failure_list"):
        plain_bits.append('<div class="plain-ok"><b>最近一晚的检查整体通过。</b>没有留下需要人工处理的失败项。</div>')
    else:
        plain_bits.append('<div class="plain-warn"><b>最近一晚的检查有需要查看的记录。</b>具体失败项和原始记录都收在下方技术细节里。</div>')
    if rs:
        plain_bits.append(
            f'<p class="story">当晚发现 <b>{num(repair_n, 0)}</b> 条收盘价和用于判断贵贱的价格不一致，'
            f'重新从备用行情来源核对后修好 <b>{num(repaired_n, 0)}</b> 条；修完再复查，仍不一致的有 '
            f'<b>{num(post_bad_n, 0)}</b> 条。这说明发现的问题没有被直接放过。</p>'
        )
    plain_bits.append(
        f'<p class="story">当天有 <b>{num(no_data_n, 0)}</b> 只股票没有取到数据，常见原因是停牌或当天没有成交；'
        '具体是哪些股票、报告给出的原因，都放在技术细节里。</p>'
    )
    if jgate_blocking:
        reason_text = "、".join(dict.fromkeys(_plain_gate_reason(c) for c in jgate_blocking))
        plain_bits.append(
            f'<p class="story">当天有遇到不能判的情况：{esc(reason_text)}；'
            '页面不会用默认值顶替，具体原因码收在技术细节里。</p>'
        )
    if JG.REASON_NOT_APPLICABLE in jgate_codes:
        plain_bits.append(
            '<p class="story">还有一项历史资料不适用，已如实记录，'
            '没有用现在的资料硬当历史资料。</p>'
        )
    if cc is not None:
        plain_bits.append(
            f'<p class="story">两个数据来源的核对记录在最新日报里：当天核对 <b>{num(cc.get("checked_ths_rows"), 0)}</b> 只，'
            f'改用备用来源 <b>{num(cc.get("switched_to_tencent_n"), 0)}</b> 只，'
            f'仍未对上 <b>{num(cc.get("unresolved_n"), 0)}</b> 只；上面的价格修复笔数来自另一份修复报告，算法不同、不混用。</p>'
        )
    else:
        plain_bits.append(
            f'<p class="story">最新一份日报（{esc(str(rep.get("date") or UNKNOWN))}）没有记录两个数据来源互相核对的汇总，'
            '所以当天有多少只改用另一个来源、多少只还没核对完，这里只能显示<b>查不到</b>。'
            '上面的价格修复笔数是另一份修复报告的数字，不能拿来代替这两个数。</p>'
        )
    plain_bits.append(
        '<p class="meaning">交易日当天的完整数据通常要到晚上 11 点以后才能整理好；如果数据没有通过检查，页面会保留“查不到”，不会用旧数据或猜测补齐。</p>'
    )
    plain_html = "".join(plain_bits)
    return plain_section(
        "health", "今天的数据靠不靠谱", plain_html, tech_body,
        sub="先给白话结论；原来的比例、数量、备份位置和定时任务说明都完整收在技术细节里。",
        tech_summary="展开查看数据检查的完整数字、明细与来源"
    )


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

BENCHMARK_PLAIN_NAMES = {
    "H00300": "沪深300指数（含分红再投入）",
    "H00922": "中证红利指数（含分红再投入）",
    "H00985": "另一只比较指数（含分红再投入）",
}


def _benchmark_plain_name(code: Any) -> str:
    return BENCHMARK_PLAIN_NAMES.get(str(code), "基准指数")


def _v2_holding_cards(st: dict[str, Any]) -> str:
    v2 = st["v2"]
    pos = v2.get("positions") or []
    if not st["exists"]:
        return '<div class="plain-note">当前没有正式账本，所以没有可展示的真实持仓。</div>'
    if not pos:
        return '<div class="plain-ok">账本显示这一半当前没有持有股票，现金和市值以账本记录为准。</div>'
    cards = []
    for p in pos:
        code = p.get("code") or UNKNOWN
        name = p.get("name") or UNKNOWN
        weight = _w(p.get("weight")) if p.get("weight") is not None else UNKNOWN
        mv = money_compact(p.get("mv")) if p.get("mv") is not None else UNKNOWN
        cards.append(
            f'<div class="holding"><div class="hn">{esc(name)} <span class="legend-note">{esc(code)}</span></div>'
            f'<div class="hm">占这一半资金约 <b>{esc(weight)}</b>；持仓市值约 <b>{esc(mv)}</b>。'
            f'这样分散后，单只股票出问题时，对这一半资金的直接影响大致就是这个比例。</div></div>'
        )
    return f'<div class="holding-list">{"".join(cards)}</div>'


def _plain_v2(ctx: dict[str, Any]) -> str:
    st = ctx["state"]
    v2 = st["v2"]
    vt = ((ctx["trial"] or {}).get("v2_trial") or {})
    parts = [
        '<p class="story">这一半用 <b>5,000 万元</b>模拟资金，按事先定好的规则挑选一批经营、价格和分红等条件合格的公司，'
        '尽量分散持有；正常情况下，每个季度最后一个交易日换一次股票。它只是模拟记账，不会自动下单。</p>'
    ]

    if st["exists"] and not st.get("error"):
        n = len(v2.get("positions") or [])
        mv = money_compact(v2.get("mv")) if v2.get("mv") is not None else UNKNOWN
        cash = money_compact(v2.get("cash")) if v2.get("cash") is not None else UNKNOWN
        date_text = _valuation_date_plain(ctx)
        parts.append(
            f'<p class="story">{esc(date_text)}这一半记录了 <b>{n}</b> 只持仓，'
            f'股票市值约 <b>{mv}</b>，现金约 <b>{cash}</b>。</p>'
        )
        parts.append(_missing_plain_html(v2, "这一半"))
        parts.append(_v2_holding_cards(st))
        if v2.get("ret") is not None:
            parts.append(f'<p class="story">账本记录的累计收益率为 <b>{pct_from_number(v2.get("ret"))}</b>。</p>')
        else:
            parts.append(f'<p class="story">这一半的累计收益在账本中{miss_span()}，不用历史回测数字代替。</p>')
        bench = v2.get("benchmarks") or []
        readable = [b for b in bench if b.get("ret") is not None]
        if readable:
            bbits = "；".join(
                f'{_benchmark_plain_name(b.get("code"))} {pct_from_number(b.get("ret"))}' for b in readable
            )
            parts.append(f'<p class="story">账本中的比较参照结果：{esc(bbits)}。这里的指数会把分红再投入也算进去，所以和普通行情软件看到的价格指数不完全一样。</p>')
        else:
            parts.append('<p class="story">账本还没有填入比较参照结果，所以现在不能说真实模拟盘比沪深300指数（含分红再投入）好还是差。</p>')
    else:
        parts.append(
            '<p class="story">正式账本还没有生成，所以这一半<b>现在持有哪些股票、值多少钱、累计赚亏多少，都查不到</b>。'
            '按最初约定，这一半从5,000万元现金、0只股票开始，但起始现金不是收益。</p>'
        )
        if vt:
            selected_n = num(vt.get("selected_n"), 0)
            hard_n = num(vt.get("hard_pass_n"), 0)
            score_n = num(vt.get("score_ge_60_n"), 0)
            weight = _w(vt.get("target_weight")) if vt.get("target_weight") is not None else UNKNOWN
            first = (vt.get("target_list") or [{}])[0]
            target_value = money_compact(first.get("target_value")) if isinstance(first, dict) else UNKNOWN
            parts.append(
                f'<div class="say">最近一次规则演练发生在12月22日，当天没有成交。规则先筛掉不合格的公司，剩下 <b>{hard_n}</b> 只；'
                f'其中打分达到60分及以上的有 <b>{score_n}</b> 只；最后挑出 <b>{selected_n}</b> 只，'
                f'计划每只买 <b>{weight}</b>，约 <b>{target_value}</b>。这相当于把鸡蛋分到多个篮子里：'
                '任何一只出事，最多直接影响这一半约3.33%。<b>这只是演练候选，不是当前持仓，也不是买入指令。</b></div>'
            )
            structure_card = _v2_structure_card(vt)
            if structure_card:
                parts.append(structure_card)
        parts.append(
            '<div class="plain-warn">记录里写过2026年12月24日是一次经确认的初始化建仓例外，'
            '但当前环境没有正式账本，无法确认它是否已经成交、成交了什么；页面不会替系统补记这次操作。</div>'
        )

    next_day = ctx.get("next_v2_event")
    signal_day = ctx.get("v2_signal")
    if next_day:
        parts.append(
            f'<p class="story">下一次常规换股安排在 <b>{esc(_cn_date(next_day))}</b>；'
            f'需要 <b>{esc(_cn_date(signal_day))}</b> 收盘后的完整数据，通常要到当天晚上11点以后才能核对完成。'
            '如果数据不完整，系统不会用猜测补齐。</p>'
        )
    return "".join(parts)


def render_v2(ctx: dict[str, Any]) -> str:
    st = ctx["state"]
    v2 = st["v2"]
    trial = ctx["trial"] or {}
    vt = trial.get("v2_trial") if isinstance(trial.get("v2_trial"), dict) else {}
    out: list[str] = [_ledger_or_trial_banner(ctx, "v2 进攻腿")]

    # ---- 账本层 KPI / 持仓 / 基准 ----
    if st["exists"] and not st.get("error"):
        pos = v2.get("positions", [])
        vd_v2 = v2.get("valuation_date") or st.get("valuation_date")
        lt_v2 = v2.get("last_trade_date") or st.get("last_trade_date")
        miss_n = v2.get("missing_count")
        if miss_n is None:
            miss_n = sum(1 for p in pos if p.get("missing"))
        out.append('<h3>账本记录（paper_trading/state.json）</h3><div class="kpis">' + "".join([
            kpi("持仓只数", num(len(pos), 0)),
            kpi("持仓总市值", money_compact(v2.get("mv")), note=money_exact(v2.get("mv"))),
            kpi("现金", money_compact(v2.get("cash")), note=money_exact(v2.get("cash"))),
            kpi("腿总净值", money_compact(v2.get("nav")), note=money_exact(v2.get("nav"))),
            kpi("累计收益", pct_from_number(v2.get("ret")) if v2.get("ret") is not None else UNKNOWN,
                tone="green" if (v2.get("ret") or 0) > 0 else ("red" if (v2.get("ret") or 0) < 0 else "")),
            kpi("估值日（收盘）", f"{_cn_md(vd_v2)}收盘" if vd_v2 else UNKNOWN,
                note=f"价格来源日期 {vd_v2 or UNKNOWN}"),
            kpi("最后成交日", _cn_md(lt_v2) if lt_v2 else UNKNOWN,
                note=f"最后一笔成交 {lt_v2 or UNKNOWN}"),
            kpi("缺价只数", num(miss_n, 0), tone="amber" if miss_n else "",
                note="查不到当日收盘价的持仓只数"),
            kpi("下一常规调仓日", ctx.get("next_v2_event") or UNKNOWN,
                note=f'信号/所需数据日 {ctx.get("v2_signal") or UNKNOWN}'),
        ]) + "</div>")
        if v2.get("has_valuation") or "previous_positions_value" in v2 or st.get("has_valuation"):
            reval_rows = [
                ["估值日", vd_v2 or UNKNOWN],
                ["最后成交日", lt_v2 or UNKNOWN],
                ["重估前持仓市值（元）", money(v2.get("previous_positions_value"))],
                ["重估后持仓市值（元）", money(v2.get("mv"))],
                ["差额（元）", money(v2.get("positions_value_change_amount"))],
                ["个股价格变动合计（元）", money(v2.get("price_change_sum"))],
                ["差额是否全部由价格变动解释",
                 "是" if v2.get("explained_by_price_change") else ("否" if v2.get("explained_by_price_change") is False else UNKNOWN)],
                ["持仓数量/成本/成交是否变动", "否（本次只改市值与净值口径）"],
            ]
            out.append(details_table(
                "重估前后对照（点击展开）：估值日 vs 最后成交日、差额与个股价格变动合计",
                ["项目", "值"], reval_rows, min_width=560))
        if pos:
            rows = [[p.get("code") or UNKNOWN, p.get("name") or UNKNOWN, _w(p.get("weight")),
                      money(p.get("mv")), num(p.get("shares"), 0),
                      (f"{UNKNOWN}（缺 {_cn_md(p.get('missing_date') or vd_v2)} 收盘）"
                       if p.get("missing") else num(p.get("price"), 4))] for p in pos]
            out.append(table(["代码", "名称", "权重", "市值（元）", "股数", "最新价"], rows,
                             min_width=620, numeric_cols=(2, 3, 4, 5)))
        else:
            out.append(_empty_state_card("账本中 v2 腿当前 0 只持仓（空仓）",
                                         ["positions 为空；现金/市值以上方账本字段为准，字段缺失显示查不到。"]))
        v2_missing = v2.get("missing") or []
        if v2_missing:
            out.append(f'<div class="warn"><b>缺当日收盘价 {len(v2_missing)} 只（不能判）：</b>'
                       '不用旧价或估算顶替；其他持仓照常重估，总市值/总净值标查不到。</div>')
            miss_rows = [[m.get("code") or UNKNOWN, m.get("name") or UNKNOWN,
                          m.get("missing_date") or UNKNOWN, m.get("missing_field") or UNKNOWN,
                          m.get("reason_code") or JG.REASON_PRIMARY_INDICATOR_MISSING,
                          m.get("reason") or ""] for m in v2_missing if isinstance(m, dict)]
            out.append(table(["代码", "名称", "缺失日期", "缺失项", "原因码", "说明"], miss_rows,
                             min_width=760))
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
            kpi("基准 H00300 / H00922",
                (f'{_raw_levels_index_close(C.START_DATE).get("H00300_total_return", UNKNOWN):.2f} / '
                 f'{_raw_levels_index_close(C.START_DATE).get("H00922_total_return", UNKNOWN):.2f}')
                if {"H00300_total_return", "H00922_total_return"} <= set(_raw_levels_index_close(C.START_DATE))
                else UNKNOWN,
                note=(f'来自 raw_levels.csv {C.START_DATE} 收盘；账本 baseline_value 仍为 null（state.json 未生成）')),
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

    v2_gate_rows: list[list[Any]] = []
    if isinstance(vt.get("judgment_gate"), dict) and vt["judgment_gate"].get("status") == JG.STATUS_CANNOT_JUDGE:
        g = vt["judgment_gate"]
        v2_gate_rows.append(["日级", g.get("reason_code"), g.get("reason_label"), g.get("reason")])
    for g in vt.get("applicability_gates") or []:
        if isinstance(g, dict):
            v2_gate_rows.append([g.get("scope") or "适用性", g.get("reason_code"),
                                 g.get("reason_label"), g.get("reason")])
    for g in vt.get("stock_judgment_gates") or []:
        if isinstance(g, dict):
            v2_gate_rows.append([g.get("code") or "个股", g.get("reason_code"),
                                 g.get("reason_label"), g.get("reason")])
    if v2_gate_rows:
        out.append(details_table(
            f"不能判闸门（{len(v2_gate_rows)} 项；原因码与原因原文，点击展开）",
            ["范围", "原因码", "类型", "原因"], v2_gate_rows, min_width=720))

    return plain_section(
        "v2", "进攻策略：选一批公司，分散持有", _plain_v2(ctx), "".join(out),
        sub="先用大白话说清买什么、持有什么、何时换；完整候选、图表和来源收在技术细节里。",
        tech_summary="展开查看进攻策略的账本、30只演练候选、图表与原始数字"
    )


# ---------------------------------------------------------------------------
# A 防守腿
# ---------------------------------------------------------------------------

def _a_current_avg(ctx: dict[str, Any]) -> tuple[Any, str]:
    st = ctx["state"]
    if st["exists"] and not st.get("error"):
        gate = st["a"].get("gate") or {}
        if (st["a"].get("judgment") == "数据不全、不能判"
                or gate.get("status") == JG.STATUS_CANNOT_JUDGE):
            code = st["a"].get("reason_code") or gate.get("reason_code")
            return None, "账本记录：数据不全、不能判" + (
                f"（{_plain_gate_reason(code)}）" if code else "")
        if st["a"].get("avg") is not None:
            return st["a"].get("avg"), "账本记录"
    at = ((ctx["trial"] or {}).get("a_trial") or {})
    return at.get("avg_cheapness"), "12月22日规则演练记录"


def _plain_distance_rows(avg: Any) -> str:
    if not isinstance(avg, (int, float)):
        return '<p class="story">当前价格位置查不到，所以距离买入线还差多少也不能计算。</p>'
    levels = [
        (40.0, "第一次买入线", "到这条线以上时，规则默认继续等；跌破后才进入第一次买入判断。"),
        (30.0, "第二档加仓线", "比第一次买入更便宜时，规则允许按阶梯增加配置。"),
        (20.0, "第三档加满线", "到这条线附近，防守策略的权益比例达到阶梯上限附近。"),
    ]
    rows = []
    for threshold, label, explain in levels:
        gap = float(avg) - threshold
        if gap > 0:
            state_text = f"现在比这条线高 {gap:.2f} 个百分点，还没有到"
            tone = "amber" if threshold == 40.0 else ""
        else:
            state_text = f"现在已经比这条线低 {-gap:.2f} 个百分点；是否成交仍以评估日规则和账本为准"
            tone = "green"
        rows.append(
            f'<div class="distrow {tone}"><div class="dist-main">'
            f'<span class="dist-label">{esc(label)} <em>{threshold:.0f}%</em></span>'
            f'<span class="dist-gap dist-sentence">{esc(state_text)}</span></div>'
            f'<div class="dist-sub">{esc(explain)}</div></div>'
        )
    return '<div class="distrows">' + "".join(rows) + "</div>"


def _a_progress_card(avg: Any) -> str:
    """改版 4：A 腿距第一次买入线进度条（当前平均位置对 40% 线；差额只做减法呈现）。"""
    chart = svg_progress_marker(avg, 40.0)
    if isinstance(avg, (int, float)):
        gap = float(avg) - 40.0
        if gap > 0:
            sentence = (f"当前平均价格位置 {float(avg):.2f}%，在第一次买入线 40% 上方，"
                        f"还差 {gap:.2f} 个百分点才到线；在线上方时规则默认继续等。")
        elif gap < 0:
            sentence = (f"当前平均价格位置 {float(avg):.2f}%，已经低于第一次买入线 40% "
                        f"{-gap:.2f} 个百分点；是否成交仍以评估日规则和正式账本为准。")
        else:
            sentence = "当前平均价格位置正好在第一次买入线 40% 上；是否成交以评估日规则和正式账本为准。"
    else:
        sentence = "当前平均价格位置查不到，与第一次买入线的距离也无法计算；不用猜测值顶替。"
    return (
        '<div class="chart-card plain-chart" data-chart-card="a-distance">'
        f'{chart}<p class="cap">{esc(sentence)}</p></div>'
    )


def _v2_structure_card(vt: dict[str, Any]) -> str:
    """改版 4：v2 目标结构横向堆叠条（行业占比 + 现金）。

    无正式账本时，这只是试算目标结构，必须明确标注“非持仓”；缺数据返回空串由外层写查不到。
    """
    iw = vt.get("industry_weights") or {}
    items = sorted(
        ((str(k), float(v)) for k, v in iw.items() if isinstance(v, (int, float))),
        key=lambda kv: -kv[1],
    )
    cash_ratio = vt.get("cash_ratio")
    if isinstance(cash_ratio, (int, float)):
        items.append(("现金", float(cash_ratio)))
    if not items:
        return ""
    note = ("这是 2026年12月22日规则演练的目标分配：30 只候选每只目标约 3.33%，行业按规则分散，"
            "灰色一段是现金。它是演练目标结构，不是当前真实持仓，也不是买入指令；"
            "正式账本还没有建立，真实的行业占比与现金查不到。")
    return (
        '<h3 class="plain-h">演练目标的钱怎么分：行业与现金结构</h3>'
        '<div class="chart-card plain-chart" data-chart-card="v2-structure">'
        + svg_stacked_shares(items)
        + share_legend(items)
        + f'<p class="cap">{esc(note)}</p></div>'
    )


def _a_seat_cards(ctx: dict[str, Any]) -> str:
    st = ctx["state"]
    seats: list[dict[str, Any]] = []
    if st["exists"] and not st.get("error"):
        gate = st["a"].get("gate") or {}
        seats = st["a"].get("positions") or st["a"].get("top4") or []
        if (not seats and st["a"].get("judgment") != "数据不全、不能判"
                and gate.get("status") != JG.STATUS_CANNOT_JUDGE):
            seats = ((ctx["trial"] or {}).get("a_trial") or {}).get("top4") or []
    else:
        seats = ((ctx["trial"] or {}).get("a_trial") or {}).get("top4") or []
    if not seats:
        return '<div class="plain-note">四个重点观察品种的当前位置查不到。</div>'
    cards = []
    for x in seats:
        if not isinstance(x, dict):
            continue
        name = x.get("name") or x.get("asset") or UNKNOWN
        val = x.get("cheapness")
        shown = f"{float(val):.2f}%" if isinstance(val, (int, float)) else UNKNOWN
        substitute = bool(x.get("substitute"))
        note = ("这个品种使用替代观察方法：用近三年从高点跌下来的幅度，换算成过去五年里的位置来辅助判断，不是主要观察方法。"
                if substitute else "这个数字表示它当前价格在过去五年贵贱程度中的位置，越低通常代表越便宜。")
        cards.append(
            f'<div class="holding"><div class="hn">{esc(name)}</div>'
            f'<div class="hm">当前位置约 <b>{esc(shown)}</b>。{esc(note)}</div></div>'
        )
    return f'<div class="holding-list">{"".join(cards)}</div>'


def _plain_a(ctx: dict[str, Any]) -> str:
    st = ctx["state"]
    at = ((ctx["trial"] or {}).get("a_trial") or {})
    avg, avg_source = _a_current_avg(ctx)
    parts = [
        '<p class="story">这一半也使用 <b>5,000 万元</b>模拟资金。它不主要挑选单只股票，而是等沪深300、中证1000、红利、成长等大类资产变得更便宜，'
        '再按阶梯买成几个“席位”。每月第一个交易日检查一次；不是每天操作。</p>',
        '<p class="story">这里说的“价格位置”，是把现在的贵贱程度放到过去五年里比较：<b>0% 接近五年最便宜的一端，100% 接近五年最贵的一端，数字越低代表越便宜</b>。'
        '规则第一次出手要看整体平均位置是否降到 <b>40%</b>。</p>',
    ]

    if st["exists"] and not st.get("error"):
        tier = st["a"].get("tier")
        cash = money_compact(st["a"].get("cash")) if st["a"].get("cash") is not None else UNKNOWN
        value = money_compact(st["a"].get("leg_value")) if st["a"].get("leg_value") is not None else UNKNOWN
        tier_text = num(tier, 0) if tier is not None else UNKNOWN
        date_text = _valuation_date_plain(ctx)
        parts.append(
            f'<p class="story">{esc(date_text)}'
            f'当前阶梯档位是 <b>{tier_text}</b>（0档表示尚未第一次买入）；这一半持仓约值 <b>{value}</b>，现金约 <b>{cash}</b>。'
            f'账本记录的平均价格位置为 <b>{pct_from_number(avg) if isinstance(avg, (int, float)) else UNKNOWN}</b>（{esc(avg_source)}）。</p>'
        )
        parts.append(_missing_plain_html(st["a"], "这一半"))
        gate = st["a"].get("gate") or {}
        if (st["a"].get("judgment") == "数据不全、不能判"
                or gate.get("status") == JG.STATUS_CANNOT_JUDGE):
            miss_names = "、".join(
                str(m.get("name") or m.get("asset") or "")
                for m in (st["a"].get("missing_primary") or []) if isinstance(m, dict)
            )
            reason_code = st["a"].get("reason_code") or gate.get("reason_code")
            parts.append(
                f'<div class="plain-warn"><b>数据不全、不能判：</b>{esc(miss_names)} 这次退出排名，'
                f'原因是{esc(_plain_gate_reason(reason_code))}；'
                '本次不建仓，也不拿缺数据的排名硬凑档位；缺的是哪个指标、哪一天，完整列在下方技术明细里。</div>'
            )
    else:
        parts.append(
            f'<div class="say">正式账本还没有生成。最近一次可核对的位置来自 <b>{esc(avg_source)}</b>：'
            f'平均价格位置是 <b>{pct_from_number(avg) if isinstance(avg, (int, float)) else UNKNOWN}</b>。'
            '当时这一半还没有持仓，5,000万元记录为现金；今天是否已经按一次性初始化安排成交，要等正式账本确认。</div>'
        )

    parts.append('<h3 class="plain-h">四个重点观察品种现在的位置</h3>' + _a_seat_cards(ctx))
    parts.append('<h3 class="plain-h">离第一次买入线还有多远</h3>'
                 + _a_progress_card(avg) + _plain_distance_rows(avg))
    parts.append(
        '<p class="meaning">上面的距离只描述当前已经发生的快照，不是预测未来会降到多少。'
        '下一次常规检查安排在 <b>' + esc(_cn_date(ctx.get("next_a_event"))) + '</b>，'
        '需要 <b>' + esc(_cn_date(ctx.get("a_signal"))) + '</b> 的月末数据重新计算；到那时以规则判定和正式账本为准。</p>'
    )
    if at.get("basis_label"):
        parts.append('<p class="meaning">说明：四个品种里，成长品种使用了另一套近似观察方法，所以这是“主方法加替代方法”的混合观察结果；'
                     '替代方法和主方法的数字不会被当成同一种指标混用。原始方法名称保留在下方技术细节里。</p>')
    return "".join(parts)


def render_a(ctx: dict[str, Any]) -> str:
    st = ctx["state"]
    a = st["a"]
    trial = ctx["trial"] or {}
    at = trial.get("a_trial") if isinstance(trial.get("a_trial"), dict) else {}
    abt = ctx["abt"] or {}
    out: list[str] = [_ledger_or_trial_banner(ctx, "A 防守腿")]

    if st["exists"] and not st.get("error"):
        pos = a.get("positions", [])
        vd_a = a.get("valuation_date") or st.get("valuation_date")
        lt_a = a.get("last_trade_date") or st.get("last_trade_date")
        miss_a = a.get("missing_count")
        if miss_a is None:
            miss_a = sum(1 for p in pos if p.get("missing"))
        out.append("<h3>账本记录（paper_trading/state.json）</h3><div class=\"kpis\">" + "".join([
            kpi("当前档位", num(a.get("tier"), 0) if a.get("tier") is not None else UNKNOWN),
            kpi("平均分位", pct_from_number(a.get("avg")) if a.get("avg") is not None else UNKNOWN),
            kpi("A 内持仓市值", money_compact(a.get("leg_value")), note=money_exact(a.get("leg_value"))),
            kpi("A 内现金", money_compact(a.get("cash")), note=money_exact(a.get("cash"))),
            kpi("A 预算", money_compact(a.get("budget")), note=money_exact(a.get("budget"))),
            kpi("估值日（收盘）", f"{_cn_md(vd_a)}收盘" if vd_a else UNKNOWN,
                note=f"价格来源日期 {vd_a or UNKNOWN}"),
            kpi("最后成交日", _cn_md(lt_a) if lt_a else UNKNOWN,
                note=f"最后一笔成交 {lt_a or UNKNOWN}"),
            kpi("缺价只数", num(miss_a, 0), tone="amber" if miss_a else "",
                note="查不到当日收盘价的持仓只数"),
            kpi("下次评估日", a.get("eval_date") or ctx.get("next_a_event") or UNKNOWN),
        ]) + "</div>")
        if "previous_positions_value" in a or "has_valuation" in st:
            reval_rows = [
                ["估值日", vd_a or UNKNOWN],
                ["最后成交日", lt_a or UNKNOWN],
                ["重估前持仓市值（元）", money(a.get("previous_positions_value"))],
                ["重估后持仓市值（元）", money(a.get("leg_value"))],
                ["差额（元）", money(a.get("positions_value_change_amount"))],
                ["品种价格变动合计（元）", money(a.get("price_change_sum"))],
                ["差额是否全部由价格变动解释",
                 "是" if a.get("explained_by_price_change") else ("否" if a.get("explained_by_price_change") is False else UNKNOWN)],
                ["持仓数量/成本/成交是否变动", "否（本次只改市值与净值口径）"],
            ]
            out.append(details_table(
                "A 腿重估前后对照（点击展开）：估值日 vs 最后成交日、差额与品种价格变动合计",
                ["项目", "值"], reval_rows, min_width=560))
        if pos:
            rows = [[p.get("name") or p.get("asset") or UNKNOWN, p.get("asset") or UNKNOWN,
                     pct_from_number(p.get("cheapness")) if p.get("cheapness") is not None else UNKNOWN,
                     p.get("basis") or UNKNOWN, "是" if p.get("substitute") else "否",
                     _w(p.get("weight")),
                     (f"{UNKNOWN}（缺 {_cn_md(p.get('missing_date') or vd_a)} 收盘）"
                      if p.get("missing") else money(p.get("mv")))] for p in pos]
            out.append(table(["品种", "代码", "分位", "口径", "替代指标", "权重", "市值(元)"], rows,
                             min_width=700, numeric_cols=(2, 5, 6)))
        a_missing = a.get("missing") or []
        if a_missing:
            out.append(f'<div class="warn"><b>缺当日收盘价 {len(a_missing)} 只（不能判）：</b>'
                       '不用旧价或估算顶替；其他持仓照常重估，A 腿市值/净值标查不到。</div>')
            a_miss_rows = [[m.get("code") or UNKNOWN, m.get("name") or UNKNOWN,
                            m.get("missing_date") or UNKNOWN, m.get("missing_field") or UNKNOWN,
                            m.get("reason_code") or JG.REASON_PRIMARY_INDICATOR_MISSING,
                            m.get("reason") or ""] for m in a_missing if isinstance(m, dict)]
            out.append(table(["代码", "名称", "缺失日期", "缺失项", "原因码", "说明"], a_miss_rows,
                             min_width=760))
        gate = a.get("gate") or {}
        if (a.get("judgment") == "数据不全、不能判"
                or gate.get("status") == JG.STATUS_CANNOT_JUDGE):
            miss_rows = [[m.get("name") or m.get("asset"), m.get("asset"),
                          m.get("missing_indicator"), m.get("missing_date"),
                          "是" if m.get("exit_ranking") else "否", m.get("note") or ""]
                         for m in (a.get("missing_primary") or []) if isinstance(m, dict)]
            reason_code = a.get("reason_code") or gate.get("reason_code")
            reason_label = gate.get("reason_label") or JG.REASON_LABELS.get(reason_code, "")
            reason = a.get("reason") or gate.get("reason") or ""
            out.append(f'<div class="warn"><b>数据不全、不能判：</b>原因码 <b>{esc(str(reason_code or UNKNOWN))}</b>'
                       f'（{esc(str(reason_label or UNKNOWN))}）：{esc(str(reason or UNKNOWN))}；'
                       '该品种退出排名，不产出档位与数量，本档不建仓；明细如下。</div>')
            out.append(table(["品种", "代码", "缺失指标", "缺失日期", "退出排名", "说明"], miss_rows,
                             min_width=760))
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

        a_trial_gate = at.get("judgment_gate") if isinstance(at.get("judgment_gate"), dict) else {}
        a_trial_cannot = (at.get("reason_code") is not None
                          or a_trial_gate.get("status") == JG.STATUS_CANNOT_JUDGE)
        trial_tier_display = (num(at.get("tier"), 0) if at.get("tier") is not None else UNKNOWN)
        trial_tier_note = at.get("tier_note") or ""
        if a_trial_cannot:
            trial_tier_display = "不能判（不产出档位）"
            trial_tier_note = f"原因码 {at.get('reason_code') or a_trial_gate.get('reason_code') or UNKNOWN}"
        a_trial_reason_warn = ""
        if a_trial_cannot:
            a_trial_reason_warn = (
                f'<div class="warn"><b>数据不全、不能判：</b>原因码 <b>'
                f'{esc(str(at.get("reason_code") or a_trial_gate.get("reason_code") or UNKNOWN))}</b>'
                f'（{esc(str(a_trial_gate.get("reason_label") or UNKNOWN))}）：'
                f'{esc(str(at.get("reason") or a_trial_gate.get("reason") or UNKNOWN))}；'
                '不产出档位与数量，本档不建仓。</div>')
        out.append(f"""
<h3>最近分位快照：{esc(at.get("data_as_of", "2026-12-22"))}（一次性初始化试算，非 2027-01-04 常规评估信号）</h3>
<div class="kpis">
  {kpi("快照档位", trial_tier_display,
       tone="amber" if at.get("tier") == 0 else ("red" if a_trial_cannot else "blue"),
       note=esc(trial_tier_note))}
  {kpi("平均便宜度分位", pct_from_number(avg, 2), tone="amber",
       note=f'可排名品种 {num(at.get("rankable_count"), 0)} 个')}
  {kpi("A 预算", money_compact(at.get("a_budget")), note=money_exact(at.get("a_budget")))}
  {kpi("A 内市值 / 现金",
       f'{money_compact(at.get("a_leg_value"))} / {money_compact(at.get("a_budget_cash"))}',
       note=f'{money_exact(at.get("a_leg_value"))}；{money_exact(at.get("a_budget_cash"))}',
       tone="green" if (at.get("a_leg_value") or 0) == 0 else "")}
  {kpi("试算成交", num(at.get("trades_executed"), 0), tone="green")}
</div>
{a_trial_reason_warn}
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

    return plain_section(
        "a", "防守策略：等大类资产变便宜", _plain_a(ctx), "".join(out),
        sub="先解释“价格位置”、现在多少、到哪条线才动手、还差多少；原始图表和月末序列收在技术细节里。",
        tech_summary="展开查看防守策略的席位表、历史位置曲线、规则距离与原始数字"
    )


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
        vd, lt = _valuation_dates(st)
        asof = vd or UNKNOWN
    else:
        total_cap = cs.get("total_capital") or 100_000_000
        mv = cs.get("total_positions_value")
        cash = cs.get("total_cash")
        ret = None
        asof = cs.get("as_of") or "2026-12-22（试算快照）"
        vd = lt = None

    legs = cs.get("legs") or []
    if st["exists"] and not st.get("error") and st["combined"].get("legs"):
        legs = st["combined"].get("legs") or []
    leg_rows = [[x.get("leg"), money(x.get("capital")), x.get("status"),
                 money(x.get("positions_value")), money(x.get("cash")),
                 num(x.get("trades"), 0), num(x.get("real_orders"), 0)] for x in legs if isinstance(x, dict)]

    tech_body = f"""
<div class="kpis">
  {kpi("总模拟资金", money_compact(total_cap),
       note="v2 5,000 万 + A 5,000 万；起始日 2026-12-24（runbook §5.1）；" + money_exact(total_cap))}
  {kpi("两腿合计市值", money_compact(mv),
       note=f"数据口径：{asof}" + (f"；{money_exact(mv)}" if mv is not None else ""))}
  {kpi("两腿合计现金", money_compact(cash), note=money_exact(cash))}
  {kpi("组合累计收益", pct_from_number(ret) if ret is not None else UNKNOWN,
       note="账本无组合收益字段时查不到；不得用两腿回测收益相加")}
  {kpi("估值日（收盘）", f"{_cn_md(vd)}收盘" if vd else UNKNOWN,
       note=f"价格来源日期 {vd or UNKNOWN}")}
  {kpi("最后成交日", _cn_md(lt) if lt else UNKNOWN,
       note=f"最后一笔成交 {lt or UNKNOWN}")}
  {kpi("缺价只数", num(st.get("missing_count") or 0, 0),
       tone="amber" if (st.get("missing_count") or 0) else "",
       note="查不到当日收盘价的持仓只数")}
</div>
<p><span class="b b-blue">只记录，不干预，不设总判据</span>
   <span class="legend-note">两条腿各判各的失败；组合层仅汇总账本、基准与失败观察，不因一条腿失败自动调整另一条腿（runbook 2026-12-23 使用者拍板口径）。</span></p>
{table(["腿", "本金(元)", "状态", "持仓市值(元)", "现金(元)", "成交", "真实委托"], leg_rows,
        min_width=760, numeric_cols=(1, 3, 4, 5, 6)) if leg_rows else ""}
{source_line("docs/paper_trading_runbook_v1.md §组合层口径；docs/paper_trading_trial_run_v2.json（combined_snapshot，2026-12-22 试算）")}
"""
    source_kind = "正式账本" if st["exists"] and not st.get("error") else "12月22日规则演练汇总，不是正式账本"
    asset_text = money_compact(float(mv) + float(cash)) if isinstance(mv, (int, float)) and isinstance(cash, (int, float)) else UNKNOWN
    profit_text = UNKNOWN
    if isinstance(mv, (int, float)) and isinstance(cash, (int, float)):
        diff = float(mv) + float(cash) - float(total_cap)
        if abs(diff) < 0.005:
            profit_text = "暂时没赚也没亏"
        elif diff > 0:
            profit_text = f"账面约赚 {money_compact(diff)}"
        else:
            profit_text = f"账面约亏 {money_compact(abs(diff))}"
    val_block = st.get("valuation") if isinstance(st.get("valuation"), dict) else {}
    val_comb = val_block.get("combined") if isinstance(val_block.get("combined"), dict) else {}
    date_note = _valuation_date_plain(ctx) if st["exists"] and not st.get("error") else ""
    missing_html = ""
    price_move_html = ""
    if st["exists"] and not st.get("error"):
        missing_html = _missing_plain_html(
            {"missing": val_block.get("missing") or [],
             "missing_count": st.get("missing_count") or len(val_block.get("missing") or [])},
            "两条策略合计",
        )
        if (val_comb.get("explained_by_price_change") and vd and lt and str(vd) > str(lt)):
            prev_mv = val_comb.get("previous_total_positions_value")
            cur_mv = val_comb.get("total_positions_value")
            change = val_comb.get("total_positions_value_change_amount")
            price_sum = val_comb.get("price_change_sum")
            if all(isinstance(x, (int, float)) for x in (prev_mv, cur_mv, change, price_sum)):
                word = ("减少" if change < 0 else ("增加" if change > 0 else "没有变化"))
                prev_date = val_block.get("previous_valuation_date") or lt
                price_move_html = (
                    f'<p class="story">从{esc(_cn_md(prev_date))}收盘到{esc(_cn_md(vd))}收盘，'
                    f'两条策略合计持仓市值{word} <b>{esc(money_compact(abs(change)))}</b>'
                    f'（{esc(money(prev_mv))} → {esc(money(cur_mv))}）；'
                    f'逐只股票和品种按收盘价变动合计同样是 <b>{esc(money(price_sum))}</b>，'
                    '期间没有新的买卖，差额全部来自价格变动，不是新交易。</p>'
                )
    plain_html = f"""
<p class="story">整个模拟盘一共准备 <b>1亿元</b>，进攻策略和防守策略各用 <b>5,000万元</b>。这里只把两边的钱合起来展示，不替任何一条策略做决定。</p>
<p class="story">{esc(date_note)}</p>
{missing_html}
{price_move_html}
<div class="plain-facts">
  <div class="plain-fact"><div class="pf-v">{esc(money_compact(mv))}</div><div class="pf-l">两条策略合计持仓市值</div></div>
  <div class="plain-fact"><div class="pf-v">{esc(money_compact(cash))}</div><div class="pf-l">两条策略合计现金</div></div>
  <div class="plain-fact"><div class="pf-v">{esc(asset_text)}</div><div class="pf-l">账户资产合计</div></div>
  <div class="plain-fact"><div class="pf-v">{esc(profit_text)}</div><div class="pf-l">相对起始1亿元</div></div>
</div>
<p class="meaning">以上数字来自{esc(source_kind)}；{esc(date_note)}如果正式账本缺失，就不会把演练数字说成今天的实账。</p>
<div class="plain-note"><b>只记录，不干预，不设总判据。</b>两条策略各自按自己的规则判断；一条策略的结果不会自动带动另一条策略买入、卖出或调整。</div>
"""
    return plain_section(
        "combo", "总账：1亿元模拟资金现在怎样", plain_html, tech_body,
        sub="组合层只做汇总展示，不产生买卖动作，也没有一个总的合格或不合格结论。"
    )


# ---------------------------------------------------------------------------
# 明日规则推演模块
# ---------------------------------------------------------------------------

def _segment_short_label(value: Any) -> str:
    """刻度段的短标签（与体温模块同一组分界；只做呈现，不参与任何判定）。"""
    if not isinstance(value, (int, float)):
        return UNKNOWN
    v = float(value)
    if v < MT.BUCKET_COLD_MAX:
        return "偏冷"
    if v <= MT.BUCKET_HOT_MIN:
        if v < 50:
            return "中性·偏凉"
        if v > 50:
            return "中性·偏热"
        return "中性"
    return "偏热"


def derive_next_day_brief(ctx: dict[str, Any], doc: dict[str, Any] | None = None) -> dict[str, Any]:
    """改版 3：依据已加载的交易日历与市场体温数据，推演明天的三分支结论。

    分支只有三种：
      event   —— 明天有规则事件（季末调仓 / 月初评估），说明是什么；
      watch   —— 需要留意（日历未覆盖，或最新可算数据落后于页面日期），说明留意什么；
      nothing —— 没有要做的事（休市无事件，或开市但无规则事件且数据为最新）。

    纪律：只归纳规则日历与已有数据，不新增买卖判据、不预测涨跌；
    体温升降、量能高低、所处区间都是描述性事实，不触发任何买卖动作。
    """
    if doc is None:
        doc = ctx.get("market_temperature")
    tomorrow = ctx.get("tomorrow")
    wd = ctx.get("tomorrow_weekday") or UNKNOWN
    t_td = ctx.get("t_is_td")
    has_v2 = bool(ctx.get("tomorrow_v2_event"))
    has_a = bool(ctx.get("tomorrow_a_event"))

    # ---- 事实 1：明天是不是交易日（来自 trading_calendar_2026/2027）----
    if t_td is True:
        day_v, day_l = "开市", f"{_cn_date(tomorrow)} 周{wd}，是交易日"
    elif t_td is False:
        day_v, day_l = "休市", f"{_cn_date(tomorrow)} 周{wd}，股市不开市"
    else:
        day_v, day_l = UNKNOWN, f"{_cn_date(tomorrow)} 周{wd}，交易日历没有覆盖这一天"

    # ---- 事实 2：明天有没有规则事件（季末最后交易日 / 每月首个交易日）----
    event_names: list[str] = []
    if has_v2:
        event_names.append("进攻策略的季末调仓日（3、6、9、12 月最后一个交易日按规则换股）")
    if has_a:
        event_names.append("防守策略的月初评估日（每月首个交易日检查价格位置）")
    if event_names:
        event_v, event_l = "有规则事件", "；".join(event_names)
    else:
        event_v, event_l = "无规则事件", "明天不是季末调仓日，也不是月初评估日"

    # ---- 事实 3/4/5：体温较上一可算日升降、当前区间、量能相对近 20 日平均高低 ----
    move_v, move_l = UNKNOWN, "体温较上一可算日的升降查不到（历史温度序列缺失）"
    seg_v, seg_l = UNKNOWN, f"当前温度{UNKNOWN}，无法判断处在哪一段"
    vol_v, vol_l = UNKNOWN, "量能相对近 20 日平均的高低查不到（成交额序列缺失）"
    latest_t_value: Any = None
    if isinstance(doc, dict):
        hist = doc.get("history20") or {}
        rows = hist.get("rows") or []
        if len(rows) >= 2:
            r_now, r_prev = rows[-1], rows[-2]
            tn, tp = r_now.get("temperature"), r_prev.get("temperature")
            if isinstance(tn, (int, float)) and isinstance(tp, (int, float)):
                delta = float(tn) - float(tp)
                if delta > 0:
                    move_v = "升温"
                    move_l = (f"最新 {float(tn):.1f} 分，较上一可算日（{r_prev.get('date')}）"
                              f"升温 {delta:.2f} 分（{r_prev.get('date')} {float(tp):.1f} 分 → "
                              f"{r_now.get('date')} {float(tn):.1f} 分）")
                elif delta < 0:
                    move_v = "降温"
                    move_l = (f"最新 {float(tn):.1f} 分，较上一可算日（{r_prev.get('date')}）"
                              f"降温 {-delta:.2f} 分（{r_prev.get('date')} {float(tp):.1f} 分 → "
                              f"{r_now.get('date')} {float(tn):.1f} 分）")
                else:
                    move_v = "持平"
                    move_l = (f"最新 {float(tn):.1f} 分，与上一可算日（{r_prev.get('date')}）持平")
        latest_t = ((doc.get("latest") or {}).get("temperature") or {})
        latest_t_value = latest_t.get("value")
        if isinstance(latest_t_value, (int, float)):
            seg_v = _segment_short_label(latest_t_value)
            seg_l = _mt_segment_sentence(latest_t_value)
        bars = hist.get("volume_bars") or {}
        vals = bars.get("turnover_yuan") or []
        mean = bars.get("mean20_yuan")
        if vals and isinstance(mean, (int, float)) and float(mean) != 0.0:
            last_v = float(vals[-1])
            pct = (last_v / float(mean) - 1.0) * 100.0
            if pct > 0:
                vol_v = "偏高"
                vol_l = f"最新一天成交额比近 20 日平均偏高 {pct:.1f}%（{money_compact(last_v)} 对 {money_compact(float(mean))}）"
            elif pct < 0:
                vol_v = "偏低"
                vol_l = f"最新一天成交额比近 20 日平均偏低 {-pct:.1f}%（{money_compact(last_v)} 对 {money_compact(float(mean))}）"
            else:
                vol_v = "持平"
                vol_l = f"最新一天成交额与近 20 日平均持平（{money_compact(last_v)}）"

    facts = [
        {"v": day_v, "l": day_l},
        {"v": event_v, "l": event_l},
        {"v": move_v, "l": move_l},
        {"v": seg_v, "l": seg_l},
        {"v": vol_v, "l": vol_l},
    ]

    # ---- 三分支结论：事件优先；日历查不到次之；开市无事件时再看数据是否落后 ----
    notes: list[str] = []
    if event_names:
        branch = "event"
        tag = "有规则事件"
        headline = "明天有按规则排到的事项：" + "；".join(event_names) + "。"
        notes.append("按既有规则准备对应日期的数据与信号；本页只做日历和规则推演，不代下单。")
    elif t_td is None:
        branch = "watch"
        tag = "需要留意"
        headline = "明天是否开市查不到，暂时无法完成规则推演。"
        notes.append("交易日历没有覆盖明天；在日历补齐前，不能判断明天有没有安排，本页不猜测。")
    else:
        stale = False
        stale_detail = ""
        if isinstance(doc, dict):
            target = doc.get("date")
            latest_date = (doc.get("latest") or {}).get("date")
            as_of = ctx.get("as_of")
            cal = ctx.get("cal")
            asof_td = cal.is_trading_day(as_of) if cal is not None and hasattr(cal, "is_trading_day") else None
            # 页面日期本身是交易日（或日历查不到）却没有当日完整温度 -> 数据落后，需要留意补齐
            if target and latest_date and target != latest_date and asof_td is not False:
                stale = True
                vd = (doc.get("latest") or {}).get("volume_date")
                stale_detail = f"体温与量能的最新完整日期停在 {latest_date}"
                if vd and vd != latest_date:
                    stale_detail += f"，成交额最新完整日期为 {vd}"
                stale_detail += ("；晚于该日期的交易日数据尚未通过完整度核对或尚未到达，"
                                 "等数据补齐后数字会更新。本页不估算、不回填、不用旧数据顶替。")
        if stale:
            branch = "watch"
            tag = "需要留意"
            headline = "明天没有规则事件，但最新市场体温数据还没补齐，需要留意数据更新。"
            notes.append(stale_detail)
            if t_td is False:
                notes.append("明天本身休市、没有交易；这里留意的是数据补齐，不是要做交易动作。")
        else:
            branch = "nothing"
            tag = "没有要做的事"
            if t_td is False:
                headline = "明天休市，没有交易，也没有规则事件，没有要做的事。"
            else:
                headline = "明天开市，但没有规则事件；按现有规则没有要做的事，持仓不动。"
            notes.append("体温与量能只描述市场冷热，不进入任何买卖判断；这是按规则推演，不预测涨跌。")

    return {"branch": branch, "tag": tag, "headline": headline, "facts": facts, "notes": notes}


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
    tech_body = f"""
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
"""
    action_answer, action_meaning = _tomorrow_plain(ctx)
    brief = derive_next_day_brief(ctx)
    fact_cards = "".join(
        f'<div class="f" data-deduce-fact><div class="fv">{esc(fact["v"])}</div>'
        f'<div class="fl">{esc(fact["l"])}</div></div>'
        for fact in brief["facts"]
    )
    deduce_notes = "".join(f'<p class="deduce-note">{esc(note)}</p>' for note in brief["notes"])
    deduce_html = f"""
<div class="chart-card deduce-card" data-deduce-branch="{brief["branch"]}">
  <span class="branch-tag {brief["branch"]}" data-deduce-tag>{esc(brief["tag"])}</span>
  <h3 class="deduce-head" data-deduce-headline>{esc(brief["headline"])}</h3>
  <div class="factstrip">{fact_cards}</div>
  {deduce_notes}
  <div class="deduce-declare">这是按规则推演，不是买卖建议，不预测涨跌。</div>
</div>
"""
    plain_html = f"""
{deduce_html}
<div class="plain-facts">
  <div class="plain-fact"><div class="pf-v">{esc(_cn_date(ctx["tomorrow"]))}</div><div class="pf-l">明天日期，星期{esc(ctx["tomorrow_weekday"])}</div></div>
  <div class="plain-fact"><div class="pf-v">{"开市" if t_td is True else ("休市" if t_td is False else UNKNOWN)}</div><div class="pf-l">明天是否开市</div></div>
  <div class="plain-fact"><div class="pf-v">{"有安排" if ctx["tomorrow_v2_event"] or ctx["tomorrow_a_event"] else "没有安排"}</div><div class="pf-l">明天是否有规则事项</div></div>
</div>
<div class="plain-note"><b>{esc(action_answer)}</b><br>{esc(action_meaning)}</div>
<p class="story">明天的数据通常要到晚上11点以后才能拿全。若关键数据没有通过核对，页面会保留“查不到”，不会用旧数据、猜测或历史快照代替；系统是否等待补跑，以既有运行手册和人工确认为准。</p>
<div class="declare" role="note">{DECLARATION}</div>
"""
    return plain_section(
        "tomorrow", "明天安排：只按规则推演", plain_html, tech_body,
        sub="先看推演结论（没有要做的事 / 需要留意 / 有规则事件）与体温、量能事实；日期、距离减法、数据缺口和规则来源完整收在技术细节里。",
        tech_summary="展开查看日历判定、规则距离、数据到达时间与全部来源"
    )


# ---------------------------------------------------------------------------
# 数据缺口与“查不到”清单
# ---------------------------------------------------------------------------

def render_gaps(ctx: dict[str, Any]) -> str:
    trial = ctx["trial"] or {}
    vt = trial.get("v2_trial") or {}
    cov = vt.get("coverage") or {}
    dm = vt.get("data_missing") or {}
    rep = ctx.get("report") or {}
    cc = rep.get("cross_check") if isinstance(rep.get("cross_check"), dict) else None
    cal_note_2027 = "上交所/深交所 2027 休市公告查不到（截至 2026-12-23），2027 日期为国务院通知+周末规则推算。"

    gaps: list[tuple[str, str, str]] = []
    state_ready = bool(ctx["state"]["exists"] and not ctx["state"].get("error"))
    if not state_ready:
        gaps.append((
            "模拟盘账本 state.json 不存在（未开账）",
            f'路径 {ctx["paths"]["state"]}；持仓、成交、累计收益、基准归一值都没有实测来源，页面一律标“查不到”。'
            "规则起始快照（2026-12-24，两腿各 5,000 万现金）只定义起始口径，不产生收益数字。",
            "paper_trading/config.py PAPER_STATE_PATH；runbook §5.1",
        ))
    else:
        raw_state = ctx["state"].get("raw") or {}
        for item in raw_state.get("disclosures") or []:
            if isinstance(item, dict) and item.get("item") and item.get("detail"):
                gaps.append((f"账本披露：{item['item']}", str(item["detail"]),
                             "state.json disclosures（2026-12-24 初始化建仓）"))
    if cc is None:
        gaps.append((
            f'{rep.get("date") or "最新"} 日报没有 cross_check 段',
            "当日换源只数 switched_to_tencent_n、未解决只数 unresolved_n 查不到；需等待带 cross_check 的日报。"
            "修复报告的 repaired_tencent=485 是“收盘价偏差修复换源”口径，不能顶替 cross_check 指标。",
            f'data/reports/daily_update_{rep.get("date") or ""}.json；docs/daily_repair_20261223_v1.json',
        ))
    gaps += [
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
    tech_body = cards + f"""
<h3>研究结论对应的四项已知限制（完整说明在研究页）</h3>
<ul class="tight">{limits_links}</ul>
<div class="note">缺数据显示“查不到”而不是 0：0 是一个实测值（例如 0 成交、0 失败），
“查不到”表示没有可核对的来源；两者在本页严格区分。</div>
"""
    plain_gap_items = []
    if not state_ready:
        plain_gap_items.append(
            "正式模拟账本还没有建立，所以真实持仓、成交、累计收益和比较指数表现都没有可核对来源；页面不会拿历史回测代替。"
        )
    else:
        plain_gap_items.append(
            "正式模拟账本已经建立：进攻策略在12月24日按规则买入30只股票；防守策略12月23日的平均价格位置是47.88%，"
            "还没降到第一次买入线40%，所以保持现金、没有买入。"
        )
        plain_gap_items.append(
            "防守策略12月23日有部分替代数据：成长用近三年从高点跌下来的幅度，周期和红利用市盈率，"
            "不是各自的首选观察指标；原始说明已写入账本。"
        )
        plain_gap_items.append(
            "进攻策略的佣金按冻结规则是万分之二点五，和这次消息里说的万分之三不一样；"
            "本次按冻结规则记账，两者差多少已写入账本说明。"
        )
    if cc is None:
        plain_gap_items.append(
            f"最新一份日报（{rep.get('date') or '最新'}）缺少“两个数据源互相核对”的专门汇总，"
            "所以当天有多少只改用另一个来源、多少只还没核对完，只能写查不到。"
        )
    plain_gap_items += [
        "下一次季度换股和月度检查要用的是未来日期的数据；这些数据还没产生，不能提前编造。",
        "2027年交易所全年休市公告还没有查到，目前只能按国务院放假安排和周末规则推算，后续要以交易所公告为准。",
        "每晚自动整理数据的任务是否已经挂在生产电脑上，在当前只读环境里查不到，需要到值守电脑上核实。",
        "12月22日规则演练当天存在少量取不到或不完整的数据；这是演练当天的数据情况，不能和12月23日晚间报告混在一起。",
        "旧操作手册里有一处账本存放位置的文字已经过时，和现行程序配置不一致；页面以现行配置为准，旧文字留待文档更新。",
    ]
    plain_html = (
        '<p class="story">这里把所有“现在还不能确认”的事情集中列出。查不到不等于出错，也不会被偷偷填成0或看起来正常的数字。</p>'
        '<ul class="plain-limits">' + "".join(f"<li>{esc(x)}</li>" for x in plain_gap_items) + "</ul>"
        '<p class="meaning">0表示系统确实记录到“没有”，例如0笔成交；查不到表示当前没有可核对的来源。两者不会混用。</p>'
    )
    return plain_section(
        "gaps", "查不到的信息和数据缺口", plain_html, tech_body,
        sub="先看白话清单；每一项的原始记录、存放位置、出处和原文都完整收在技术细节里。",
        tech_summary="展开查看每一项缺口的完整原始记录与出处"
    )


# ---------------------------------------------------------------------------
# 市场体温（只读仪表盘；描述性，不参与任何买卖判断）
# ---------------------------------------------------------------------------

def _mt_signed_change(pct: Any) -> str:
    if pct is None:
        return UNKNOWN
    v = float(pct)
    if v > 0:
        return f"多 {v:.1f}%"
    if v < 0:
        return f"少 {abs(v):.1f}%"
    return "持平"


def _mt_money_plain(v: Any) -> str:
    """白话金额：万亿/亿/万，便于非技术读者直接读。"""
    if v is None:
        return UNKNOWN
    x = float(v)
    if abs(x) >= 1e12:
        return f"{x / 1e12:.2f} 万亿元"
    if abs(x) >= 1e8:
        return f"{x / 1e8:.2f} 亿元"
    return money_compact(x)


def _mt_temperature_plain(t_block: dict[str, Any], dir_block: dict[str, Any]) -> tuple[str, str]:
    if not t_block.get("available") or t_block.get("value") is None:
        return "算不出来。", "历史数据还不够，或者最新一天成交额不完整；这里直接显示查不到，不拿估计值顶替。"
    tval = float(t_block["value"])
    if tval < 100.0 / 3.0:
        label = "偏冷"
    elif tval > 200.0 / 3.0:
        label = "偏热"
    elif tval < 50.0:
        label = "偏凉"
    elif tval > 50.0:
        label = "偏热"
    else:
        label = "不冷不热"
    answer = f"{tval:.1f} 分，{label}。"
    meaning = (
        "这个分数在 0 到 100 之间，越低越冷、越高越热；"
        "把成交额、涨停和跌停的对比、昨天涨停的股票今天还涨不涨、上涨的股票多不多"
        "这四件事放在一起打分。"
    )
    if t_block.get("bucket") == "mid":
        if tval < 50.0:
            meaning += "今天落在中间偏凉的一侧。"
        elif tval > 50.0:
            meaning += "今天落在中间偏热的一侧。"
        else:
            meaning += "今天正好在中间。"
    if dir_block.get("available") and dir_block.get("ret20_pct") is not None:
        ret = float(dir_block["ret20_pct"])
        if abs(ret) < 0.1:
            trend = "基本走平（数值上略跌）" if ret < 0 else ("基本走平（数值上略涨）" if ret > 0 else "基本走平")
        elif ret > 0:
            trend = f"涨了 {abs(ret):.2f}%"
        else:
            trend = f"跌了 {abs(ret):.2f}%"
        meaning += f"同时，沪深300指数（含分红）最近 20 个交易日{trend}。"
    return answer, meaning


def _mt_volume_plain(v_block: dict[str, Any]) -> tuple[str, str]:
    if not v_block.get("available"):
        return "查不到。", "成交额数据不全或历史不够，算不出现在的量；不用成交量或者其他数字顶替。"
    pct = v_block.get("ytd_percentile_ma20")
    n = v_block.get("ytd_percentile_N")
    cnt = v_block.get("ytd_percentile_count_le")
    ma20 = v_block.get("ma20_yuan")
    rel = v_block.get("rel_volume_20_over_250")
    if pct is None:
        return "查不到。", "成交额历史还不够，算不出今年的位置；这里不填默认值。"
    p = float(pct)
    if p <= 20.0:
        answer = "量偏少，处在今年以来的低位。"
    elif p >= 80.0:
        answer = "量偏大，处在今年以来的高位。"
    else:
        answer = "量在中游。"
    bits: list[str] = []
    if ma20 is not None:
        bits.append(f"最近 20 天平均每天成交 {_mt_money_plain(ma20)}")
    if n:
        if cnt is not None:
            if cnt == n:
                bits.append(f"比今年全部 {n} 个交易日都高")
            elif cnt == 0:
                bits.append(f"比今年全部 {n} 个交易日都低")
            else:
                bits.append(f"今年 {n} 个交易日里只有 {cnt} 天不比现在高（位置约 {p:.1f}%）")
        else:
            bits.append(f"今年 {n} 个交易日里的位置约 {p:.1f}%")
    if rel is not None:
        bits.append(f"大约相当于过去 250 天平均的 {float(rel) * 100:.1f}%")
    chg_bits = []
    for k in (5, 20, 60):
        c = v_block.get(f"chg_{k}d_pct")
        if c is not None:
            chg_bits.append(f"比 {k} 个交易日前{_mt_signed_change(c)}")
    if chg_bits:
        bits.append("，".join(chg_bits))
    meaning = "；".join(bits) + "。" if bits else "成交额五项读数已算出。"
    return answer, meaning


def _mt_warning_plain(doc: dict[str, Any], target_date: Any, t_date: Any, v_date: Any,
                      t_block: dict[str, Any], v_block: dict[str, Any]) -> tuple[str, str]:
    notes: list[str] = []
    if target_date and t_date and target_date != t_date:
        notes.append(f"{_cn_date(target_date)} 的数据还不完整或还没到，最新能算的温度停在 {_cn_date(t_date)}")
    if target_date and v_date and target_date != v_date:
        notes.append(f"成交额最新完整的一天是 {_cn_date(v_date)}")
    if not t_block.get("available"):
        answer = "有，温度算不出来。" if not notes else "有要提醒的。"
        return answer, "温度数据还不够或不全，页面直接写查不到，不拿估计值顶替；等数据补齐再看。"
    if not v_block.get("available"):
        return "有，量能查不到。", "成交额数据不全或历史不够，量能这一项先不判断。"
    if notes:
        return "有一句数据提醒。", "；".join(notes) + "。没有别的异常。这套仪表只描述现在有多热闹，不会给出买卖提示。"
    return "没有。", "没有发现需要单独提醒的异常。这套仪表只描述现在有多热闹，不会给出买卖提示。"


def _mt_components_table(t_block: dict[str, Any]) -> str:
    comp = t_block.get("components") or {}
    c1 = comp.get("turnover") or {}
    c2 = comp.get("limit_structure") or {}
    c3 = comp.get("limit_premium") or {}
    c4 = comp.get("breadth") or {}

    s1_raw = c1.get("raw_value_yuan")
    s1_text = (f"{money_exact(s1_raw)}（{money_compact(s1_raw)}；20 个交易日均值）"
               if s1_raw is not None else UNKNOWN)
    s2_raw = c2.get("raw_value")
    if s2_raw is not None and c2.get("den") is not None:
        s2_text = (f"结构值 {num(s2_raw, 6)}（涨停 {num(c2.get('limit_up_n'), 0)} / "
                   f"跌停 {num(c2.get('limit_down_n'), 0)} / 分母 {num(c2.get('den'), 0)}）")
    else:
        s2_text = UNKNOWN
    s3_raw = c3.get("raw_value_pct")
    if s3_raw is not None:
        s3_text = (f"平均涨跌幅 {num(s3_raw, 4)}%（昨日涨停 {num(c3.get('prev_limit_up_n'), 0)} 只，"
                   f"今日用于计算 {num(c3.get('used_n'), 0)} 只）")
    else:
        s3_text = UNKNOWN
    s4_raw = c4.get("raw_value")
    if s4_raw is not None and c4.get("den") is not None:
        s4_text = (f"20 日均值 {num(s4_raw, 7)}（当日上涨 {num(c4.get('adv_n'), 0)} / "
                   f"{num(c4.get('den'), 0)} = {pct_from_fraction(c4.get('adv_share'))}）")
    else:
        s4_text = UNKNOWN
    rows = [
        ["S1 成交额", num(c1.get("percentile"), 2), s1_text,
         "全市场当日有 amount 的个股成交额之和，取 20 个交易日均值；过去 1250 个有效交易日滚动分位"],
        ["S2 涨停结构", num(c2.get("percentile"), 2), s2_text,
         "(涨停家数 − 跌停家数) / 分母；分母为有行情、非 ST、上市满 60 交易日且有前收参考价的股票数"],
        ["S3 涨停溢价", num(c3.get("percentile"), 2), s3_text,
         "昨日涨停股今日平均涨跌幅（%）；今日停牌剔除，除权日按除权参考价"],
        ["S4 上涨家数占比", num(c4.get("percentile"), 2), s4_text,
         "每日上涨家数占比的 20 个交易日均值（含 ST；无前收的新股首日剔除）"],
    ]
    return table(["项目", "当前分位(0-100)", "原始读数", "说明"], rows, min_width=760, numeric_cols=(1,))


def _mt_direction_table(dir_block: dict[str, Any]) -> str:
    rows = [[
        str(dir_block.get("date") or UNKNOWN),
        str(dir_block.get("base_date") or UNKNOWN),
        pct_from_number(dir_block.get("ret20_pct"), 6) if dir_block.get("available") else UNKNOWN,
        {"up": "涨", "down": "跌", "flat": "平"}.get(dir_block.get("sign"), UNKNOWN)
        if dir_block.get("available") else UNKNOWN,
        str(dir_block.get("reason") or "只标注，不进温度"),
    ]]
    return table(["日期", "20 个交易日前", "H00300_total_return 20 日涨跌幅", "符号", "说明"],
                 rows, min_width=760, numeric_cols=(2,))


def _mt_volume_table(v_block: dict[str, Any]) -> str:
    rows: list[list[Any]] = []
    if not v_block.get("date"):
        return f'<p class="src-line">量能：{esc(str(v_block.get("reason") or UNKNOWN))}</p>'
    if v_block.get("ma20_yuan") is not None:
        rows.append(["20 日均成交额", money_exact(v_block.get("ma20_yuan")) + f'（{money_compact(v_block.get("ma20_yuan"))}）', "含当日近 20 个交易日均值"])
    else:
        rows.append(["20 日均成交额", UNKNOWN, str(v_block.get("reason") or "历史不足")])
    rows.append(["250 日均成交额", money_exact(v_block.get("ma250_yuan")) if v_block.get("ma250_yuan") is not None else UNKNOWN, "含当日近 250 个交易日均值"])
    ytd_range = v_block.get("ytd_percentile_range")
    ytd_note = (f'N={v_block.get("ytd_percentile_N")}，区间 {ytd_range[0]}..{ytd_range[1]}，'
                f'<= 当日值的交易日 {v_block.get("ytd_percentile_count_le")} 天') if ytd_range else "当年日度 ma20 分布"
    rows.append(["今年内分位", num(v_block.get("ytd_percentile_ma20"), 4) if v_block.get("ytd_percentile_ma20") is not None else UNKNOWN, ytd_note])
    rows.append(["20 日均值 ÷ 250 日均值", num(v_block.get("rel_volume_20_over_250"), 6), "相对量能"])
    for k in (5, 20, 60):
        rows.append([f"近 {k} 日变化率", pct_from_number(v_block.get(f"chg_{k}d_pct"), 4),
                     f'基准日 {v_block.get(f"chg_{k}d_base_date") or UNKNOWN}；当日成交额 ÷ 基准日成交额 − 1'])
    rows.append(["当日成交额", money_exact(v_block.get("turnover_yuan")) if v_block.get("turnover_yuan") is not None else UNKNOWN,
                 f'覆盖率 {pct_from_fraction(v_block.get("coverage"))}（{v_block.get("n_amt")}/{v_block.get("n_rows")}），门禁 {int(float(v_block.get("coverage_threshold") or MT.COVERAGE_MIN) * 100)}%'])
    rows.append(["覆盖状态", str(v_block.get("status") or UNKNOWN), str(v_block.get("reason") or "正常")])
    return table(["量能五项 / 读数", "数值", "说明"], rows, min_width=760, numeric_cols=(1,))


def _mt_component_chart(t_block: dict[str, Any]) -> str:
    """体温四项分解横向条形图：每项 0-100，条尾标数值；data-value 保留原始读数。"""
    comp = t_block.get("components") or {}
    specs = (
        ("turnover", "成交额"),
        ("limit_structure", "涨停结构"),
        ("limit_premium", "涨停溢价"),
        ("breadth", "上涨家数占比"),
    )
    width = 720
    row_h, top, bottom = 48, 8, 8
    label_w, x0, x1 = 104, 112, 582
    h = top + bottom + row_h * len(specs)
    parts = [
        f'<svg class="chart comp-bars" data-chart="temp-components" viewBox="0 0 {width} {h}" '
        f'role="img" aria-label="体温四项分解横向条形图，每项0到100" '
        f'xmlns="http://www.w3.org/2000/svg">',
        '<defs><linearGradient id="tempGradComp" gradientUnits="userSpaceOnUse" '
        f'x1="{x0}" y1="0" x2="{x1}" y2="0">'
        '<stop offset="0%" stop-color="#2f6db3"/>'
        '<stop offset="33.3%" stop-color="#86b6e6"/>'
        '<stop offset="50%" stop-color="#f2c14e"/>'
        '<stop offset="66.7%" stop-color="#ef8a3a"/>'
        '<stop offset="100%" stop-color="#c0392b"/>'
        '</linearGradient></defs>',
    ]
    for i, (key, label) in enumerate(specs):
        c = comp.get(key) or {}
        v = c.get("percentile")
        y = top + i * row_h
        cy = y + row_h / 2
        val_attr = "" if not isinstance(v, (int, float)) else f"{float(v):.4f}"
        parts.append(f'<g class="comp-row" data-component="{key}" data-value="{val_attr}">')
        parts.append(f'<text x="{label_w - 8}" y="{cy + 4:.1f}" class="cat" text-anchor="end">{esc(label)}</text>')
        parts.append(f'<rect x="{x0}" y="{y + 9}" width="{x1 - x0}" height="20" rx="5" fill="#eef1f6"/>')
        if not isinstance(v, (int, float)):
            parts.append(f'<text x="{x0 + 8}" y="{cy + 4:.1f}" class="unk">{UNKNOWN}</text>')
        else:
            bw = max(2.5, (x1 - x0) * max(0.0, min(100.0, float(v))) / 100.0)
            parts.append(f'<rect x="{x0}" y="{y + 9}" width="{bw:.1f}" height="20" rx="5" '
                         f'fill="url(#tempGradComp)"/>')
            parts.append(f'<text x="{x1 + 10}" y="{cy + 4:.1f}" class="vlabel">{float(v):.1f}</text>')
        parts.append("</g>")
    parts.append("</svg>")
    return "".join(parts)


def _mt_history_table(history: dict[str, Any]) -> str:
    """过去 20 个交易日体温表：日期/温度/量能今年位置/方向。窄屏由 CSS 转两列卡片。"""
    rows = history.get("rows") or []
    dir_class = {"up": "dir-up", "down": "dir-down", "flat": "dir-flat"}
    dir_text = {"up": "涨", "down": "跌", "flat": "平"}
    trs: list[str] = []
    for r in rows:
        d = str(r.get("date") or UNKNOWN)
        tv = r.get("temperature")
        temp_cell = f"{float(tv):.1f}" if isinstance(tv, (int, float)) else UNKNOWN
        p = r.get("volume_ytd_percentile")
        vol_cell = f"{float(p):.1f}%" if isinstance(p, (int, float)) else UNKNOWN
        sign = r.get("direction")
        cls = dir_class.get(sign or "", "dir-flat")
        dtxt = dir_text.get(sign or "", UNKNOWN)
        trs.append(
            f'<tr data-temp-row data-date="{esc(d)}">'
            f'<td data-label="日期">{esc(d)}</td>'
            f'<td class="num" data-label="温度">{temp_cell}</td>'
            f'<td class="num" data-label="量能今年位置">{vol_cell}</td>'
            f'<td data-label="方向"><span class="{cls}">{dtxt}</span></td>'
            f"</tr>"
        )
    return (
        '<table class="temp20"><thead><tr>'
        "<th>日期</th><th class=\"num\">温度</th>"
        '<th class="num">量能今年位置</th><th>方向</th>'
        f"</tr></thead><tbody>{''.join(trs)}</tbody></table>"
    )


def _mt_segment_sentence(tval: float | None) -> str:
    """当前温度落在 0-100 刻度的哪一段（区间数字与体温模块同一套分界，只做呈现）。"""
    if not isinstance(tval, (int, float)):
        return f"当前温度{UNKNOWN}，无法判断处在哪一段。"
    v = float(tval)
    if v < MT.BUCKET_COLD_MAX:
        return f"当前 {v:.1f} 分，落在偏冷区间（0 到 {MT.BUCKET_COLD_MAX:.0f}）。"
    if v <= MT.BUCKET_HOT_MIN:
        side = "偏凉" if v < 50 else ("偏热" if v > 50 else "居中")
        return (f"当前 {v:.1f} 分，落在中性区间（{MT.BUCKET_COLD_MAX:.0f} 到 "
                f"{MT.BUCKET_HOT_MIN:.0f}），{side}一侧。")
    return f"当前 {v:.1f} 分，落在偏热区间（{MT.BUCKET_HOT_MIN:.0f} 到 100）。"


def render_market_temperature(ctx: dict[str, Any]) -> str:
    doc = ctx.get("market_temperature")
    err = ctx.get("market_temperature_err")
    if not doc:
        reason = err or UNKNOWN
        plain_html = (
            '<p class="story">市场体温现在算不出来：没有读到只读数据库或计算失败。</p>'
            f'<p class="story">原因：{esc(reason)}</p>'
            f'<p class="src-line">{esc(MT.DISCLAIMER)}</p>'
        )
        tech_html = (
            f'<p class="src-line">市场体温数据不可用：{esc(reason)}</p>'
            f'<p>口径与样本说明：{esc(MT.SAMPLE_DEFINITION)}</p>'
            '<p>判定层零改动：本仪表只做展示，不参与 v2 与 A 腿任何买卖判断。</p>'
        )
        return plain_section(
            "market-temp", "市场体温", plain_html, tech_html,
            sub="只读仪表盘：先看大数字和刻度，再看 20 日走势与图表；原始数字和样本说明收在下方折叠区。",
            tech_summary="展开查看完整数字、样本区间与计算说明",
        )

    target_date = doc.get("date")
    latest = doc.get("latest") or {}
    t_date = latest.get("date")
    t_block = latest.get("temperature") or {}
    dir_block = latest.get("direction") or {}
    v_date = latest.get("volume_date")
    v_block = latest.get("volume") or {}
    target_t = doc.get("temperature") or {}
    target_v = doc.get("volume") or {}

    q1_ans, q1_meaning = _mt_temperature_plain(t_block, dir_block)
    q2_ans, q2_meaning = _mt_volume_plain(v_block)
    q3_ans, q3_meaning = _mt_warning_plain(doc, target_date, t_date, v_date, t_block, v_block)

    date_line = (
        f'<p class="gauge-sub">最新可算的温度日期：{esc(_cn_date(t_date) if t_date else UNKNOWN)}；'
        f'最新完整的成交额日期：{esc(_cn_date(v_date) if v_date else UNKNOWN)}。</p>'
    )

    # ---- 改版：仪表盘大数字 + 刻度；20 日序列；四项条图；量能柱图 ----
    hist20 = doc.get("history20") or {}
    hist_rows = hist20.get("rows") or []
    vol_bars = hist20.get("volume_bars") or {}
    gauge_value = (float(t_block["value"])
                   if t_block.get("available") and isinstance(t_block.get("value"), (int, float))
                   else None)
    seg_sentence = _mt_segment_sentence(gauge_value)
    dir_one = ""
    if dir_block.get("available") and dir_block.get("ret20_pct") is not None:
        ret = float(dir_block["ret20_pct"])
        if abs(ret) < 0.1:
            trend = "近 20 个交易日基本走平"
        elif ret > 0:
            trend = f"近 20 个交易日累计涨 {abs(ret):.2f}%"
        else:
            trend = f"近 20 个交易日累计跌 {abs(ret):.2f}%"
        dir_one = f"沪深300指数（含分红）{trend}，只作标注、不进温度。"
    gauge_big = (
        f'<div class="gauge-big" data-chart="temp-gauge-big" '
        f'data-value="{("" if gauge_value is None else f"{gauge_value:.4f}")}">'
        + (f"{gauge_value:.1f}<small>分 / 100</small>" if gauge_value is not None else UNKNOWN)
        + "</div>"
    )

    target_gate_plain = ""
    for _label, _block in (("温度", target_t), ("成交额", target_v)):
        if not _block.get("available") and _block.get("reason_code"):
            target_gate_plain += (
                f'<p class="story">{_label}当前不能判：'
                f'{esc(_plain_gate_reason(_block.get("reason_code")))}；不用估计值顶替。</p>'
            )
    validation_gate = doc.get("validation_gate") or {}
    if validation_gate.get("status") == JG.STATUS_CANNOT_JUDGE:
        target_gate_plain += (
            '<p class="story">历史验证的样本数量太少，不能当作买卖依据。</p>'
        )

    plain_html = f"""
<div class="chart-card gauge-card">
  <div class="gauge-head">
    {gauge_big}
    <div class="gauge-text">
      <div class="gauge-seg">{esc(seg_sentence)}</div>
      <p class="gauge-sub">{esc(dir_one)}</p>
      {date_line}
    </div>
  </div>
  {svg_temp_gauge(gauge_value, cold_max=MT.BUCKET_COLD_MAX, hot_min=MT.BUCKET_HOT_MIN)}
</div>
{target_gate_plain}

<div class="viz-grid">
  <div class="chart-card">
    <h3>体温由哪四项组成（每项 0 到 100，越高越热）</h3>
    {_mt_component_chart(t_block)}
    <p class="cap">四项各自的原始读数和算法都能在下方折叠区逐项核对；四项合起来平均成上面的温度。</p>
  </div>
  <div class="chart-card">
    <h3>近 20 个交易日成交额（蓝柱）与 20 日平均（黄虚线）</h3>
    {svg_volume_bars(vol_bars.get("dates") or [], vol_bars.get("turnover_yuan") or [],
                     vol_bars.get("mean20_yuan"))}
    <p class="cap">{esc(q2_ans)} 鼠标停在柱子上（或长按）可看当天成交额；今年以来的位置、相对 250 日平均、5/20/60 日变化都收在下方折叠区。</p>
  </div>
</div>

<div class="chart-card">
  <h3>过去 20 个交易日：体温迷你走势与逐日表</h3>
  {svg_temp_spark(hist_rows)}
  <div class="tbl-wrap">{_mt_history_table(hist20)}</div>
  <p class="scroll-hint">窄屏下表格已改成每行两列紧凑卡片，上下滑动可查看全部 20 天，不会横向溢出。</p>
  <p class="cap">迷你图纵轴固定 0 到 100，避免放大波动；表中“量能今年位置”表示今年以来的高低位置。文字只描述最新一天，不复述这 20 天。</p>
</div>

<div class="first-grid">
  <div class="qcard q-trust">
    <div class="q-label">数据提醒 · 有没有要警惕的</div>
    <p class="q-answer">{esc(q3_ans)}</p>
    <p class="q-meaning">{esc(q3_meaning)}</p>
  </div>
</div>
<p class="src-line">{esc(MT.DISCLAIMER)}</p>
"""

    sample = doc.get("sample") or {}
    val = sample.get("validation") or {}
    cells = val.get("cells") or {}
    cells_text = " / ".join(
        f"{name} {cells.get(key)}" for name, key in
        (("冷涨", "cold_up"), ("冷跌", "cold_down"), ("中涨", "mid_up"),
         ("中跌", "mid_down"), ("热涨", "hot_up"), ("热跌", "hot_down"))
    )
    target_t_reason = target_t.get("reason") or "无"
    target_v_reason = target_v.get("reason") or "无"
    t_header = f'<p class="src-line">以下为 {esc(str(t_date or UNKNOWN))} 的最新可算读数；四项等权合成 T = (S1分位 + S2分位 + S3分位 + S4分位) / 4，范围 0–100。</p>'
    tech_html = f"""
{t_header}
{_mt_components_table(t_block)}
<h3>方向（只标注，不进温度）</h3>
{_mt_direction_table(dir_block)}
<h3>量能五项原始数字</h3>
{_mt_volume_table(v_block)}
<h3>样本区间与样本不足说明</h3>
<ul class="tight">
  <li>输入日期 {esc(str(target_date))}：温度 {esc(str(target_t.get("status") or UNKNOWN))}（{esc(str(target_t_reason))}；原因码 {esc(str(target_t.get("reason_code") or "无"))}）；成交额 {esc(str(target_v.get("status") or UNKNOWN))}（{esc(str(target_v_reason))}；原因码 {esc(str(target_v.get("reason_code") or "无"))}）。</li>
  <li>不能判闸门：验证样本原因码 {esc(str((val.get("judgment_gate") or validation_gate).get("reason_code") or "无"))}（{esc(str((val.get("judgment_gate") or validation_gate).get("reason") or "无"))}）；验证结论不产出可用仓位判断。</li>
  <li>最新可算温度日期：{esc(str(t_date or UNKNOWN))}；温度可用区间：{esc(str(sample.get("temperature_first_date") or UNKNOWN))} 至 {esc(str(sample.get("temperature_last_date") or UNKNOWN))}，共 {num(sample.get("temperature_days"), 0)} 个交易日。</li>
  <li>分位窗口：过去 {num(sample.get("percentile_window_days"), 0)} 个有效交易日；成交额字段只有 raw_bars.amount 自 {esc(str(sample.get("history_start") or UNKNOWN))} 起有值，历史不足的日期返回“查不到”，不用成交量顶替、不估算、不回填。</li>
  <li>验证结论（{esc(str(val.get("source") or UNKNOWN))}）：样本共 {num(val.get("sample_months"), 0)} 个月；六格样本 N = {esc(cells_text)}；全部 N&lt;30，核心假设未成立（{esc(str(val.get("verdict") or UNKNOWN))}），只能描述、不能用于调参或影响仓位。</li>
  <li>判定层零改动：本仪表只做展示，不参与 v2 与 A 腿任何买卖判断；温度不进入任何买卖分支。</li>
  <li>数据来源：只读 value_market.db（mode=ro）的 raw_bars；方向用 {esc(str(doc.get("benchmark_path") or UNKNOWN))} 的 H00300_total_return；分位窗口与量能读数口径与 report_v2/v3 一致。</li>
</ul>
<h3>过去 20 个交易日逐日原始值（图表回溯表）</h3>
{table(
    ["日期", "温度", "量能年内分位", "当日成交额(元)", "当日20日均成交额(元)", "方向20日涨跌幅%", "方向"],
    [[
        r.get("date"),
        num(r.get("temperature"), 2),
        num(r.get("volume_ytd_percentile"), 4),
        money_exact(r.get("turnover_yuan")) if r.get("turnover_yuan") is not None else UNKNOWN,
        money_exact(r.get("volume_ma20_yuan")) if r.get("volume_ma20_yuan") is not None else UNKNOWN,
        pct_from_number(r.get("direction_ret20_pct"), 4),
        {"up": "涨", "down": "跌", "flat": "平"}.get(r.get("direction"), UNKNOWN),
    ] for r in hist_rows],
    min_width=880, numeric_cols=(1, 2, 3, 4, 5))}
<h3>改版前三句白话原文（逐字留档，信息不丢）</h3>
<p>第一句（温度）：{esc(q1_ans)} {esc(q1_meaning)}</p>
<p>第二句（量能）：{esc(q2_ans)} {esc(q2_meaning)}</p>
<p>第三句（提醒）：{esc(q3_ans)} {esc(q3_meaning)}</p>
"""
    return plain_section(
        "market-temp", "市场体温", plain_html, tech_html,
        sub="只读仪表盘：先看大数字和刻度，再看 20 日走势与图表；原始数字、样本说明和旧版白话原文都收在下方折叠区。",
        tech_summary="展开查看完整数字、20 日逐日原始值、样本区间与计算说明",
    )


# ---------------------------------------------------------------------------
# 交易台页面装配
# ---------------------------------------------------------------------------

def render_index(ctx: dict[str, Any]) -> str:
    body = (
        render_hero(ctx)
        + render_market_temperature(ctx)
        + render_health(ctx)
        + render_v2(ctx)
        + render_a(ctx)
        + render_combo(ctx)
        + render_tomorrow(ctx)
        + render_gaps(ctx)
    )
    return page_shell("模拟盘交易台", "index", body, ctx)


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


def _pf(value: str, label: str, meaning: str = "") -> str:
    meaning_html = f'<div class="pf-m">{esc(meaning)}</div>' if meaning else ""
    return (f'<div class="plain-fact"><div class="pf-v">{value}</div>'
            f'<div class="pf-l">{esc(label)}</div>{meaning_html}</div>')


def _research_card(card_id: str, tone: str, title: str, conclusion: str,
                   facts_html: str, sample_html: str, criteria: list[str],
                   limits: list[str], tech_body: str, tech_summary: str) -> str:
    criteria_html = "".join(f"<li>{esc(x)}</li>" for x in criteria)
    limits_html = "".join(f"<li>{esc(x)}</li>" for x in limits)
    plain = f"""
<div class="plain-card">
  <div class="plain-verdict {tone}">{conclusion}</div>
  <h3 class="plain-h">关键数字和它们的意思</h3>
  <div class="plain-facts">{facts_html}</div>
  <h3 class="plain-h">样本量 N：这些结论看了多少数据</h3>
  <p class="story">{sample_html}</p>
  <h3 class="plain-h">当时按什么标准判断</h3>
  <ul class="plain-limits">{criteria_html}</ul>
  <h3 class="plain-h">读结论前必须一起看的四个限制</h3>
  <ul class="plain-limits">{limits_html}</ul>
  {tech_details(tech_body, tech_summary)}
</div>
"""
    return (f'<article class="rcard v-{tone}" id="{card_id}">'
            f'<header><h3>{esc(title)}</h3></header>'
            f'<div class="body">{plain}</div></article>')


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
    tech_body = f"""
<h4>原卡片标题：{esc(c["title"])}</h4>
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
    facts_html = "".join([
        _pf("5.79%", "五年多总收益", "相当于回测开始时的100元，结束时约为105.79元；这是历史模拟，不是未来能拿到的收益。"),
        _pf("0.99%", "平均到每一年的收益", "平摊到每一年，增长不到1%。"),
        _pf("-11.82%", "最严重时从高点回落多少", "最难受的一段，是从前期高点回落约11.82%。"),
        _pf("+8.95个百分点", "比同期参照指数多走的部分", "参照指数同期为-3.16%；相对更好，不等于整套规则通过验收。"),
        _pf("560笔", "总交易笔数", "其中买入318笔、卖出242笔，平均持有约18.76只股票。"),
        _pf("63.89%", "平均现金比例", "大部分时间账上放着现金，买股票的比例平均约36.11%。"),
        _pf("2.61%", "全部严格条件同时满足的检查占比", "51,346个“股票×复核日”中只有1,342个同时通过；条件很严格，机会不多。"),
        _pf("4.06%", "再剔除信息不完整股票后的总收益", "这是敏感性复核结果：样本更保守后收益变低，但没有改变原本的结果方向。"),
    ])
    sample_html = ("共看了 <b>5,438只</b> 股票，其中5,222只当时仍上市、216只已退市；另有51,346个“股票×复核日”和560笔交易。"
                   "退市或风险警示股票的小类样本少于30，按统计纪律不能拿来调参数。")
    criteria = [
        "按事先冻结的第一代价值规则做完整历史模拟：同时检查贵贱程度、公司赚钱质量和分红，再按价格修复、基本面变差、风险警示、退市或持有时间等条件卖出。",
        "最多持有20只、单只约5%，买股票的总比例有上限，合格股票不足时保留现金；规则当时只允许用于历史回测，入场标准仍是候选、未批准。",
        "报告把“收益为正”和“规则成立”分开：虽然总收益5.79%、相对参照指数更好，但没有达到任务要求的成立结论，页面不能把它讲成已经验证成功。",
    ]
    plain_limits = [
        "137只活跃股票的公司行为记录不完整或无法核实，其中127只部分缺失、10只无法核实；分红、送转和退市后的收益来源核对可能受影响。",
        "19只排除名单属于第二代规则；第一代卡使用5,438只全样本，没有做这19只排除，两代样本不能混算。",
        "2010到2017年判断贵贱所需的部分历史数据缺失；第一代回测从2021年开始，完整数据序列从2018年起才可用，缺的历史不回填、不估算。",
        "行业分类使用的是现在的分类，不是历史当时的分类；用它排除金融股或解释行业表现，会存在事后归类误差。",
    ]
    return _research_card(
        "card-v1", "red", "第一代价值规则：历史上赚了钱，但按约定标准没有证明成立",
        "<b>一句话结论：历史模拟有正收益，但按这次给定的判断标准，第一代规则仍判定为不成立。</b> "
        "报告原文是结果陈述，“不成立”是本次任务给出的概括，两者区别保留在技术细节中。",
        facts_html, sample_html, criteria, plain_limits, tech_body,
        "展开查看第一代规则的原始指标、样本量、判据、四项限制和来源"
    )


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

    tech_body = f"""
<h4>原卡片标题：② 价投 v2（全市场规则卡 v2，验收未过 / 停机存档）</h4>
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
    v2_facts_html = "".join([
        _pf(pct_from_fraction(m.get("total_return")), "历史回测总收益", "100元在回测结束时约变成134.70元；但这套规则没有通过上线验收，这个收益不能当作模拟盘已赚到的钱。"),
        _pf(pct_from_fraction(m.get("annual_return")), "平均到每一年的收益", "平均一年约增长5.13%。"),
        _pf(pct_from_fraction(m.get("max_drawdown")), "最严重时从高点回落多少", "历史上最严重时，账户从高点回落约27.41%，波动并不小。"),
        _pf(num(v2.get("trades_n"), 0), "成交笔数", "回测期内共记录851笔成交。"),
        _pf(pct_from_fraction(m.get("avg_stock_position")), "平均买股票的比例", "大部分时间几乎把钱都买成股票，平均约94.54%。"),
        _pf(pct_from_fraction(b300.get("total_return")), "同期沪深300（含分红再投入）", "沪深300指数同期为-12.29%，这套规则在这段历史中明显更好。"),
        _pf(pct_from_fraction(b922.get("total_return")), "同期中证红利（含分红再投入）", "中证红利指数同期为+62.28%，这套规则没有跑赢这个比较参照。"),
        _pf(pct_from_fraction(_d(m, "top3_contribution")), "前三只股票的收益贡献", "约30.16%的收益来自前三只股票，集中度偏高；单只贡献约13.10%。"),
    ])
    v2_sample_html = (
        "全市场最初有 <b>5,438只</b> 股票，排除19只历史资料或风险状态无法核实的股票后，实际评估 <b>5,419只</b>；"
        "回测覆盖约 <b>5.95年、1,445个交易日</b>，共851笔成交。验收中的分段检验只有 <b>3段</b>，少于30个样本，"
        "只能用于这次验收留痕，不能用来回头调参数。"
    )
    v2_criteria = [
        "验收要求三段连续三年的分段结果，都比沪深300指数（含分红再投入）平均每年至少多赚3.00个百分点；实际三段约为13.72、7.04和0.72个百分点，最后一段没有达到。",
        "另一项必须达到的条件要求：组合平均到每年的收益不能落后指定的中证红利比较指数（含分红再投入）；组合为5.13%，比较指数为8.47%，因此未通过。",
        "验收未通过后，按事前写好的停机规则处理：不上线、不调参数、不换样本，原样存档；页面只解释结果，不改变判定。",
    ]
    v2_limits = [
        "137只活跃股票的公司行为记录不完整或无法核实，其中127只部分缺失、10只无法核实；退市、分红送转和收益归因可能无法完整核对。",
        "全样本5,438只中排除19只后评估5,419只；名单含9只退市整理期资料不足和15只风险警示历史资料不足（两者有重叠），另有约12只本可交易的退市股被额外排除，影响方向未知。",
        "2010到2017年判断贵贱所需的历史数据缺口没有被回填；第二代规则的观察窗口固定从2018年开始，因此该缺口不进入打分，但仍是数据资产限制。",
        "行业分类是当前分类，不是历史当时的分类；25%行业上限和行业收益归因都依赖这个分类，可能存在事后归类偏差。",
    ]
    return _research_card(
        "card-v2", "red", "第二代价值规则：历史赚得更多，但两项验收没通过，已停机存档",
        "<b>一句话结论：历史回测收益为34.70%，但验收有两项必须达到的条件未通过，规则已按原约定停机，不上线、不调参。</b>",
        v2_facts_html, v2_sample_html, v2_criteria, v2_limits, tech_body,
        "展开查看第二代规则的逐项验收、三段分段结果、比较指数数字、样本量与来源"
    )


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

    tech_body = f"""
<h4>原卡片标题：③ A 50% 防守腿（回测 +7.91%；失败判据 0 触发，不判成功）</h4>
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
    a_facts_html = "".join([
        _pf(pct_from_number(s.get("a_budget_total_return_pct")), "防守预算历史累计收益", "专门给防守策略的100元，在回测结束时约变成107.91元；平均到每一年约增长1.29%。"),
        _pf(pct_from_number(s.get("total_account_total_return_pct")), "放到整个账户看的累计收益", "因为防守策略只占总账户的一部分，放到整个账户看约为+3.96%，不能和防守预算的+7.91%混读。"),
        _pf(pct_from_number(s.get("h00300_total_return_pct")), "同期沪深300（含分红再投入）", "同期沪深300指数约为-13.04%；这段历史里防守预算更抗跌。"),
        _pf("0 / 12", "被判定失败的五年观察段", "检查了12个连续五年的观察段，没有一个走到事先定义的失败结果；但报告明确说这不等于判定策略成功。"),
        _pf("0次", "卖出或清仓规则启动次数", "所有卖出或清仓规则在回测中都没有启动；记录到的12笔交易全部是买入。"),
        _pf(pct_from_number(s.get("avg_a_cash_weight_in_a_budget_pct")), "防守预算内平均现金比例", "防守预算内部平均约19.38%是现金，其余主要是几个席位资产。"),
        _pf(f'{num(s.get("a_budget_cash_drag_cumulative_pct"), 2)}个百分点', "现金造成的累计拖累", "因为部分钱长期放现金，相对始终把钱投入的算法少了约5.12个百分点；这是保守记账结果。"),
        _pf(pct_from_number(_d(util, "a_leg_over_a_budget", "avg_pct")), "防守资产平均使用比例", "防守预算平均约80.62%配置在席位资产上；其余为现金。"),
    ])
    a_sample_html = (
        f"回测从2021年1月4日到2026年12月22日，共 <b>{num(meta.get('trading_days_N'), 0)}个交易日</b>、"
        f"约 <b>{num(meta.get('years'), 2)}年</b>；包含72次月末检查、12笔交易，且12笔全部是买入。"
        "失败条件一共观察了 <b>12个</b>连续五年的观察段；12小于30，只能说明这段历史没有走到失败结果，不能拿去调参数。"
    )
    a_criteria = [
        "失败条件比较的是：防守预算在每个连续五年观察段里，平均到每年的收益是否低于同期沪深300指数（含分红再投入）；低于才算这个观察段失败。",
        "12个观察段中失败0个，所以结论是“没有走到失败结果”，不是“策略已经被证明成功”。",
        "回测中的阶梯建仓1次、加仓8次都属于买入动作，不是卖出；13个卖出或清仓规则的启动次数全部为0，说明这套卖出规则在这段历史里没有被检验到。",
        "回测把现金收益和交易成本都按0记录，是偏保守的简化；未来模拟盘则按场内基金手续费为成交金额万分之三、单笔最低5元等实际成本记账，两套数字不能混读。",
    ]
    a_limits = [
        "137只个股公司行为问题不直接进入防守策略，因为它主要看指数和大类资产层面的贵贱位置；但底层市场数据质量仍会影响整体可信度。",
        "19只个股排除属于第二代个股选股规则，和防守策略的几个席位品种无关，因此本卡不使用这份名单。",
        "2010到2017年判断贵贱所需的数据存在缺口，早期连续五年观察段会受影响；可核对的失败观察段只有12个，少于30，不能用于调参。",
        "防守策略不使用行业分类，所以“行业分类不是历史当时分类”这项限制对本卡不适用。",
    ]
    return _research_card(
        "card-a", "amber", "防守配置规则：历史小幅盈利，但卖出规则一次都没启动",
        "<b>一句话结论：防守预算历史累计收益为+7.91%，12个连续五年观察段都没有走到失败结果；但这不是成功认证，而且卖出规则在回测中一次都没有启动。</b>",
        a_facts_html, a_sample_html, a_criteria, a_limits, tech_body,
        "展开查看防守策略的分年图表、12个观察段、卖出规则计数、成本记录与来源"
    )


def _render_limits_full() -> str:
    cards = "".join(
        f'<div class="lim" id="{lim["id"]}"><h4>{esc(lim["title"])}</h4>'
        f'<p>{esc(lim["text"])}</p><p class="src-line">出处：{esc(lim["source"])}</p></div>'
        for lim in SHARED_LIMITS
    )
    plain = (
        '<p class="story">四个限制会影响上面三张研究卡的可信度：一部分股票公司行为资料不完整、第二代规则排除了19只股票、'
        '早期判断贵贱所需的数据有缺口、行业分类不是历史当时的分类。每张卡片已经分别说明这项限制是否适用于它；这里保留完整原文和出处。</p>'
    )
    return plain_section(
        "limits", "四个共同的数据限制（完整原文）", plain, cards,
        sub="这些限制不会因为页面改版而删除；需要追溯时再展开。",
        tech_summary="展开查看四项限制的原始表述与文件出处"
    )


def _render_self_check(ctx: dict[str, Any]) -> str:
    rows = [[c["card"], c["file"], c["needle"],
             badge("在原文中找到", "green") if c["found"] else badge("未找到", "red"),
             c.get("reason", "")] for c in ctx["checks"]]
    n_found = sum(1 for c in ctx["checks"] if c["found"])
    state_note = ("已生成（2026-12-24 初始化建仓）"
                  if ctx["state"]["exists"] and not ctx["state"].get("error")
                  else "当前不存在=未开账")
    tech_body = f"""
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
  <li>paper_trading/state.json（模拟盘账本；{esc(state_note)}）</li>
</ul>
"""
    plain = (
        f'<p class="story">页面上的每个研究数字都来自已有报告或结果文件，没有重新计算、没有改动判定标准。'
        f'生成时还会自动核对关键原文是否真的能在来源文件中找到，当前为 <b>{n_found}/{len(ctx["checks"])}</b> 条命中。'
        '完整核对表、来源清单和原始片段都收在技术细节里。</p>'
    )
    return plain_section(
        "sources", "数字从哪里来、是否对得上原文", plain, tech_body,
        sub="只引用已有文档中的数字；对不上的实时账本记录在模拟盘交易台页面标为查不到。",
        tech_summary="展开查看来源文件、原文片段核对表与自动检查结果"
    )


def render_research(ctx: dict[str, Any]) -> str:
    intro = """
<section class="hero">
  <h2>研究依据：以前的规则表现如何</h2>
  <p class="lead">这里把三份历史研究改成普通人能读懂的话：赚了多少、样本有多少、当时按什么标准判断、哪些数据限制必须一起看。</p>
  <p class="q-meaning">请注意：这里都是历史回测和研究结论，不是当前模拟盘已经赚到的钱，也不是买卖建议。每张卡片下方都可以展开原始数字、资料来源和规则细节。</p>
  <nav class="research-overview" aria-label="三份研究一句话总览">
    <h3 class="plain-h">三份研究，一句话总览（点任意一条可直接跳到对应详情）</h3>
    <ol class="plain-limits">
      <li><a href="#card-v1">第一代价值规则：历史上赚了钱，但按约定标准没有证明成立</a></li>
      <li><a href="#card-v2">第二代价值规则：历史赚得更多，但两项验收没通过，已停机存档</a></li>
      <li><a href="#card-a">防守配置规则：历史小幅盈利，但卖出规则一次都没启动</a></li>
    </ol>
  </nav>
  <p><a href="index.html">返回模拟盘交易台</a></p>
  <!--FIRST_SCREEN_END-->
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
    return page_shell("模拟盘研究依据", "research", body, ctx)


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
        DECLARATION, "持仓不动", "只记录，不干预，不设总判据",
        "45.97%", "5.97pp", "2026-12-31", "2027-01-04", "当日日线覆盖率",
        "查不到", "不是个股推荐", "市场体温",
        "这套指标没有通过验证，只能说明现在有多热闹，不能当作买卖依据。",
    ],
    "research.html": [
        "5.79%", "34.70%", "7.91%", "137", "19 只", "2010-2017", "非 PIT",
        "R2-60", "R2-64", "0 个 fail", "N=12",
    ],
}

# 这些词只允许出现在默认收起的 <details> 技术追溯区；白话正文不得出现。
PLAIN_BANNED_TERMS = [
    "JSON", "退出码", "字段名", "字段", "文件路径", "抓取行数", "覆盖率",
    "换源", "未解决", "资格池", "硬门槛", "top30", "分位", "等权", "阈值",
    "年化", "回撤", "全收益", "滚动", "仓位", "估值", "硬条件", "口径",
    "触发", "基准", "pp", "ETF", "!", "！",
]
PLAIN_BANNED_PATTERNS = [r"R2-\d+"]

# 市场体温卡片的白话正文额外禁用词（技术细节折叠区内允许出现“分位”等原始术语）。
MARKET_TEMPERATURE_BANNED_TERMS = ["分位", "等权", "N", "阈值", "JSON"]


class _VisibleTextParser(HTMLParser):
    """收集 <details> 之外的可见文本；<style>/<script> 与折叠技术区均跳过。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._details_depth = 0
        self._summary_depth = 0
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "details":
            self._details_depth += 1
        if tag == "summary":
            self._summary_depth += 1
        if tag in ("style", "script"):
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag == "details" and self._details_depth:
            self._details_depth -= 1
        if tag == "summary" and self._summary_depth:
            self._summary_depth -= 1
        if tag in ("style", "script") and self._skip_depth:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        # 折叠后的技术正文跳过；只检查最外层折叠按钮的摘要。
        # 外层技术区未展开时，嵌套 <details> 的按钮也不可见。
        if self._details_depth == 0 or (self._details_depth == 1 and self._summary_depth > 0):
            self.parts.append(data)


def visible_plain_text(page: str, first_screen_only: bool = False) -> str:
    text = page
    if first_screen_only:
        text = text.split("<!--FIRST_SCREEN_END-->", 1)[0]
    parser = _VisibleTextParser()
    parser.feed(text)
    return re.sub(r"\s+", " ", " ".join(parser.parts)).strip()


def market_temperature_plain_problems(page: str) -> list[str]:
    """市场体温卡片白话正文专项检查：禁用词、免责声明必须可见。"""
    problems: list[str] = []
    m = re.search(r'<section[^>]*id="market-temp".*?</section>', page, flags=re.S)
    if not m:
        return ["index.html 未找到市场体温卡片（section id=market-temp）"]
    visible = visible_plain_text(m.group(0))
    for term in MARKET_TEMPERATURE_BANNED_TERMS:
        if term in visible:
            problems.append(f"市场体温白话正文出现禁用词：{term!r}（只允许在折叠技术区）")
    if MT.DISCLAIMER not in visible:
        problems.append("市场体温卡片缺少可见的免责声明小字")
    return problems


def plain_language_problems(name: str, page: str) -> list[str]:
    problems: list[str] = []
    visible = visible_plain_text(page)
    lowered = visible.lower()
    for term in PLAIN_BANNED_TERMS:
        if term.lower() in lowered:
            problems.append(f"{name} 白话正文出现禁用技术词：{term!r}（技术词只能放入折叠技术区）")
    for pat in PLAIN_BANNED_PATTERNS:
        if re.search(pat, visible, flags=re.IGNORECASE):
            problems.append(f"{name} 白话正文出现禁用规则编号/模式：{pat}")

    first_screen = visible_plain_text(page, first_screen_only=True)
    if not first_screen:
        problems.append(f"{name} 未找到首屏结束标记或首屏可见文本为空")
    if re.search(r"[A-Za-z]", first_screen):
        problems.append(f"{name} 首屏可见文本出现英文字母/缩写：{first_screen[:160]}")
    if "%" in first_screen:
        problems.append(f"{name} 首屏可见文本出现百分比技术指标：{first_screen[:160]}")
    if "！" in first_screen or "!" in first_screen:
        problems.append(f"{name} 首屏出现感叹号")
    return problems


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
        problems.extend(plain_language_problems(name, text))
        if name == "index.html":
            problems.extend(market_temperature_plain_problems(text))
        try:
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



