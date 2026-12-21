"""权益分派实施公告解析与双口径核验（ex-rights / entitlement）。

口径：
* ``cash_dividend_per_share_ex_rights`` / ``share_ratio_ex_rights``：用于除权除息
  参考价与 qfq 的“按总股本折算”口径（含回购股份稀释）；
* ``cash_dividend_per_share_entitlement`` / ``share_ratio_entitlement``：回测入账口径，
  即实际参与分配的股东每股（或每 10 股）实际拿到的含税现金/送转比例。

核验规则：
* 用“参与分配股本 × 名义/明示每股比例 ≈ 实际分红总额/实际转增总数”交叉核对；
* 公告明示的 ex-rights 比例与“实际总额 ÷ 总股本”按其小数位核对（允许四舍五入/截断）；
* 公告没有单列实际总额/转增总数时，只有“参与分配股本 × 比例”能整除到分/股才采用，
  并记录来源；否则标 unverifiable，不猜；
* 公告数字互相矛盾（例如明示比例与总额/股本对不上）时抛 ``ActionParseError``，
  由调用方将该股票标 unverifiable，不入账。
"""

from __future__ import annotations

import re
from datetime import date
from decimal import ROUND_DOWN, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Any

from stockpassion.models import ACTION_BONUS_SHARE, ACTION_CASH_DIVIDEND, ACTION_TRANSFER_SHARE


class ActionParseError(ValueError):
    """公告无法核对（缺字段、数字矛盾等），必须标 unverifiable，不得猜。"""


_TAX_WORDS = (
    "扣税后", "税后", "QFII", "RQFII", "香港", "沪股通", "深股通", "补缴",
    "应纳税", "实际税负", "股息红利税", "个人所得税", "企业所得税", "代扣代缴",
)
_TAX_STRONG_WORDS = _TAX_WORDS + (
    "代扣", "扣缴", "所得税", "税率", "港股通", "解禁", "证券投资基金",
    "个人股东", "自然人股东", "非居民", "暂免",
)
_CUMULATIVE_WORDS = (
    "全年", "连同已派发", "连同本次", "连同", "中期已派", "已派发", "已向全体股东派发",
    "已实施", "累计派", "累计分红", "累计现金分红", "累计分配", "加上", "年度累计",
    "半年度已", "视同现金分红", "视同分红",
    "本年度公司现金分红", "现金分红和回购", "回购金额",
)
# “已于”只有后接分红动作时才算累计口径；避免把“方案已于某日经股东大会审议通过”误判
_CUMULATIVE_RE = re.compile(r"已于[^。；]{0,20}?(?:派发|分红|分配|实施|支付)")


def _has_cumulative(text: str) -> bool:
    return any(w in text for w in _CUMULATIVE_WORDS) or bool(_CUMULATIVE_RE.search(text))
_REPO_PRICE_WORDS = (
    "回购价格", "价格上限", "回购股份价格", "受让价格", "授予价格", "调整前",
    "调整后的回购", "回购价格上限", "每股收益", "每股净资产",
)
_EXR_WORDS = (
    "按总股本折算", "按总股本计算", "虚拟分派", "摊薄", "折算",
    "除权参考", "除权除息参考", "除权价格", "除权除息价格", "除息价格",
)
_BAD_TOTAL_WORDS = (
    "累计现金分红", "累计分红", "累计派发", "累计派现", "年度累计", "已派发", "已分配",
    "包括半年度", "加上公司", "加上2025", "加上2024", "加上2023", "回购金额",
    "现金分红和回购", "本年度公司现金分红", "年度公司现金分红", "全年",
    "含2025年中期", "中期已派",
)

_DATE_CN = r"(\d{4})年(\d{1,2})月(\d{1,2})日"
_DATE_SLASH = r"(?<!\d)(\d{4})[/-](\d{1,2})[/-](\d{1,2})(?!\d)"


def _D(value: Any) -> Decimal:
    return Decimal(str(value).replace(",", ""))


def _dec_places(value: Decimal) -> int:
    text = format(value.normalize(), "f")
    return len(text.split(".")[1]) if "." in text else 0


_HEADER_LINE_WORDS = (
    "证券代码", "股票简称", "公告编号", "债券代码", "债券简称",
    "A股代码", "A股简称", "H股代码", "H股简称", "优先股代码", "优先股简称",
)
_FULLWIDTH_ASCII = {
    **{ord(chr(0xFF21 + i)): chr(0x41 + i) for i in range(26)},
    **{ord(chr(0xFF41 + i)): chr(0x61 + i) for i in range(26)},
    **{ord(chr(0xFF10 + i)): chr(0x30 + i) for i in range(10)},
}


def compact_announcement_text(text: str) -> str:
    """去掉页码/页眉行并压缩空白，避免页码或页眉被拼进数字/句子。"""
    lines = []
    for line in text.splitlines():
        if re.fullmatch(r"\s*(?:\d+\s*/\s*\d+|\d{1,3})\s*", line):
            continue
        if any(word in line for word in _HEADER_LINE_WORDS):
            continue
        lines.append(line)
    joined = "\n".join(lines).translate(_FULLWIDTH_ASCII)
    joined = re.sub(r"第\s*\d+\s*页(?:\s*共\s*\d+\s*页)?", "", joined)
    return re.sub(r"\s+", "", joined)


def _sentence_bounds(c: str, pos: int) -> tuple[int, int]:
    start = max(
        c.rfind("。", 0, pos), c.rfind("；", 0, pos),
        c.rfind("!", 0, pos), c.rfind("?", 0, pos),
    ) + 1
    ends = [i for i in (c.find("。", pos), c.find("；", pos)) if i != -1]
    end = min(ends) if ends else len(c)
    return start, end


def _sentence_prefix(c: str, pos: int) -> str:
    start, _ = _sentence_bounds(c, pos)
    return c[start:pos]


def _sentence_text(c: str, pos: int) -> str:
    start, end = _sentence_bounds(c, pos)
    return c[start:end]


def _parse_date_tuple(item: tuple[str, str, str]) -> str:
    y, m, d = (int(x) for x in item)
    return f"{y:04d}-{m:02d}-{d:02d}"


def _extract_table_ex_date(spaced: str, record_date: str | None) -> str | None:
    """从“相关日期”表格里取 A 股除权（息）日，避免列顺序错位（如 600848）。"""
    for marker in ("除权（息）日", "除权(息)日", "除权除息日", "除权日"):
        index = spaced.find(marker)
        if index < 0:
            continue
        tail = spaced[index:index + 900]
        rows: list[str] = []
        m = re.search(r"(?:Ａ股|A股)\s+", tail)
        if m:
            rows.append(tail[m.end():m.end() + 220])
        rows.append(tail[:450])
        for row in rows:
            dates = re.findall(_DATE_SLASH, row) or re.findall(_DATE_CN, row)
            parsed = [_parse_date_tuple(item) for item in dates]
            if not parsed:
                continue
            if record_date:
                cands = [
                    d for d in parsed
                    if d > record_date
                    and (date.fromisoformat(d) - date.fromisoformat(record_date)).days <= 30
                ]
                if cands:
                    return min(cands)
            if len(parsed) >= 2:
                first = parsed[0]
                cands = [
                    d for d in parsed[1:]
                    if d > first and (date.fromisoformat(d) - date.fromisoformat(first)).days <= 30
                ]
                if cands:
                    return min(cands)
    return None


def _repair_ex_date(ex_date: str, record_date: str | None) -> str:
    """公告正文偶有年份笔误（如 2023 年公告写成 2022 年）；仅在晚于登记日 30 天内时按登记日年份纠正。"""
    if not record_date:
        return ex_date
    rd = date.fromisoformat(record_date)
    ed = date.fromisoformat(ex_date)
    if ed > rd:
        return ex_date
    for year in (rd.year, rd.year + 1):
        try:
            cand = date(year, ed.month, ed.day)
        except ValueError:
            continue
        if cand > rd and (cand - rd).days <= 30:
            return cand.isoformat()
    return ex_date


def _repair_ex_record(
    ex_date: str, record_date: str | None, announcement_date: str | None
) -> tuple[str, str | None]:
    """公告日期用于识别年份笔误：登记日/除权日不能早于公告日。"""
    if announcement_date:
        ad = date.fromisoformat(announcement_date)
        if record_date:
            rd = date.fromisoformat(record_date)
            if rd < ad:
                for year in (ad.year, ad.year + 1):
                    try:
                        cand = date(year, rd.month, rd.day)
                    except ValueError:
                        continue
                    if cand >= ad and (cand - ad).days <= 30:
                        record_date = cand.isoformat()
                        break
        ed = date.fromisoformat(ex_date)
        if ed < ad:
            for year in (ad.year, ad.year + 1):
                try:
                    cand = date(year, ed.month, ed.day)
                except ValueError:
                    continue
                if cand < ad:
                    continue
                if record_date:
                    rd = date.fromisoformat(record_date)
                    if cand <= rd or (cand - rd).days > 30:
                        continue
                ex_date = cand.isoformat()
                break
    if record_date:
        ex_date = _repair_ex_date(ex_date, record_date)
    return ex_date, record_date


def extract_ex_date(compact: str, spaced: str) -> str:
    record_date = extract_record_date(compact, spaced)
    matches = re.findall(r"除权除息日[为：:]*" + _DATE_CN, compact)
    if matches:
        return _repair_ex_date(_parse_date_tuple(matches[0]), record_date)
    matches = re.findall(
        r"除权除息日(?:[（(][^）)]{0,12}[）)])?[、及和]?(?:现金)?红利发放日[为：:]*" + _DATE_CN, compact)
    if matches:
        return _repair_ex_date(_parse_date_tuple(matches[0]), record_date)
    matches = re.findall(
        r"除权除息日(?:[（(][^）)]{0,12}[）)])?[为：:]*" + _DATE_CN, compact)
    if matches:
        return _repair_ex_date(_parse_date_tuple(matches[0]), record_date)
    matches = re.findall(r"除权[（(]息[）)]日[为：:]*" + _DATE_CN, compact)
    if matches:
        return _repair_ex_date(_parse_date_tuple(matches[0]), record_date)
    matches = re.findall(
        r"除权[（(]息[）)]日(?:[（(][^）)]{0,12}[）)])?[、及和]?(?:现金)?红利发放日[为：:]*" + _DATE_CN,
        compact)
    if matches:
        return _repair_ex_date(_parse_date_tuple(matches[0]), record_date)
    matches = re.findall(
        r"除权[（(]息[）)]日(?:[（(][^）)]{0,12}[）)])?[为：:]*" + _DATE_CN, compact)
    if matches:
        return _repair_ex_date(_parse_date_tuple(matches[0]), record_date)
    for pat in (
        r"除息日及现金红利发放日[为：:]*" + _DATE_CN,
        r"除权[（(]息[）)]日及现金红利发放日[为：:]*" + _DATE_CN,
        r"除权日[（(]除息日[）)][为：:]*" + _DATE_CN,
        r"A股除息日[为：:]*" + _DATE_CN,
        r"除息日[为：:]*" + _DATE_CN,
        r"除权日[为：:]*" + _DATE_CN,
        r"A股除息日[为：:]*" + _DATE_SLASH,
        r"除息日[为：:]*" + _DATE_SLASH,
        r"除权日[为：:]*" + _DATE_SLASH,
    ):
        m = re.search(pat, compact)
        if m:
            return _repair_ex_date(_parse_date_tuple(m.groups()), record_date)
    table_date = _extract_table_ex_date(spaced, record_date)
    if table_date:
        return table_date
    for marker in ("除权（息）日", "除权(息)日", "除权（息）", "除权(息)"):
        index = spaced.find(marker)
        if index >= 0:
            window = spaced[index:index + 220]
            dates = re.findall(_DATE_SLASH, window) or re.findall(_DATE_CN, window)
            parsed = [_parse_date_tuple(item) for item in dates]
            if len(parsed) >= 2:
                return _repair_ex_date(parsed[1], record_date)
            if len(parsed) == 1:
                return _repair_ex_date(parsed[0], record_date)
    for pat in (
        r"除权除息(?:日)?及(?:现金)?红利发放日[为：:]*" + _DATE_CN,
        r"除权除息日及现金红利发放日[为：:]*" + _DATE_CN,
        r"除权[（(]除息[）)]日[为：:]*" + _DATE_CN,
        r"除权[（(]除息[）)]日[为：:]*" + _DATE_SLASH,
    ):
        m = re.search(pat, compact)
        if m:
            return _repair_ex_date(_parse_date_tuple(m.groups()), record_date)
    # PDF 分页页眉可能插在“月”前（如 002731：除权除息日为 2021 年 7 / 公司名 / 月 14 日）
    for marker in ("除权除息日", "除权（息）日", "除权(息)日", "除权日", "除息日"):
        for m in re.finditer(marker, spaced):
            window = spaced[m.end():m.end() + 200]
            noisy = re.search(
                r"(\d{4})\s*年\s*(\d{1,2})\s*\S[^\d]{0,80}?月\s*(\d{1,2})\s*日", window)
            if noisy:
                return _repair_ex_date(_parse_date_tuple(noisy.groups()), record_date)
    raise ActionParseError("未找到除权除息日")


def extract_record_date(compact: str, spaced: str) -> str | None:
    """股权登记日/权益登记日（缺失返回 None，不猜）。"""
    for pat in (
        r"(?:股权|权益)登记日[为：:]*" + _DATE_CN,
        r"(?:股权|权益)登记日[为：:]*" + _DATE_SLASH,
    ):
        m = re.search(pat, compact)
        if m:
            year, month, day = (int(x) for x in m.groups())
            return f"{year:04d}-{month:02d}-{day:02d}"
    for marker in ("股权登记日", "权益登记日", "股权登记", "权益登记"):
        for m in re.finditer(marker, spaced):
            window = spaced[m.start():m.start() + 180]
            dates = re.findall(_DATE_SLASH, window) or re.findall(_DATE_CN, window)
            if dates:
                year, month, day = (int(x) for x in dates[0])
                return f"{year:04d}-{month:02d}-{day:02d}"
    return None


def _uniq_pairs(items: list[tuple[int, Decimal]]) -> list[tuple[int, Decimal]]:
    latest: dict[Decimal, int] = {}
    for pos, value in items:
        if value not in latest or pos > latest[value]:
            latest[value] = pos
    return [(pos, value) for value, pos in latest.items()]


def _extract_candidates(c: str) -> dict[str, list]:
    out: dict[str, list] = {
        "total": [], "rep": [], "base": [], "cash10": [], "cash1": [],
        "cash1_adj": [], "cash1_summary": [],
        "exr_cash": [], "virtual_cash": [], "tr10": [], "tr1": [], "exr_tr": [],
        "total_cash": [], "total_transfer": [],
    }
    # 总股本
    for pat, scale in (
        (r"(?:总股本|股本总数)(?:为|是|：|:)?([0-9][0-9,]*(?:\.[0-9]+)?)股", 1),
        (r"(?:总股本|股本总数)(?:为|是|：|:)?([0-9][0-9,]*(?:\.[0-9]+)?)万股", 10000),
        (r"股本总额(?:和[^。；]{0,50}?)?(?:均为|为)([0-9][0-9,]*(?:\.[0-9]+)?)股", 1),
        (r"(?:总股本|股本总数)（[^）]{0,30}）(?:为|是)?([0-9][0-9,]*(?:\.[0-9]+)?)股", 1),
        (r"(?:其中)?A股(?:股数)?(?:为)?([0-9][0-9,]*(?:\.[0-9]+)?)股", 1),
        (r"A股总股本(?:（[^）]*）)?[^0-9]{0,140}?([0-9][0-9,]*(?:\.[0-9]+)?)股", 1),
        (r"(?:÷|/)([0-9][0-9,]*(?:\.[0-9]+)?)股", 1),
        (r"÷([0-9][0-9,]*)", 1),
        (r"A股总股本(?:为|是|：|:)?([0-9][0-9,]*(?:\.[0-9]+)?)股", 1),
        (r"其中，?A股股本(?:为|是|：|:)?([0-9][0-9,]*(?:\.[0-9]+)?)股", 1),
        (r"其中[：:]?A股(?:股份|股本)?(?:为)?([0-9][0-9,]*(?:\.[0-9]+)?)股", 1),
        (r"其中[：:]([0-9][0-9,]*(?:\.[0-9]+)?)股A股", 1),
        (r"A股总股份(?:为)?([0-9][0-9,]*(?:\.[0-9]+)?)股", 1),
        (r"A股股本(?:为|是|：|:)?([0-9][0-9,]*(?:\.[0-9]+)?)股", 1),
        (r"公司总股本([0-9][0-9,]*(?:\.[0-9]+)?)股", 1),
        (r"总股本([0-9][0-9,]*(?:\.[0-9]+)?)折算", 1),
        (r"(?:公司)?总股份数(?:为|是|：|:)?([0-9][0-9,]*(?:\.[0-9]+)?)股", 1),
        (r"(?:公司)?(?:现有)?总股本[（(]([0-9][0-9,]*(?:\.[0-9]+)?)[）)]", 1),
        (r"/([0-9][0-9,]+)×10", 1),
    ):
        for m in re.finditer(pat, c):
            pre = c[max(0, m.start() - 25):m.start()]
            if any(w in pre for w in (
                "转增后", "分红后", "变更后", "增至", "变更为", "增加至",
                "本次分配后", "分配后", "实施后总股本", "实施后的", "将增加至", "本次转增后",
                "参与分配", "可参与", "股本基数", "扣除", "剔除", "扣减", "后的",
                "最新", "分红后", "转增后",
            )):
                continue
            if "由" in pre[-8:]:
                continue
            value = int(_D(m.group(1)) * scale)
            if 1_000_000 <= value <= 1_000_000_000_000:
                out["total"].append((m.start(), value))
    # 差异化分红公式里的总股本：现金红利=参与分配股本×每股红利÷总股本=.../T≈X
    for m in re.finditer(r"÷总股本[=＝][^。；]{0,140}?[*/÷]([0-9][0-9,]+)", c):
        value = int(_D(m.group(1)))
        if 1_000_000 <= value <= 1_000_000_000_000:
            out["total"].append((m.start(), value))
    # 总股本增加/变更至 Y 股（实施时最新总股本；排除“转增后/分红后”的股本）
    for m in re.finditer(
        r"(?:公司)?总股本(?:增加至|变更为|变动至|增至)([0-9][0-9,]*(?:\.[0-9]+)?)股", c):
        pre = c[max(0, m.start() - 20):m.start()]
        if any(w in pre for w in ("转增后", "分红后", "实施后", "分配后", "权益分派后")):
            continue
        value = int(_D(m.group(1)))
        if 1_000_000 <= value <= 1_000_000_000_000:
            out["total"].append((m.start(), value))
    # 总股本变动后的最终值：由 X 股变动/增加/减少至 Y 股
    for m in re.finditer(
        r"(?:总股本|股本总数|股份总数)[^。；]{0,12}?(?:由|从)[0-9][0-9,]*股"
        r"(?:变更|变动|增加|减少|增至|减至|变更为|减少到|增加到|变动至|增加至|减少至|变动为)"
        r"([0-9][0-9,]*(?:\.[0-9]+)?)股",
        c,
    ):
        value = int(_D(m.group(1)))
        if 1_000_000 <= value <= 1_000_000_000_000:
            out["total"].append((m.start(), value))
    # 回购股份
    rep_patterns = (
        r"回购(?:专用证券账户|专户)(?:中)?(?:持有|持有公司股份|持有股票数量|股份数|股份数量|已回购股份|累计已回购的股份|累计已回购股份)?(?:为|是)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"回购(?:专用证券账户|专户)(?:中)?(?:持有|持有公司股份|持有股票数量|股份数|股份数量|已回购股份)?(?:为|是)?([0-9][0-9,]*(?:\.[0-9]+)?)万股",
        r"已回购股份(?:数|数量)?(?:为)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"剔除已回购股份([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"回购股份([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"回购专用(?:证券)?账户所持有的?本公司股份([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"回购专用证券账户中股份总数([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"回购专用证券账户中的?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"回购专用证券账户中股份([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"回购专户的?股数为([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"回购专用账户的?股数为([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"扣减回购专用证券账户中股份总数([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"扣减回购专用(?:证券)?账户中(?:的)?(?:股份|股份总数)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"(?:回购专用(?:证券)?账户|回购专户)(?:中|内)?(?:的)?(?:持有|所持有|持有的)?(?:本公司)?(?:股份数|股份数量|股份|股票)?(?:数量|总数|股数)?(?:的)?(?:为|是)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"回购专用证券账户中已回购的A股股份合计([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"回购(?:专用)?(?:证券)?账户中已回购的?A?股?股份合计([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"回购专户中已回购的?A?股?股份合计([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"回购(?:专用)?(?:证券)?账户中股份(?:数量|数)?(?:为)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"回购专户(?:中)?(?:的)?(?:股份|股票)(?:数量|数)?(?:为)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"扣除(?:不参与(?:利润)?分配的)?回购(?:专用)?(?:证券)?账户(?:中)?(?:的)?(?:回购)?股份(?:数量|数)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"扣减(?:不参与(?:利润)?分配的)?回购(?:专用)?(?:证券)?账户(?:中)?(?:的)?(?:回购)?股份(?:数量|数)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"扣除已回购股份([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"回购(?:专户|专用证券账户)?(?:中)?(?:持有)?(?:的)?(?:公司)?(?:股份|股票)(?:数量|数)?(?:为)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"回购(?:专户|专用证券账户)?持股(?:数量|数)?(?:为)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"回购(?:专户|专用证券账户|专用账户)(?:中)?(?:的)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"回购专户持有的?公司?股票([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"回购股份(?:数|数量)?(?:为)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"回购[^。；]{0,40}?股份([0-9][0-9,]*(?:\.[0-9]+)?)股",
    )
    for m in re.finditer(
        r"([0-9][0-9,]*(?:\.[0-9]+)?)-([0-9][0-9,]*(?:\.[0-9]+)?)=([0-9][0-9,]*(?:\.[0-9]+)?)股", c):
        value = int(_D(m.group(2)))
        if 0 < value <= 1_000_000_000_000:
            out["rep"].append((m.start(), value))
    for pat in rep_patterns:
        for m in re.finditer(pat, c):
            value = int(_D(m.group(1)) * (10000 if "万股" in m.group(0) else 1))
            if 0 < value <= 1_000_000_000_000 and (value == 0 or value >= 1000):
                out["rep"].append((m.start(), value))
    # 参与分配股本
    base_patterns = (
        r"实际参与分配(?:的)?(?:总股本|股本总数|股本|股份总数|股份数量)(?:为|是|：|:)?([0-9][0-9,]*(?:\.[0-9]+)?)万股",
        r"实际参与分配(?:的)?(?:总股本|股本总数|股本|股份总数|股份数量)(?:为|是|：|:)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"本次实际参与分配的股本数为([0-9][0-9,]*(?:\.[0-9]+)?)万股",
        r"本次实际参与分配的股本数为([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"本次实际参与分配的A股股份数为([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"实际参与分配的A股股份数为([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"可参与(?:权益分派|利润分配)的股份(?:数量|总数)?(?:为)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"以公司A股股数([0-9][0-9,]*(?:\.[0-9]+)?)股为基数",
        r"扣除[^。；]{0,80}?([0-9][0-9,]*(?:\.[0-9]+)?)股后为([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"剔除[^。；]{0,80}?([0-9][0-9,]*(?:\.[0-9]+)?)股后的(?:总股本|股本总数|股本)([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"扣除[^。；]{0,80}?([0-9][0-9,]*(?:\.[0-9]+)?)股后的(?:总股本|股本总数|股本)([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"本次发放现金红利的股本基数为([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"参与分红的股份总数为([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"参与分配的股本总数为([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"实际参与分配的股份数为([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"实际参与分配的股本数为([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"参与分配的股本总数(?:为)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"分红派息股权登记日股本总数[^0-9]{0,40}?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"股本总数（包括A股及H股）(?:为|是)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"公司A股总股本剔除已回购股份[0-9,]+股后的([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"其中，?A股股本([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"A股实际参与分配的股本为([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"剔除已回购股份0股后的([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"总股本扣除回购[^。；]{0,40}?股份数为([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"以公司现有总股本剔除已回购股份0股后的([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"本次实际参与分配(?:的)?(?:A股)?(?:股份数|股份总数|股本数|股本总数)(?:为)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"实际参与分配的(?:A股)?(?:股份数|股份总数|股本数|股本总数)(?:为)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"可参与分配的A股股数([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"扣除[^。；]{0,80}?股后的余额为([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"实际以([0-9][0-9,]*(?:\.[0-9]+)?)股为基数",
        r"以现有总股本([0-9][0-9,]*(?:\.[0-9]+)?)股为基数",
        r"以现有总股本([0-9][0-9,]*(?:\.[0-9]+)?)股测算",
        r"以现有总股本([0-9][0-9,]*(?:\.[0-9]+)?)股为基数测算",
        r"公司A股总股本([0-9][0-9,]*(?:\.[0-9]+)?)股扣除[^。；]{0,40}?([0-9][0-9,]*(?:\.[0-9]+)?)股后的(?:股份|股本)([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"以公司现有A股总股本([0-9][0-9,]*(?:\.[0-9]+)?)股剔除已回购股份[0-9,.]+股后可参与分配的A股股数([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"以公司现有总股本剔除已回购股份[0-9,.]+股后的([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"总股本([0-9][0-9,]*(?:\.[0-9]+)?)股[，,]?(?:扣除|扣减|剔除|减去)[^。；]{0,80}?([0-9][0-9,]*(?:\.[0-9]+)?)股(?:后)?(?:为基数|即以)",
        r"(?:总股本|股本)([0-9][0-9,]*(?:\.[0-9]+)?)股[，,]?(?:扣除|扣减|剔除|减去)[^。；]{0,60}?([0-9][0-9,]*(?:\.[0-9]+)?)股[，,]?以此为基数",
        r"股本([0-9][0-9,]*(?:\.[0-9]+)?)股减去[^。；]{0,50}?([0-9][0-9,]*(?:\.[0-9]+)?)股得出([0-9][0-9,]*(?:\.[0-9]+)?)股?",
        r"总股本([0-9][0-9,]*(?:\.[0-9]+)?)股[^。；]{0,30}?扣除[^。；]{0,80}?([0-9][0-9,]*(?:\.[0-9]+)?)股[^。；]{0,20}?即以([0-9][0-9,]*(?:\.[0-9]+)?)股为基数",
        r"本次实际参与分配的公司A股股份总数为([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"实际参与(?:本次)?(?:权益分派|利润分配)的?(?:A股)?(?:股份|股本)(?:数|总数)?(?:为)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"本次参与分配的(?:股份|股本)(?:数|总数)?(?:为)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"([0-9][0-9,]*(?:\.[0-9]+)?)股为基准",
        r"总股份数(?:为|是|：|:)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"A股股本([0-9][0-9,]*)股扣除[^。；]{0,60}?([0-9][0-9,]*)股后的([0-9][0-9,]*)股",
        r"可予分配股份([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"可(?:享有参与利润分配的)?(?:股份|股本)(?:总数|总额)?(?:为)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"剔除[^。；]{0,60}?后的(?:股份总数|股本|总股本|股份数)(?:为)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"剔除[^。；]{0,60}?后的([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"A股股本(?:为|是|：|:)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"([0-9][0-9,]*(?:\.[0-9]+)?)股作为分配(?:股本)?基数",
        r"([0-9][0-9,]*(?:\.[0-9]+)?)-([0-9][0-9,]*(?:\.[0-9]+)?)=([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"总股本([0-9][0-9,]*)股为基数[，,]?扣除[^。；]{0,60}?([0-9][0-9,]*)股",
        r"实际参与分配的?总?股数为([0-9][0-9,]*(?:\.[0-9]+)?)股",
    )
    for pat in base_patterns:
        for m in re.finditer(pat, c):
            groups = [int(_D(x) * (10000 if "万股" in m.group(0) else 1)) for x in m.groups()]
            if len(groups) >= 3:
                value = groups[-1]
            elif len(groups) == 2 and any(k in pat for k in ("扣除", "扣减", "剔除", "减去")) and "后的" not in pat and "后为" not in pat:
                value = groups[0] - groups[1]
            else:
                value = groups[-1] if ("后为" in m.group(0) or "后的" in m.group(0)) else groups[0]
            if 1_000_000 <= value <= 1_000_000_000_000:
                out["base"].append((m.start(), value))
    # “总股本 X 股（除持有 Y 股...外）为基数” → 参与分配股本 = X - Y
    for m in re.finditer(
        r"总股本([0-9][0-9,]*)股[（(]除[^）)]{0,100}?([0-9][0-9,]*)股[^）)]{0,30}?外[）)]为基数", c):
        first = int(_D(m.group(1)))
        second = int(_D(m.group(2)))
        if first > second and 1_000_000 <= first - second <= 1_000_000_000_000:
            out["base"].append((m.start(), first - second))
    for m in re.finditer(r"[（(]([0-9][0-9,]*)股?-([0-9][0-9,]*)股?[）)]", c):
        first = int(_D(m.group(1))); second = int(_D(m.group(2)))
        if first > second >= 0 and 1_000_000 <= first - second <= 1_000_000_000_000:
            out["base"].append((m.start(), first - second))
    for m in re.finditer(r"以([^。；;]{0,220}?)为基数", c):
        clause = m.group(1)
        head = re.match(r"\s*([0-9][0-9,]*(?:\.[0-9]+)?)(万股|股)", clause)
        if head and any(w in clause for w in ("（", "(", "根据", "即")):
            head_value = int(_D(head.group(1)) * (10000 if head.group(2) == "万股" else 1))
            if 1_000_000 <= head_value <= 1_000_000_000_000:
                out["base"].append((m.start(), head_value))
                continue
        nums = [
            int(_D(mm.group(1)) * (10000 if mm.group(2) == "万股" else 1))
            for mm in re.finditer(r"([0-9][0-9,]*(?:\.[0-9]+)?)(万股|股)", clause)
        ]
        nums = [v for v in nums if 1_000_000 <= v <= 1_000_000_000_000]
        if len(nums) >= 2 and (
            any(w in clause for w in ("扣除", "扣减", "剔除", "减去"))
            or ("除" in clause and "外" in clause)
        ):
            if "即" in clause or "后的" in clause and "即" in clause:
                value = nums[-1]
            elif nums[0] > nums[1]:
                value = nums[0] - nums[1]
            else:
                value = nums[-1]
            if 1_000_000 <= value <= 1_000_000_000_000:
                out["base"].append((m.start(), value))
            continue
        for mm in re.finditer(r"([0-9][0-9,]*(?:\.[0-9]+)?)(万股|股)", clause):
            value = int(_D(mm.group(1)) * (10000 if mm.group(2) == "万股" else 1))
            if 1_000_000 <= value <= 1_000_000_000_000:
                out["base"].append((m.start() + mm.start(), value))
    # 名义每 10 股派现
    for pat in (
        r"每10股(?:派发现金红利|派发现金红利股利|派发现金股利|派发现金分红|派发现金|派现金|派送|派息|派发)(?:（含税）|\(含税\))?(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"每10股分配(?:现金)?(?:股利|红利|利润|现金)(?:（含税）|\(含税\))?(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"每10股(?:派息|派发现金红利|派现金|派)(?:（含税）|\(含税\))?(?:（元）|\(元\))?[：:]([0-9]+(?:\.[0-9]+)?)",
        r"每10股送(?:红?股)?[0-9]+(?:\.[0-9]+)?股[，,]?派(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"每10股派现金(?:红利|股利|股息)(?:（含税）|\(含税\))?(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"每10股(?:派息|派发现金红利|派发现金股利|派现金|派)(?:（含税）|\(含税\))?(?:（元）|\(元\))?[：:]([0-9]+(?:\.[0-9]+)?)",
        r"每10股派(?:（含税）|\(含税\))?(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"每10股派(?:人民币)?现金(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"每10股派送现金(?:（含税）|\(含税\))?(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"每10股派发(?:人民币)?现金红利(?:（含税）|\(含税\))?(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"每10股现金分红(?:（含税）|\(含税\))?(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"每10股派(?:（含税）|\(含税\))?([0-9]+(?:\.[0-9]+)?)元人民币现金",
        r"每10股股息为(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"每10股派送现金股利(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"每10股派(?:送)?现金股利(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"每10股(?:派发现金红利|派发现金股利|派发现金分红|派发现金|派现金|派送|派息|派发)(?:人民币)?([0-9]+(?:\.[0-9]+)?)（含税）",
        r"每10股(?:派发现金红利|派发现金股利|派发现金分红)(?:人民币)?([0-9]+(?:\.[0-9]+)?)[，,；;]",
    ):
        for m in re.finditer(pat, c):
            pre = _sentence_prefix(c, m.start())
            local_pre = pre[-120:]
            if any(w in local_pre for w in _TAX_STRONG_WORDS) or any(w in pre for w in _EXR_WORDS):
                continue
            if _has_cumulative(local_pre) or any(w in local_pre for w in _REPO_PRICE_WORDS):
                continue
            out["cash10"].append((m.start(), _D(m.group(1))))
    # 每股 entitlement 明示值
    for pat in (
        r"每股分配比例[^。；]{0,25}?每股现金红利(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"A股(?:末期|中期|年度末期)?每股现金红利(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"A股(?:末期|中期)?每股派发现金股息(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"A股每股现金股息(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"A股每股派发[^。；]{0,25}?现金红利(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"每股派发[^。；]{0,25}?现金红利(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"每股派发现金股息(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"每股现金股息(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"每股现金红利(?:为|是|=|＝|：|:)?(?:（含税）|\(含税\))?(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"每股(?:实际)?派发现金红利(?:为|是)?(?:（含税）|\(含税\))?(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"确定每股派发现金红利为(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"每1股派(?:发现金红利|发现金|派息)?(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"向全体股东每股派发现金红利(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"(?:实际分派的|每股实际分派的?)(?:每股)?现金红利(?:为|是)?([0-9]+(?:\.[0-9]+)?)元",
        r"实际分派的每股现金红利(?:为|是)?([0-9]+(?:\.[0-9]+)?)元",
        r"每股实际分派的?现金红利为([0-9]+(?:\.[0-9]+)?)元",
    ):
        for m in re.finditer(pat, c):
            sentence = _sentence_text(c, m.start())
            pre = _sentence_prefix(c, m.start())
            local_pre = pre[-120:]
            if any(w in local_pre for w in _TAX_STRONG_WORDS) or any(w in pre for w in _EXR_WORDS):
                continue
            if _has_cumulative(local_pre) or any(w in local_pre for w in _REPO_PRICE_WORDS):
                continue
            if any(w in sentence for w in (
                "虚拟分派", "按总股本折算", "按A股总股本折算",
                "除权除息价格", "除权（息）参考", "除权(息)参考", "除息价格",
                "除权参考", "现金分红总额", "÷总股本", "/总股本", "按总股本", "按A股总股本",
            )):
                continue
            out["cash1"].append((m.start(), _D(m.group(1))))
    # 调整后/由 X 调整为 Y：优先采用最终值
    for pat in (
        r"每股(?:派发)?现金红利由[0-9]+(?:\.[0-9]+)?元(?:（含税）|\(含税\))?调整为([0-9]+(?:\.[0-9]+)?)元",
        r"调整后每股(?:派发)?现金红利(?:为)?(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"调整后每股派发现金红利(?:为)?(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"每股派发现金红利调整为(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"每股现金红利(?:为)?(?:人民币)?([0-9]+(?:\.[0-9]+)?)元(?:（含税）|\(含税\))?[^。；]{0,20}?四舍五入后每股派发现金红利为([0-9]+(?:\.[0-9]+)?)元",
        r"每股(?:派发)?现金红利(?:为)?(?:人民币)?([0-9]+(?:\.[0-9]+)?)元[（(]调整后",
    ):
        for m in re.finditer(pat, c):
            sentence = _sentence_text(c, m.start())
            if any(w in sentence for w in _TAX_STRONG_WORDS) or any(w in sentence for w in _REPO_PRICE_WORDS):
                continue
            value = _D(m.groups()[-1])
            out["cash1_adj"].append((m.start(), value))
    # 合并分配/合计每股（多期合并后的最终比例）
    for pat in (
        r"(?:合计|共计)(?:向全体股东)?(?:A股)?每股(?:派发)?(?:现金红利|现金股利|现金股息)(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"A股每股现金红利([0-9]+(?:\.[0-9]+)?)元[，,]?为[^。；]{0,60}?合并后的分配比例",
        r"每10股派(?:发现金红利)?(?:人民币)?([0-9]+(?:\.[0-9]+)?)元[^。；]{0,200}?(?:共同构成|合并)",
        r"每10股派(?:发现金红利)?(?:人民币)?([0-9]+(?:\.[0-9]+)?)元（含税）[^。；]{0,30}?由[^。；]{0,160}?共同构成",
        r"重要提示[^。；]{0,200}?每10股派(?:发现金红利)?(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
    ):
        for m in re.finditer(pat, c):
            sentence = _sentence_text(c, m.start())
            if any(w in sentence for w in _TAX_STRONG_WORDS) or any(w in sentence for w in _REPO_PRICE_WORDS):
                continue
            value = _D(m.group(1))
            if "每10股" in m.group(0):
                value = value / 10
            out["cash1_summary"].append((m.start(), value))
    # ex-rights 明示每股现金
    for pat, div10 in (
        (r"按(?:公司)?总股本折算每10股现金红利[^。；]{0,140}?[=＝]([0-9]+(?:\.[0-9]+)?)元", True),
        (r"按(?:公司)?总股本折算的?每10股现金分红(?:比例|金额)?[^。；]{0,140}?[=＝]([0-9]+(?:\.[0-9]+)?)元", True),
        (r"每10股现金红利[^。；]{0,80}?[=＝]([0-9]+(?:\.[0-9]+)?)元", True),
        (r"每10股派息（含税）[^。；]{0,80}?[=＝]([0-9]+(?:\.[0-9]+)?)元", True),
        (r"按总股本折算每10股现金分红(?:比例|金额)?[^。；]{0,120}?[=＝]([0-9]+(?:\.[0-9]+)?)元/10股", True),
        (r"按总股本计算的每10股现金分红金额为([0-9]+(?:\.[0-9]+)?)元", True),
        (r"即每股现金红利(?:为|[=＝])?([0-9]+(?:\.[0-9]+)?)元", False),
        (r"每股现金红利(?:应)?(?:以|为)?[≈=]?([0-9]+(?:\.[0-9]+)?)元/股", False),
        (r"虚拟分派的(?:A股)?(?:每股)?现金红利[^。；]{0,180}?[≈=]([0-9]+(?:\.[0-9]+)?)元(?:/股)?", False),
        (r"每股现金红利[^。；]{0,120}?[=≈]([0-9]+(?:\.[0-9]+)?)元/股", False),
        (r"按总股本折算的?每10股现金分红(?:比例|金额)?[^。；]{0,160}?(?:[=＝]|为|即)([0-9]+(?:\.[0-9]+)?)元", True),
        (r"按总股本折算每股现金分红的?比例[=＝]([0-9]+(?:\.[0-9]+)?)元", False),
        (r"按总股本折算每股现金分红比例[^。；]{0,80}?[-－]([0-9]+(?:\.[0-9]+)?)元", False),
        (r"按A股股本折算每股现金分红比例[^。；]{0,80}?[-－]([0-9]+(?:\.[0-9]+)?)元", False),
        (r"按公司总股本（含回购股份）折算每10股现金分红(?:（含税）|\(含税\))?(?:金额|比例)?[^。；]{0,180}?(?:即|[=＝])([0-9]+(?:\.[0-9]+)?)元", True),
        (r"每股现金红利[^。；]{0,140}?[≈=]([0-9]+(?:\.[0-9]+)?)元(?![/股])", False),
        (r"(?:按)?A股股本折算每股现金分红[^。；]{0,200}?[=＝]([0-9]+(?:\.[0-9]+)?)元/股", False),
        (r"折算每股现金分红[^。；]{0,200}?[=＝]([0-9]+(?:\.[0-9]+)?)元/股", False),
        (r"每股现金红利的比例[^。；]{0,160}?[≈=]([0-9]+(?:\.[0-9]+)?)(?![\d,元])", False),
        (r"每股现金红利（[^）]{0,40}）[^。；]{0,120}?[≈=]([0-9]+(?:\.[0-9]+)?)元", False),
        (r"(?:参考价|除权除息价格)[^。；]{0,80}?[-－]([0-9]+(?:\.[0-9]+)?)元/股", False),
        (r"(?:参考价|除权除息价格)[^。；]{0,80}?[-－]([0-9]+(?:\.[0-9]+)?)元。", False),
    ):
        for m in re.finditer(pat, c):
            sentence = _sentence_text(c, m.start())
            pre = _sentence_prefix(c, m.start())
            if any(w in pre for w in _TAX_STRONG_WORDS):
                continue
            prefix_in_match = m.group(0)[:m.start(1) - m.start()]
            if any(w in sentence for w in _REPO_PRICE_WORDS):
                continue
            if "回购价格" in m.group(0) or "价格上限" in m.group(0) or "元/股" in prefix_in_match:
                continue
            if "B股" in sentence or "港元" in sentence or "港币" in sentence:
                continue
            if "H股" in sentence and "A股" not in sentence:
                continue
            if not div10 and "每10股" in sentence and ("*10" in m.group(0) or "÷10" in sentence or "每10股" in m.group(0)):
                continue
            if div10 and ("总股本*10" in m.group(0) or "总额/公司总股本" in m.group(0)):
                continue
            value = _D(m.group(1))
            if div10:
                value = value / 10
            out["exr_cash"].append((m.start(), value))
    # 公告明示“虚拟分派的现金红利=...=X（元/股）”：差异化分红 ex-rights 口径
    for m in re.finditer(
        r"虚拟分派的现金红利[^。；]{0,260}?[≈=]([0-9]+(?:\.[0-9]+)?)[（(]元/股[）)]",
        c,
    ):
        out["virtual_cash"].append((m.start(), _D(m.group(1))))
    for m in re.finditer(
        r"虚拟分派的现金红利[^。；]*?[≈=]([0-9]+\.[0-9]+)元/股", c):
        out["exr_cash"].append((m.start(), _D(m.group(1))))
    # 名义每 10 股送转
    for pat, kind in (
        (r"每10股转增(?:股本)?(?:股份)?(?:人民币)?([0-9]+(?:\.[0-9]+)?)股", "transfer"),
        (r"每10股以资本公积(?:金)?转增(?:股本)?(?:股份)?([0-9]+(?:\.[0-9]+)?)股", "transfer"),
        (r"每10股送(?:红?股)?([0-9]+(?:\.[0-9]+)?)股", "bonus"),
    ):
        for m in re.finditer(pat, c):
            pre = _sentence_prefix(c, m.start())
            if any(w in pre for w in _EXR_WORDS):
                continue
            value = _D(m.group(1))
            if value > 0:
                out["tr10"].append((m.start(), kind, value))
    for pat, kind in (
        (r"每股转增(?:股份|股本)?(?:数量|比例)?(?:为|是|[=＝:：])?([0-9]+(?:\.[0-9]+)?)股", "transfer"),
        (r"每股送股(?:比例)?(?:为|是|[=＝:：])?([0-9]+(?:\.[0-9]+)?)股", "bonus"),
        (r"每股(?:派送|派发|送)(?:红股|股票)(?:比例)?(?:为|是|[=＝:：])?([0-9]+(?:\.[0-9]+)?)股", "bonus"),
    ):
        for m in re.finditer(pat, c):
            pre = _sentence_prefix(c, m.start())
            if any(w in pre for w in _EXR_WORDS):
                continue
            value = _D(m.group(1))
            if value > 0:
                out["tr1"].append((m.start(), kind, value))
    # “每 10 股派现金……，送红股 X 股”：送红股省略“每10股”前缀，沿用同句每10股口径
    for m in re.finditer(r"送红股([0-9]+(?:\.[0-9]+)?)股", c):
        pre = _sentence_prefix(c, m.start())
        if "每10股" not in pre or pre.rstrip().endswith("每10股送") or "每股" in pre[-8:]:
            continue
        if any(w in pre for w in _EXR_WORDS):
            continue
        value = _D(m.group(1))
        if value > 0:
            out["tr10"].append((m.start(), "bonus", value))
    # ex-rights 明示送转比例
    for pat, div10 in (
        (r"每10股转增股份(?:数|数量)?[^。；]{0,120}?[=＝]([0-9]+(?:\.[0-9]+)?)股", True),
        (r"按总股本计算的每10股转增股份([0-9]+(?:\.[0-9]+)?)股", True),
        (r"即每股转增股份(?:为|[=＝])?([0-9]+(?:\.[0-9]+)?)股", False),
        (r"虚拟分派的(?:每股)?(?:流通股份变动比例|股份变动比例)[^。；]{0,180}?[≈=]([0-9]+(?:\.[0-9]+)?)", False),
        (r"虚拟分派的(?:每股)?(?:流通股份变动比例|股份变动比例)[^。；]*?[≈=]([0-9]+\.[0-9]+)", False),
        (r"每10股转增股份(?:数|数量)?(?:为|[=＝])?([0-9]+(?:\.[0-9]+)?)股", True),
    ):
        for m in re.finditer(pat, c):
            pre = _sentence_prefix(c, m.start())
            if any(w in pre for w in _TAX_WORDS):
                continue
            if pat.startswith("每10股转增股份") and not any(w in pre for w in _EXR_WORDS):
                continue
            value = _D(m.group(1))
            if div10:
                value = value / 10
            if value > 0:
                out["exr_tr"].append((m.start(), value))
    # 实际分红总额
    total_cash_patterns = (
        r"(?:合计|共计|共)(?:拟)?派发(?:A股)?(?:现金红利|现金分红|现金股利|现金)(?:约)?(?:人民币)?([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"(?:合计|共计|共)(?:拟)?派发现金红利(?:约)?(?:人民币)?([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"(?:合计|共计|共)(?:拟)?派发现金股利([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"(?:共计|合计|共)现金红利([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"(?:共计|合计|共)派发([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"实际分配现金股利共计([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"实际(?:利润分配|派发现金分红|现金分红|派发现金红利)(?:总额)?[^。；]{0,240}?([0-9][0-9,]{3,}\.[0-9]{2})(亿元|万元|元)",
        r"(?:本次)?(?:实际)?(?:现金分红|利润分配)(?:总额)?(?:为|=|：|:)?([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"(?:分红|派发现金红利)总额(?:为|=|：|:)?([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"派发现金红利(?:人民币)?([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"派发现金股利([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"共计(?:人民币)?([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"现金分红金额预计([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"现金分红金额(?:为|预计|约)?([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"实际现金分红(?:的)?总金额[^。；]{0,120}?([0-9][0-9,]*\.[0-9]{2})(亿元|万元|元)",
        r"分红总金额(?:为|=|：|:)?([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"派发A股现金红利(?:人民币)?([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"A股现金分红总额[^。；]{0,80}?([0-9][0-9,]*\.[0-9]{2})(亿元|万元|元)",
        r"本次实际A股现金分红总额[^。；]{0,80}?([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"本次实际现金分红总额[^。；]{0,80}?([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"(?:现金红利|现金股利|现金分红)总额(?:为|：|:)?(?:人民币)?([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"(?:本次)?现金分红总额[^。；]{0,140}?[=＝]([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"现金分红总额÷总股本[^。；]{0,60}?[=＝]([0-9][0-9,]*(?:\.[0-9]+)?)(元)",
        r"其中[，,]?A股(?:共计)?派发(?:现金红利|现金股利|现金分红)(?:约)?(?:人民币)?([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"共计派发(?:现金红利|现金股利|现金分红)(?:人民币)?([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"(?:合计|共计|共)(?:拟)?派送(?:现金红利|现金股利|现金分红)(?:人民币)?([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"(?:合计|共计)(?:发放|派发|分配)现金红利(?:人民币)?([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"(?:合计|共计|共)(?:拟)?(?:派发|派送|发放|分配)现金(?:红利|股利|分红)(?:人民币)?([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"现金分红总额(?:（元）|\(元\))?[：:]([0-9][0-9,]*(?:\.[0-9]+)?)(元)?",
        r"实际派发现金红利(?:总额)?(?:为|：|:)?(?:人民币)?([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"共分配(?:现金红利|现金股利)?(?:人民币)?([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
    )
    for pat in total_cash_patterns:
        for m in re.finditer(pat, c):
            pre = c[max(0, m.start() - 8):m.start()]
            if "每股" in pre or "每10股" in pre or "每1股" in pre:
                continue
            sentence = _sentence_text(c, m.start())
            local = c[max(0, m.start() - 24):m.end() + 12]
            if any(w in local for w in _BAD_TOTAL_WORDS) or _has_cumulative(local):
                continue
            if "视同现金分红" in sentence or "视同分红" in sentence or "回购" in sentence and "视同" in sentence:
                continue
            value = _D(m.group(1))
            if m.group(2) == "亿元":
                value *= 100_000_000
            elif m.group(2) == "万元":
                value *= 10000
            if 1000 <= value <= 10_000_000_000_000:
                out["total_cash"].append((m.start(), value))
    # 实际转增总数
    for pat in (
        r"(?:共计|合计|实际)转增(?:股本|股份)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"转增股本([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"转增股份(?:总数|数)?(?:为)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"转增([0-9][0-9,]*(?:\.[0-9]+)?)股",
    ):
        for m in re.finditer(pat, c):
            pre4 = c[max(0, m.start() - 4):m.start()]
            pre12 = c[max(0, m.start() - 12):m.start()]
            if "每10股" in pre4 or "每股" in pre4 or "转增后" in pre12:
                continue
            sentence = _sentence_text(c, m.start())
            if "转增后" in sentence[:20] or "实际参与转增" in sentence:
                continue
            value = int(_D(m.group(1)))
            if 1000 <= value <= 1_000_000_000_000:
                out["total_transfer"].append((m.start(), value))
    return out


def _matches_precision(candidate: Decimal, exact: Decimal) -> bool:
    places = _dec_places(candidate)
    quant = Decimal(1).scaleb(-places)
    rounded = exact.quantize(quant, rounding=ROUND_HALF_UP)
    truncated = exact.quantize(quant, rounding=ROUND_DOWN)
    if candidate == rounded or candidate == truncated:
        return True
    # 公告用“≈”四舍五入，且正文数字可能被列表序号粘连（如 0.2988 + “3、”≈0.29883）；
    # 只接受极小的近似误差（<=0.00008），避免把 0.21047 误认成 0.21 这类真实差异。
    return abs(candidate - exact) <= Decimal("0.00008")


def _pick_consistent(
    candidates: list[tuple[int, Decimal]], exact: Decimal
) -> tuple[Decimal | None, list[Decimal]]:
    consistent = []
    inconsistent = []
    for pos, cand in candidates:
        if _matches_precision(cand, exact):
            consistent.append((pos, cand))
        else:
            inconsistent.append(cand)
    if not consistent:
        return None, inconsistent
    consistent.sort(key=lambda pc: (-_dec_places(pc[1]), abs(pc[1] - exact), -pc[0]))
    return consistent[0][1], inconsistent


def _unexplained_inconsistent(
    inconsistent: list[Decimal], total_amount: Decimal | None, share_counts: set[int]
) -> list[Decimal]:
    """比例候选与“总额/当前股本”不一致时，若能被另一个候选股本解释（调整前旧股本）则不算矛盾。"""
    out: list[Decimal] = []
    for cand in inconsistent:
        explained = False
        if total_amount is not None and total_amount > 0:
            for shares in share_counts:
                if shares and shares > 0 and _matches_precision(cand, total_amount / Decimal(shares)):
                    explained = True
                    break
        if not explained:
            out.append(cand)
    return out


def _choose_shares(cands: dict[str, list], a_only: bool) -> tuple[int | None, int, int | None, list[str]]:
    tot = _uniq_pairs(cands["total"])
    rep = _uniq_pairs(cands["rep"])
    base = _uniq_pairs(cands["base"])
    tot_opts = [v for _, v in tot] or [None]
    rep_values = {v for _, v in rep if v > 0}
    rep_opts = sorted({0} | {v for _, v in rep})
    base_opts = sorted({v for _, v in base})
    best = None
    for T0 in tot_opts:
        for R in rep_opts:
            if T0 is not None and R > T0:
                continue
            bset = set(base_opts)
            if T0 is not None and R is not None:
                bset.add(T0 - R)
            for B in sorted(bset, reverse=True):
                if B <= 0:
                    continue
                T = T0
                if T is None and R > 0:
                    # 公告只给“扣除回购 R 股后的 B 股为基数”，未直接给总股本时：总股本 = B + R
                    T = B + R
                if T is not None and B + R > T:
                    continue
                if T is not None and B < T * 0.2:
                    continue
                if T is None and R != 0:
                    continue
                tpos = dict((v, p) for p, v in tot).get(T0, 0)
                bpos = dict((v, p) for p, v in base).get(B, 0)
                rpos = dict((v, p) for p, v in rep).get(R, 0)
                score = (
                    1 if T is not None else 0,
                    1 if B in base_opts else 0,
                    1 if (T is not None and B + R <= T) else 0,
                    1 if R in rep_values else 0,
                    1 if R in rep_opts else 0,
                    tpos,
                    1 if (T is not None and R is not None and R > 0 and B == T - R) else 0,
                    1 if (T is not None and R == 0 and B == T) else 0,
                    -B,
                    bpos,
                    rpos,
                )
                if best is None or score > best[0]:
                    best = (score, T, R, B)
    if best is None:
        return None, 0, None, []
    _, T, R, B = best
    if T is None and R == 0 and B is not None and not a_only:
        T = B
    return T, R, B, []


_IMPL_MARKERS = (
    "本次实施的", "本次实施权益", "本次权益分派方案为", "本次利润分配方案为",
    "A股派息方案为", "二、权益分派方案", "二、分配方案", "二、A股权益分派方案",
    "二、利润分配方案", "二、本次实施", "二、分配、转增股本方案", "二、权益分配方案",
    "权益分派方案为", "利润分配方案为", "分红派息方案为", "分派方案为",
)
# 章节标题形式的实施方案（如“二、权益分派方案”“二、本次实施的2020年度分红派息方案”）；
# 摘要里的“3、本次实施的分配方案与股东大会……”不是实施方案正文。
_IMPL_HEADING_RE = re.compile(
    r"[一二三四五六七八九十]+、(?:本次实施的|权益分派方案|分配方案|利润分配方案|"
    r"A股权益分派方案|权益分配方案|分配、转增股本方案|分红派息方案)")


def _find_impl_start(compact: str) -> int:
    headings = [m.start() for m in _IMPL_HEADING_RE.finditer(compact)]
    if headings:
        return headings[-1]
    positions = [compact.find(m) for m in _IMPL_MARKERS if compact.find(m) >= 0]
    return min(positions) if positions else 0


def _final_plan_start(compact: str, impl_start: int, cands: dict | None = None) -> int:
    """比例调整公告以“调整为/调整后”之后的最终方案为准；只取后面仍有比例候选的锚点。"""
    anchors = {impl_start}
    for token in ("调整为", "调整后", "重新计算", "调整如下", "调整方案如下"):
        start = 0
        while True:
            idx = compact.find(token, start)
            if idx < 0:
                break
            anchors.add(idx + len(token))
            start = idx + 1
    if cands is None:
        idx = compact.rfind("调整为")
        return max(impl_start, idx + len("调整为")) if idx >= 0 else impl_start
    ratio_positions = sorted({
        pos for key in ("cash10", "cash1", "tr10", "tr1") for pos, *_ in cands.get(key, [])
    })
    best = impl_start
    for anchor in sorted(anchors):
        if anchor <= best:
            continue
        if any(pos >= anchor for pos in ratio_positions):
            best = anchor
    return best


def _prefer_final(items: list, final_start: int) -> list:
    if not items:
        return items
    kept = [item for item in items if item[0] >= final_start]
    return kept if kept else items


def _repair_tenfold_unit(candidates: list[tuple[int, Decimal]], exact: Decimal) -> Decimal | None:
    """公告把每 10 股口径误写成元/股（如 000671 写 3.784084 实为 0.3784084）时按总额/总股本纠正。"""
    for _, cand in candidates:
        if cand > 0 and cand > exact * 5 and _matches_precision(cand / 10, exact):
            return exact.quantize(Decimal("0.0000001"), rounding=ROUND_HALF_UP)
    return None


def _select_e_unique(cands: dict, compact: str, impl_start: int) -> list[tuple[int, Decimal]]:
    E_all = _uniq_pairs(
        [(pos, v / 10) for pos, v in cands["cash10"]] + list(cands["cash1"]))
    adj_e = _uniq_pairs(cands["cash1_adj"])
    summary_e = _uniq_pairs(cands["cash1_summary"])
    if summary_e:
        return summary_e
    if adj_e:
        adj_vals = [v for _, v in adj_e]
        keep = [
            (p, v) for p, v in E_all
            if any(abs(v - a) <= max(Decimal("0.0001"), abs(a) * Decimal("0.002")) for a in adj_vals)
        ]
        return _uniq_pairs(list(adj_e) + keep)
    E_pref = [(pos, v) for pos, v in E_all if pos >= impl_start]
    E_unique = _uniq_pairs(E_pref if E_pref else E_all)
    if len(E_unique) > 1:
        vals = [v for _, v in E_unique]
        sums = []
        for i, v in enumerate(vals):
            for j in range(len(vals)):
                for k in range(j + 1, len(vals)):
                    if j == i or k == i:
                        continue
                    if abs(vals[j] + vals[k] - v) <= Decimal("0.0000001"):
                        sums.append(E_unique[i])
                        break
                if sums and sums[-1] == E_unique[i]:
                    break
        if sums:
            E_unique = _uniq_pairs(sums)
    return E_unique


def _extract_a_share_fields(c: str, e_values: list[Decimal]) -> dict:
    """提取 A 股口径（A股总股本/参与分配A股股本/A股现金红利/A股每股现金红利）。"""
    totals: list[int] = []
    bases: list[int] = []
    bases_a: list[int] = []
    cash_vals: list[tuple[Decimal, str]] = []
    ents: list[Decimal] = []

    def add_total(val: int) -> None:
        if 1_000_000 <= val <= 1_000_000_000_000:
            totals.append(val)

    def add_base(val: int, is_a: bool = False) -> None:
        if 1_000_000 <= val <= 1_000_000_000_000:
            bases.append(val)
            if is_a:
                bases_a.append(val)

    for pat in (
        r"A股总股本(?:为|是|：|:)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"A股股本(?:为|是|：|:)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"A股总股份(?:为)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"其中[，,]?A股(?:股本|股份)?(?:为|是)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"其中[：:]([0-9][0-9,]*(?:\.[0-9]+)?)股A股",
        r"公司A股股本总数(?:为)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"公司A股总股本(?:为)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"公司A股股本([0-9][0-9,]*(?:\.[0-9]+)?)股为基数",
        r"本次A股利润分配以方案实施前的公司(?:总股本|A股股本)([0-9][0-9,]*(?:\.[0-9]+)?)股为基数",
        r"÷总股本[^。；]{0,40}?÷([0-9][0-9,]+)",
        r"A股总股份[^。；]{0,80}?÷([0-9][0-9,]+)",
    ):
        for m in re.finditer(pat, c):
            add_total(int(_D(m.group(1))))
            if "为基数" in m.group(0):
                add_base(int(_D(m.group(1))))

    for pat in (
        r"参与分配的A股股本(?:总数)?(?:为)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"(?:本次)?实际参与分配的(?:公司)?A股(?:股份|股本)(?:总数|数)?(?:为)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"实际参与分配的A股股本总数为([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"A股实际参与分配的股本为([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"可参与分配的A股股数([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"以公司现有A股总股本[0-9,.]+股剔除已回购股份[0-9,.]+股后可参与分配的A股股数([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"即以([0-9][0-9,]*(?:\.[0-9]+)?)为基数",
        r"即([0-9][0-9,]*(?:\.[0-9]+)?)股为基数",
        r"参与(?:本次)?(?:现金)?分红的[^。；]{0,30}?A股(?:股份|股本)(?:数|总数)?(?:为)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"[=＝]([0-9][0-9,]*(?:\.[0-9]+)?)股[×xX*][0-9.]+元/股",
        r"([0-9][0-9,]*(?:\.[0-9]+)?)-([0-9][0-9,]*(?:\.[0-9]+)?)=([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"总股本([0-9][0-9,]*)股为基数[，,]?扣除[^。；]{0,60}?([0-9][0-9,]*)股",
        r"（([0-9][0-9,]+)×[0-9.]+）÷A股总(?:股本|股份)",
        r"=（([0-9][0-9,]+)×[0-9.]+）÷总股本",
        r"（([0-9][0-9,]+)×[0-9.]+）÷[0-9][0-9,]+",
        r"[（(]([0-9][0-9,]+)股?-([0-9][0-9,]+)股?[）)]",
    ):
        for m in re.finditer(pat, c):
            is_a = ("A股" in m.group(0)
                    or "A股" in _sentence_prefix(c, m.start())[-80:])
            if len(m.groups()) >= 3:
                add_base(int(_D(m.groups()[-1])), is_a)
            elif len(m.groups()) == 2:
                first = int(_D(m.group(1))); second = int(_D(m.group(2)))
                if first > second:
                    add_base(first - second, is_a)
            else:
                add_base(int(_D(m.group(1))), is_a)

    # 上下文判定：A股X股 / 其中A股股份为X股
    for m in re.finditer(r"(?:其中)?A股(?:股份)?(?:为)?([0-9][0-9,]*(?:\.[0-9]+)?)股", c):
        before = _sentence_prefix(c, m.start())[-100:]
        if any(w in before for w in ("为基数", "即以", "有权参与", "参与分配", "可参与", "扣除", "扣减", "剔除")):
            add_base(int(_D(m.group(1))))
        else:
            add_total(int(_D(m.group(1))))

    # A股现金红利总额
    for pat in (
        r"其中[，,]?A股(?:共计)?派发(?:现金红利|现金股利|现金分红)?(?:约)?(?:人民币)?([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"其中[，,]?A股(?:现金红利|现金股利|现金分红|派发金额)(?:为|约)?(?:人民币)?([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"A股现金(?:红利|股利|分红)(?:总额)?(?:为|=|：|:)?(?:人民币)?([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"A股共计派发(?:现金红利|现金股利|现金分红)(?:约)?(?:人民币)?([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"其中派发A股现金(?:红利|股息)(?:约)?(?:人民币)?([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"向A股股东共计派发(?:现金红利|现金股利|现金分红)(?:人民币)?([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"共计派发(?:现金)?A股(?:现金)?(?:红利|股利)(?:人民币)?([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"其中A股派发(?:现金红利)?(?:人民币)?([0-9][0-9,]*(?:\.[0-9]+)?)(亿元|万元|元)",
        r"A股现金分红总额[^。；]{0,120}?[=＝]([0-9][0-9,]*(?:\.[0-9]+)?)元",
        r"A股(?:本次)?(?:实际)?现金分红(?:总额|总金额)[^。；]{0,120}?(?:[=＝]|即)([0-9][0-9,]*(?:\.[0-9]+)?)元",
        r"(?:本次)?实际A股现金分红总金额[^。；]{0,120}?(?:[=＝]|即)(?:人民币)?([0-9][0-9,]*(?:\.[0-9]+)?)元",
        r"A股[^。；]{0,20}?现金分红[^。；]{0,40}?(?:总额|总金额)[^。；]{0,80}?(?:[=＝]|即)([0-9][0-9,]*(?:\.[0-9]+)?)元",
    ):
        for m in re.finditer(pat, c):
            sentence = _sentence_text(c, m.start())
            if _has_cumulative(sentence):
                continue
            value = _D(m.group(1))
            unit = m.group(2) if len(m.groups()) >= 2 else "元"
            if unit == "亿元":
                value *= 100_000_000
            elif unit == "万元":
                value *= 10000
            if 1000 <= value <= 10_000_000_000_000:
                cash_vals.append((value, unit))

    for pat in (
        r"A股(?:末期|中期|年度末期)?每股现金红利(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"A股(?:末期|中期)?每股派发现金(?:红利|股息)(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"A股每股现金股息(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"每股分配比例A股每股现金红利(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
    ):
        for m in re.finditer(pat, c):
            sentence = _sentence_text(c, m.start())
            if _has_cumulative(sentence) or any(w in sentence for w in _REPO_PRICE_WORDS):
                continue
            if any(w in sentence for w in ("除权", "除息", "虚拟分派", "折算")):
                continue
            ents.append(_D(m.group(1)))

    # 去重并选主值：显式 A股总股本 优先于 A股股本/上下文候选
    explicit_totals = []
    for pat in (
        r"A股总股本(?:为|是|：|:)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"公司A股总股本(?:为)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"A股总股份(?:为)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"其中[：:]([0-9][0-9,]*(?:\.[0-9]+)?)股A股",
        r"公司A股股本总数(?:为)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"其中[，,]?A股(?:股本|股份)?(?:为|是)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
    ):
        for m in re.finditer(pat, c):
            before = _sentence_prefix(c, m.start())[-100:]
            if "其中" in m.group(0) and any(w in before for w in (
                "为基数", "即以", "有权参与", "参与分配", "可参与", "扣除", "扣减", "剔除",
            )):
                continue
            val = int(_D(m.group(1)))
            if 1_000_000 <= val <= 1_000_000_000_000:
                explicit_totals.append(val)
    if explicit_totals:
        a_total = max(set(explicit_totals), key=lambda v: (explicit_totals.count(v), -explicit_totals.index(v)))
    else:
        a_total = max(set(totals), key=lambda v: (totals.count(v), -totals.index(v))) if totals else None
    a_base = (
        max(set(bases_a), key=lambda v: (bases_a.count(v), -bases_a.index(v)))
        if bases_a else
        (max(set(bases), key=lambda v: (bases.count(v), -bases.index(v))) if bases else None)
    )
    a_ent = ents[-1] if ents else (e_values[-1] if len(e_values) == 1 else None)
    a_cash = None
    a_cash_exact = False
    if cash_vals:
        # 优先与 a_base*E 最接近的值（亿元/万元级舍入不算精确）
        a_cash, unit = cash_vals[-1]
        if unit == "元":
            a_cash_exact = True
    return {
        "total": a_total,
        "base": a_base,
        "cash": a_cash,
        "cash_exact": a_cash_exact,
        "entitlement": a_ent,
    }


def _pick_a_entitlement(
    fields: dict, e_values: list[Decimal], cands: dict | None = None
) -> Decimal | None:
    E = fields.get("entitlement")
    if E is not None:
        return E
    if len(e_values) == 1:
        return e_values[0]
    a_base = fields.get("base")
    if a_base and fields.get("cash") is not None:
        exact = fields["cash"] / Decimal(a_base)
        matched = [E for E in e_values if _matches_precision(E, exact)]
        if matched:
            return min(matched, key=lambda E: (abs(E - exact), -_dec_places(E)))
    if cands and a_base:
        for _, C in reversed(_uniq_pairs(cands["total_cash"])):
            exact = C / Decimal(a_base)
            matched = [E for E in e_values if _matches_precision(E, exact)]
            if matched:
                return min(matched, key=lambda E: (abs(E - exact), -_dec_places(E)))
    return None


def _apply_a_share_override(result: dict, compact: str, e_values: list[Decimal], cands: dict | None = None) -> dict:
    fields = _extract_a_share_fields(compact, e_values)
    a_total = fields["total"]
    a_base = fields["base"]
    E = _pick_a_entitlement(fields, e_values, cands)
    if E is None:
        raw_E = result.get("cash_dividend_per_share_entitlement")
        E = _D(raw_E) if raw_E is not None else None
    if a_total is None or E is None:
        return result
    if a_base is None:
        if "差异化分红送转：否" in compact or "差异化分红送转:否" in compact:
            a_base = a_total
        else:
            return result
    if a_base > a_total or a_base <= 0:
        return result
    computed_cash = (Decimal(a_base) * E).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    a_cash = fields["cash"]
    if a_cash is not None and fields["cash_exact"] and abs(a_cash - computed_cash) <= Decimal("0.02"):
        chosen_cash = a_cash
        cash_source = "announcement_a_share"
    else:
        chosen_cash = computed_cash
        cash_source = "computed_a_share_base_x_entitlement"
    exact = (chosen_cash / Decimal(a_total)).quantize(Decimal("0.0000001"), rounding=ROUND_HALF_UP)
    result.update({
        "total_shares": a_total,
        "repurchase_shares": max(0, a_total - a_base),
        "dividend_base_shares": a_base,
        "total_cash_dividend": float(chosen_cash),
        "cash_dividend_per_share_entitlement": float(E),
        "cash_dividend_per_share_ex_rights": float(exact),
    })
    result.setdefault("sources", {}).update({
        "cash_entitlement": "announcement",
        "cash_total": cash_source,
        "cash_ex_rights": "computed_total_div_total_shares_a_share",
    })
    result.setdefault("notes", []).append("A股口径：总股本/参与分配股本/分红总额按A股数据")
    return result


def _parse_core(text: str, announcement_date: str | None = None) -> dict:
    """解析一份权益分派实施公告并做双口径核验；核不出抛 ActionParseError。"""
    compact_full = compact_announcement_text(text)
    spaced = re.sub(r"\s+", " ", "\n".join(
        line for line in text.splitlines()
        if not re.fullmatch(r"\s*\d{1,3}\s*", line)
    ))
    ex_date = extract_ex_date(compact_full, spaced)
    record_date = extract_record_date(compact_full, spaced)
    ex_date, record_date = _repair_ex_record(ex_date, record_date, announcement_date)
    compact = compact_full
    # “调整相关参数/相关参数调整情况”后置章节会引用往年分配方案，不能当作本次方案候选
    cut_match = re.search(r"[一二三四五六七八九十]+、(?:调整相关参数|相关参数调整情况)", compact)
    if cut_match and cut_match.start() > 0:
        compact = compact[:cut_match.start()]
    cands = _extract_candidates(compact)

    a_only = (
        "以公司A股股数" in compact or "A股实施公告" in compact
        or "A股利润分派" in compact or "A股末期" in compact
    )
    impl_start = _find_impl_start(compact)
    final_start = _final_plan_start(compact, impl_start, cands)
    # “总股本 X 股（含回购股份 Y 股）”是注销/扣减前旧口径，若另有总股本候选则剔除
    totals_all = _uniq_pairs(cands["total"])
    if len(totals_all) > 1:
        kept_totals = [
            (p, v) for p, v in totals_all
            if not any(w in compact[p:p + 40] for w in ("含回购", "含已回购"))
        ]
        if kept_totals:
            cands = {**cands, "total": kept_totals}
        # 分红/转增后总股本（实施前口径不能用）
        kept_totals2 = [
            (p, v) for p, v in _uniq_pairs(cands["total"])
            if not any(w in compact[max(0, p - 20):p + 12] for w in (
                "分红后", "转增后", "实施后", "分配后", "权益分派后", "将增加至", "增至",
                "新股本", "按新股本"))
        ]
        if kept_totals2:
            cands = {**cands, "total": kept_totals2}
    # “（其中A股X股，B股Y股）”是股本拆分，不是参与分配基数
    bases_all = _uniq_pairs(cands["base"])
    if len(bases_all) > 1:
        kept_bases = [
            (p, v) for p, v in bases_all
            if not ("其中A股" in compact[max(0, p - 30):p + 40]
                    and "B股" in compact[max(0, p - 30):p + 40])
        ]
        if kept_bases:
            cands = {**cands, "base": kept_bases}
    base_pref = [item for item in cands["base"] if item[0] >= impl_start]
    if base_pref:
        cands = {**cands, "base": base_pref}
    # 调整比例公告（分配总额不变）正文会同时出现原方案与最终方案，比例候选优先取最终方案段
    cands = {
        **cands,
        "cash10": _prefer_final(cands["cash10"], final_start),
        "cash1": _prefer_final(cands["cash1"], final_start),
        "tr10": _prefer_final(cands["tr10"], final_start),
        "tr1": _prefer_final(cands["tr1"], final_start),
    }
    T, R, B, share_notes = _choose_shares(cands, a_only)
    # 部分公告只披露“转增后总股本”；若 T 恰等于实施前总股本 + 转增总数，则回推实施前总股本
    if T is not None and B is not None:
        tt_candidates = [tt for _, tt in _uniq_pairs(cands["total_transfer"]) if tt > 0]
        tr_ratios = [v / 10 for _, kind, v in cands["tr10"] if kind == "transfer"]
        tr_ratios += [v for _, kind, v in cands["tr1"] if kind == "transfer"]
        for te in sorted(set(tr_ratios)):
            tt_candidates.append(int((Decimal(B) * te).to_integral_value(rounding=ROUND_HALF_UP)))
        for tt in tt_candidates:
            if tt > 0 and abs((T - tt) - (B + R)) <= 1:
                T = T - tt
                break
    C_list = _uniq_pairs(cands["total_cash"])
    E_unique = _select_e_unique(cands, compact, final_start)
    X_unique = _uniq_pairs(cands["exr_cash"])
    virtual_cash = _uniq_pairs(cands.get("virtual_cash", []))
    differential_two = "中小股东" in compact and "大股东" in compact
    small_rate = large_rate = None
    if differential_two:
        m_small = re.search(
            r"中小股东(?:股)?每股(?:应)?(?:派发)?(?:现金红利|现金分红|现金股利)?(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
            compact)
        m_large = re.search(
            r"大股东(?:股)?每股(?:应)?(?:派发)?(?:现金红利|现金分红|现金股利)?(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
            compact)
        if m_small:
            small_rate = _D(m_small.group(1))
            E_unique = [(0, small_rate)]
        if m_large:
            large_rate = _D(m_large.group(1))

    TE_cand_by_kind: dict[str, list[tuple[int, Decimal]]] = {"transfer": [], "bonus": []}
    for pos, kind, v in cands["tr10"]:
        TE_cand_by_kind[kind].append((pos, v / 10))
    for pos, kind, v in cands["tr1"]:
        TE_cand_by_kind[kind].append((pos, v))
    TT_unique = _uniq_pairs(cands["total_transfer"])
    XT_unique = _uniq_pairs(cands["exr_tr"])

    result: dict[str, Any] = {
        "ex_date": ex_date,
        "record_date": record_date,
        "cash_dividend_per_share_ex_rights": None,
        "cash_dividend_per_share_entitlement": None,
        "bonus_share_ratio_ex_rights": None,
        "bonus_share_ratio_entitlement": None,
        "transfer_share_ratio_ex_rights": None,
        "transfer_share_ratio_entitlement": None,
        "total_shares": T,
        "repurchase_shares": (
            (T - B) if (R == 0 and T is not None and B is not None and B < T)
            else (R if (T is not None or B is not None) else None)
        ),
        "dividend_base_shares": B,
        "total_cash_dividend": None,
        "total_transfer_shares": None,
        "sources": {},
        "notes": list(share_notes),
    }

    # ---------- 现金分红 ----------
    if differential_two and E_unique:
        if small_rate is None or large_rate is None or not virtual_cash:
            raise ActionParseError(
                "差异化分红：缺少中小股东/大股东每股现金红利或公告虚拟分派现金红利")
        m_small_total = re.search(
            r"中小股东[^。；]{0,140}?合计派发现金红利(?:人民币)?([0-9][0-9,]*(?:\.[0-9]+)?)元",
            compact)
        m_large_total = re.search(
            r"大股东[^。；]{0,140}?合计派发现金红利(?:人民币)?([0-9][0-9,]*(?:\.[0-9]+)?)元",
            compact)
        if not (m_small_total and m_large_total):
            raise ActionParseError("差异化分红：缺少中小股东/大股东合计派发现金红利")
        small_total = _D(m_small_total.group(1))
        large_total = _D(m_large_total.group(1))
        total_two = small_total + large_total
        explicit = [C for _, C in C_list if abs(C - total_two) <= Decimal("0.02")]
        chosen_C = explicit[-1] if explicit else total_two
        C_source = "announcement_small_plus_large" if explicit else "computed_small_plus_large"
        chosen_E = small_rate
        chosen_X = virtual_cash[-1][1]
        X_source = "announcement_virtual_distribution"
        result.update({
            "cash_dividend_per_share_ex_rights": float(chosen_X),
            "cash_dividend_per_share_entitlement": float(chosen_E),
            "total_cash_dividend": float(chosen_C),
        })
        result["sources"].update({
            "cash_entitlement": "announcement_small_shareholder_per_share",
            "cash_total": C_source,
            "cash_ex_rights": X_source,
        })
        result["notes"].append(
            f"差异化分红：ex-rights 用公告虚拟分派 {chosen_X}，entitlement 用中小股东每股 {chosen_E}"
            f"（大股东 {large_rate}）；现金入账按中小股东每股，不用加权平均")
        E_unique = []
    if E_unique:
        chosen_E = chosen_C = None
        C_source = None
        if B and C_list:
            pairs = []
            for Cpos, C in C_list:
                exact = C / Decimal(B)
                for Epos, E in E_unique:
                    if _matches_precision(E, exact):
                        pairs.append((abs(E - exact), -_dec_places(E), -(Cpos + Epos), C, E))
            if not pairs:
                late_c = [item for item in C_list if item[0] >= impl_start]
                if len(E_unique) == 1 and not late_c:
                    chosen_E = E_unique[0][1]
                    chosen_C = (Decimal(B) * chosen_E).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                    C_source = "computed_base_x_entitlement"
                    result["notes"].append("公告总额候选与实施股本×每股比例不一致，按实施股本×每股比例计算")
                else:
                    raise ActionParseError(
                        f"现金分红无法核对：参与分配股本 {B} 与总额候选 "
                        f"{[str(v) for _, v in C_list]} / 比例候选 {[str(v) for _, v in E_unique]} 无一致组合")
            if pairs:
                pairs.sort()
                _, _, _, chosen_C, chosen_E = pairs[0]
                C_source = "announcement"
                exact = chosen_C / Decimal(B)
                share_counts = {
                    int(v) for key in ("total", "base", "rep") for _, v in cands[key]
                    if isinstance(v, (int, float)) and v and v > 0
                }
                raw_inconsistent = [
                    E for _, E in E_unique
                    if not _matches_precision(E, exact)
                    and abs(E - exact) > max(Decimal("0.00005"), exact * Decimal("0.0001"))
                ]
                unexplained = _unexplained_inconsistent(raw_inconsistent, chosen_C, share_counts)
                inconsistent = [str(E) for E in unexplained]
                if inconsistent:
                    raise ActionParseError(
                        f"公告数字矛盾：比例候选 {inconsistent} 与 总额/股本 {chosen_C}/{B} 不一致")
        elif len(E_unique) == 1 and not C_list:
            chosen_E = E_unique[0][1]
            if B is not None:
                chosen_C = (Decimal(B) * chosen_E).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                C_source = "computed_base_x_entitlement"
        elif len(E_unique) == 1 and C_list and not B:
            chosen_E = E_unique[0][1]
            chosen_C = C_list[0][1]
            C_source = "announcement"
        else:
            if len(E_unique) == 1:
                chosen_E = E_unique[0][1]
            if len(C_list) == 1:
                chosen_C = C_list[0][1]
                C_source = "announcement"
        if chosen_E is None:
            raise ActionParseError(f"现金分红无法确定每股比例：候选 {[str(v) for _, v in E_unique]}")
        if chosen_C is None and B is not None:
            chosen_C = (Decimal(B) * chosen_E).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            C_source = "computed_base_x_entitlement"
        if chosen_C is not None and B is not None and chosen_E is not None and C_source == "announcement":
            computed_c = (Decimal(B) * chosen_E).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            diff = abs(chosen_C - computed_c)
            if (diff > Decimal("0.01") and diff <= max(Decimal("100"), abs(computed_c) * Decimal("0.01"))
                    and chosen_C % Decimal("1000000") == 0):
                chosen_C = computed_c
                C_source = "computed_base_x_entitlement"
                result["notes"].append("公告总额为约数（亿元级），按参与分配股本×每股比例精确计算")
        if chosen_C is None and B is None and len(E_unique) == 1:
            result["notes"].append("公告未披露总股本/分红总额（查不到），按明示每股比例入账")

        chosen_X = None
        X_source = None
        if chosen_C is not None and T:
            exact = chosen_C / Decimal(T)
            chosen_X, inconsistent = _pick_consistent(X_unique, exact)
            if chosen_X is not None:
                X_source = "announcement"
            elif inconsistent:
                repaired = _repair_tenfold_unit(X_unique, exact)
                if repaired is not None:
                    chosen_X = repaired
                    X_source = "announcement_tenfold_unit_repaired"
                    result["notes"].append(
                        f"公告每股现金红利 {inconsistent} 为每10股口径误标，按总额/总股本 {exact} 纠正")
                elif (chosen_E is not None and B is not None and T is not None
                      and B != T and all(_matches_precision(c, chosen_E) for c in inconsistent)):
                    # 公告把“每股现金红利（按参与分配股本）”误写成除权口径；
                    # 回购/股本差异下应按总额/总股本折算（如 688516）
                    chosen_X = exact.quantize(Decimal("0.0000001"), rounding=ROUND_HALF_UP)
                    X_source = "computed_total_div_total_shares_entitlement_mislabeled"
                    result["notes"].append(
                        f"公告除权口径明示 {inconsistent} 等于每股分红，按总额/总股本 {exact} 纠正")
                else:
                    alt_share = {
                        int(v) for key in ("total", "base", "rep") for _, v in cands[key]
                        if isinstance(v, (int, float)) and v and v > 0
                    }
                    alt_hit = None
                    if chosen_E is not None:
                        for cand in inconsistent:
                            for shares_alt in alt_share:
                                if _matches_precision(cand, chosen_E * Decimal(shares_alt) / Decimal(T)):
                                    alt_hit = cand
                                    break
                            if alt_hit is not None:
                                break
                    if alt_hit is not None:
                        chosen_X = alt_hit
                        X_source = "announcement_alt_base_consistent"
                        result["notes"].append(
                            f"除权口径明示 {alt_hit} 与“每股红利×实际参与股本÷总股本”一致，按公告入账")
                    else:
                        # 用明示除权口径反查一致的（总额, 总股本）或（总股本, 基数）组合
                        # 例如最新总股本/分配总额被旧值干扰时（002032/000528 等）
                        x_cands = [v for _, v in X_unique] + [v for v in inconsistent if v not in {x for _, x in X_unique}]
                        c_vals = [v for _, v in C_list]
                        if chosen_C is not None and chosen_C not in c_vals:
                            c_vals.append(chosen_C)
                        b_vals = sorted({int(v) for key in ("base", "rep") for _, v in cands[key] if v})
                        t_vals = sorted(
                            {int(v) for _, v in cands["total"] if v}
                            | {int(v) for _, v in cands["base"] if v}
                            | ({int(T)} if T else set())
                        )
                        repaired_pair = False
                        for xc in x_cands:
                            for c_alt in c_vals:
                                for t_alt in t_vals:
                                    if t_alt > 0 and _matches_precision(xc, c_alt / Decimal(t_alt)):
                                        chosen_X = xc
                                        chosen_C = c_alt
                                        T = t_alt
                                        X_source = "announcement_repaired_total_pair"
                                        if chosen_E:
                                            b_guess = c_alt / chosen_E
                                            if b_guess == b_guess.to_integral_value():
                                                B = int(b_guess)
                                        result["notes"].append(
                                            f"按公告明示除权口径 {xc} 匹配到 总额 {c_alt}/总股本 {t_alt}")
                                        repaired_pair = True
                                        break
                                if repaired_pair:
                                    break
                            if repaired_pair:
                                break
                        if not repaired_pair and chosen_E is not None:
                            for xc in x_cands:
                                for b_alt in b_vals:
                                    for t_alt in t_vals:
                                        if t_alt > 0 and _matches_precision(
                                                xc, chosen_E * Decimal(b_alt) / Decimal(t_alt)):
                                            chosen_X = xc
                                            B = b_alt
                                            T = t_alt
                                            X_source = "announcement_repaired_base_pair"
                                            result["notes"].append(
                                                f"按公告明示除权口径 {xc} 匹配到 基数 {b_alt}/总股本 {t_alt}")
                                            repaired_pair = True
                                            break
                                    if repaired_pair:
                                        break
                                if repaired_pair:
                                    break
                        if not repaired_pair:
                            raise ActionParseError(
                                f"除权口径数字矛盾：明示 {[str(v) for v in inconsistent]} 与 总额/总股本 "
                                f"{chosen_C}/{T} 不一致")
            elif B is not None and B == T:
                chosen_X = chosen_E
                X_source = "same_as_entitlement_no_dilution"
            else:
                chosen_X = exact.quantize(Decimal("0.0000001"), rounding=ROUND_HALF_UP)
                X_source = "computed_total_div_total_shares"
        elif chosen_C is not None and T is None:
            if X_unique:
                exact = chosen_E if chosen_E is not None else Decimal("0")
                chosen_X, inconsistent = _pick_consistent(X_unique, exact)
                if chosen_X is not None:
                    X_source = "announcement"
                else:
                    raise ActionParseError(
                        f"除权口径数字矛盾：明示 {[str(v) for v in inconsistent]} 与 每股比例 {exact} 不一致")
            else:
                chosen_X = chosen_E
                X_source = "same_as_entitlement_no_dilution"
        elif chosen_E is not None and T is None:
            if X_unique:
                chosen_X, inconsistent = _pick_consistent(X_unique, chosen_E)
                if chosen_X is not None:
                    X_source = "announcement"
                else:
                    raise ActionParseError(
                        f"除权口径数字矛盾：明示 {[str(v) for v in inconsistent]} 与 每股比例 {chosen_E} 不一致")
            else:
                chosen_X = chosen_E
                X_source = "same_as_entitlement_no_repurchase_disclosed"
        if virtual_cash:
            chosen_X = virtual_cash[-1][1]
            X_source = "announcement_virtual_distribution"
            result["notes"].append(
                f"差异化分红：ex-rights 用公告虚拟分派 {chosen_X}（entitlement {chosen_E}）")
        if chosen_X is None:
            raise ActionParseError("现金分红无法确定除权口径每股现金红利")
        result.update({
            "cash_dividend_per_share_ex_rights": float(chosen_X),
            "cash_dividend_per_share_entitlement": float(chosen_E),
            "total_cash_dividend": float(chosen_C) if chosen_C is not None else None,
        })
        result["sources"].update({
            "cash_entitlement": "announcement",
            "cash_total": C_source,
            "cash_ex_rights": X_source,
        })

    # ---------- 送股 / 转增 ----------
    for kind, action_type in (("bonus", ACTION_BONUS_SHARE), ("transfer", ACTION_TRANSFER_SHARE)):
        TE_unique = _uniq_pairs(TE_cand_by_kind[kind])
        if not TE_unique:
            continue
        chosen_TE = chosen_TT = None
        TT_source = None
        if B and TE_unique and TT_unique and kind == "transfer":
            pairs = []
            for TTpos, TT in TT_unique:
                exact = Decimal(TT) / Decimal(B)
                for TEpos, TE in TE_unique:
                    if _matches_precision(TE, exact):
                        pairs.append((abs(TE - exact), -_dec_places(TE), -(TTpos + TEpos), TE, TT))
            if not pairs:
                raise ActionParseError(
                    f"转增无法核对：参与分配股本 {B} 与转增总数 "
                    f"{[str(v) for _, v in TT_unique]} / 比例候选 {[str(v) for _, v in TE_unique]} 无一致组合")
            pairs.sort()
            _, _, _, chosen_TE, chosen_TT = pairs[0]
            TT_source = "announcement"
            exact = Decimal(chosen_TT) / Decimal(B)
            share_counts = {
                int(v) for key in ("total", "base", "rep") for _, v in cands[key]
                if isinstance(v, (int, float)) and v and v > 0
            }
            raw_inconsistent = [TE for _, TE in TE_unique if not _matches_precision(TE, exact)]
            inconsistent = [
                str(TE) for TE in _unexplained_inconsistent(
                    raw_inconsistent, Decimal(chosen_TT), share_counts)
            ]
            if inconsistent:
                raise ActionParseError(
                    f"公告数字矛盾：送转比例候选 {inconsistent} 与 总数/股本 {chosen_TT}/{B} 不一致")
        elif len(TE_unique) == 1:
            chosen_TE = TE_unique[0][1]
            if B is not None and kind == "transfer" and TT_unique:
                chosen_TT = TT_unique[0][1]
                TT_source = "announcement"
            elif B is not None:
                exact = Decimal(B) * chosen_TE
                floor_value = int(exact.to_integral_value(rounding=ROUND_FLOOR))
                if exact == exact.to_integral_value():
                    chosen_TT = int(exact)
                    TT_source = "computed_base_x_entitlement_exact"
                elif exact - floor_value < 1:
                    chosen_TT = floor_value
                    TT_source = "computed_base_x_entitlement_floor"
                else:
                    raise ActionParseError(
                        f"送转缺少实际总数且 {B}×{chosen_TE} 非整数，无法核对")
        else:
            raise ActionParseError(f"送转比例候选不唯一：{[str(v) for _, v in TE_unique]}")

        chosen_XT = None
        XT_source = None
        if chosen_TT is not None and T:
            exact = Decimal(chosen_TT) / Decimal(T)
            chosen_XT, inconsistent = _pick_consistent(XT_unique, exact)
            if chosen_XT is not None:
                XT_source = "announcement"
            elif inconsistent:
                raise ActionParseError(
                    f"送转除权口径数字矛盾：明示 {[str(v) for v in inconsistent]} 与 总数/总股本 "
                    f"{chosen_TT}/{T} 不一致")
            elif B is not None and B == T:
                chosen_XT = chosen_TE
                XT_source = "same_as_entitlement_no_dilution"
            else:
                chosen_XT = exact.quantize(Decimal("0.0000001"), rounding=ROUND_HALF_UP)
                XT_source = "computed_total_transfer_div_total_shares"
        elif chosen_TE is not None and T is None:
            if XT_unique:
                chosen_XT, inconsistent = _pick_consistent(XT_unique, chosen_TE)
                if chosen_XT is not None:
                    XT_source = "announcement"
                else:
                    raise ActionParseError(
                        f"送转除权口径数字矛盾：明示 {[str(v) for v in inconsistent]} 与 比例 {chosen_TE} 不一致")
            else:
                chosen_XT = chosen_TE
                XT_source = "same_as_entitlement_no_repurchase_disclosed"
        if chosen_XT is None:
            raise ActionParseError("送转无法确定除权口径比例")
        if kind == "bonus":
            result["bonus_share_ratio_ex_rights"] = float(chosen_XT)
            result["bonus_share_ratio_entitlement"] = float(chosen_TE)
        else:
            result["transfer_share_ratio_ex_rights"] = float(chosen_XT)
            result["transfer_share_ratio_entitlement"] = float(chosen_TE)
            result["total_transfer_shares"] = chosen_TT
            result["sources"].update({
                "transfer_total": TT_source,
                "transfer_ex_rights": XT_source,
            })

    if result["cash_dividend_per_share_entitlement"] is None and result["transfer_share_ratio_entitlement"] is None and result["bonus_share_ratio_entitlement"] is None:
        raise ActionParseError("未识别出现金红利/送股/转增比例")
    return result


def _parse_a_share_fallback(text: str) -> dict | None:
    """通用解析失败时，尝试按公告中的 A 股口径重建现金分红结果。"""
    compact = compact_announcement_text(text)
    spaced = re.sub(r"\s+", " ", "\n".join(
        line for line in text.splitlines()
        if not re.fullmatch(r"\s*\d{1,3}\s*", line)
    ))
    cands = _extract_candidates(compact)
    impl_start = _find_impl_start(compact)
    E_unique = _select_e_unique(cands, compact, impl_start)
    fields = _extract_a_share_fields(compact, [v for _, v in E_unique])
    E = _pick_a_entitlement(fields, [v for _, v in E_unique], cands)
    a_total = fields["total"]
    a_base = fields["base"]
    if E is None or a_total is None:
        return None
    if a_base is None:
        if "差异化分红送转：否" in compact or "差异化分红送转:否" in compact:
            a_base = a_total
        else:
            return None
    if a_base > a_total or a_base <= 0:
        return None
    computed_cash = (Decimal(a_base) * E).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    a_cash = fields["cash"]
    if a_cash is not None and fields["cash_exact"] and abs(a_cash - computed_cash) <= Decimal("0.02"):
        chosen_cash = a_cash
        cash_source = "announcement_a_share"
    else:
        chosen_cash = computed_cash
        cash_source = "computed_a_share_base_x_entitlement"
    exact = (chosen_cash / Decimal(a_total)).quantize(Decimal("0.0000001"), rounding=ROUND_HALF_UP)
    try:
        ex_date = extract_ex_date(compact, spaced)
        record_date = extract_record_date(compact, spaced)
    except ActionParseError:
        return None
    return {
        "ex_date": ex_date,
        "record_date": record_date,
        "cash_dividend_per_share_ex_rights": float(exact),
        "cash_dividend_per_share_entitlement": float(E),
        "bonus_share_ratio_ex_rights": None,
        "bonus_share_ratio_entitlement": None,
        "transfer_share_ratio_ex_rights": None,
        "transfer_share_ratio_entitlement": None,
        "total_shares": a_total,
        "repurchase_shares": max(0, a_total - a_base),
        "dividend_base_shares": a_base,
        "total_cash_dividend": float(chosen_cash),
        "total_transfer_shares": None,
        "sources": {
            "cash_entitlement": "announcement",
            "cash_total": cash_source,
            "cash_ex_rights": "computed_total_div_total_shares_a_share",
        },
        "notes": ["A股口径：总股本/参与分配股本/分红总额按A股数据"],
    }


def parse_rights_announcement_text(text: str) -> dict:
    """解析 A 股配股发行公告/上市公告书：配股价格、每 10 股配售比例、除权基准日。"""
    compact = compact_announcement_text(text)
    price = None
    ratio = None
    ex_date = None
    for pat in (
        r"(?:A股)?配股价格(?:为|：|:)?(?:人民币)?([0-9]+(?:\.[0-9]+)?)元/股",
        r"(?:A股)?发行价格(?:为|：|:)?(?:人民币)?([0-9]+(?:\.[0-9]+)?)元/股",
    ):
        m = re.search(pat, compact)
        if m:
            price = _D(m.group(1))
            break
    for pat in (
        r"每10股配售?([0-9]+(?:\.[0-9]+)?)股",
        r"每10股可配售?([0-9]+(?:\.[0-9]+)?)股",
        r"每10股配([0-9]+(?:\.[0-9]+)?)股",
    ):
        m = re.search(pat, compact)
        if m:
            ratio = _D(m.group(1)) / 10
            break
    for pat in (
        r"(\d{4})年(\d{1,2})月(\d{1,2})日[^。；]{0,40}?进行除权",
        r"(\d{4})年(\d{1,2})月(\d{1,2})日[^。；]{0,20}?除权交易",
        r"除权基准日[^0-9]{0,20}(\d{4})年(\d{1,2})月(\d{1,2})日",
    ):
        m = re.search(pat, compact)
        if m:
            year, month, day = (int(x) for x in m.groups())
            ex_date = f"{year:04d}-{month:02d}-{day:02d}"
            break
    if price is None or ratio is None or ex_date is None:
        raise ActionParseError(
            f"配股公告无法核对：price={price} ratio={ratio} ex_date={ex_date}")
    record_date = extract_record_date(compact, compact)
    return {
        "ex_date": ex_date,
        "record_date": record_date,
        "rights_price": float(price),
        "rights_ratio": float(ratio),
    }


def parse_announcement_text(
    text: str, *, prefer_a_share: bool = False, announcement_date: str | None = None
) -> dict:
    """解析公告；失败时尝试 A 股口径；prefer_a_share=True 时对成功结果也按 A 股口径覆盖。"""
    try:
        result = _parse_core(text, announcement_date=announcement_date)
    except ActionParseError:
        fallback = _parse_a_share_fallback(text)
        if fallback is not None:
            # 公告含送转比例但回退结果只保住现金时，不能静默丢掉送转调股数
            compact = compact_announcement_text(text)
            share_cands = _extract_candidates(compact)
            has_share_event = bool(
                share_cands.get("tr10") or share_cands.get("tr1")
                or share_cands.get("total_transfer"))
            fb_has_share = (
                fallback.get("transfer_share_ratio_entitlement") is not None
                or fallback.get("bonus_share_ratio_entitlement") is not None
            )
            if has_share_event and not fb_has_share:
                raise
            return fallback
        raise
    if prefer_a_share:
        compact = compact_announcement_text(text)
        cands = _extract_candidates(compact)
        impl_start = _find_impl_start(compact)
        E_unique = _select_e_unique(cands, compact, impl_start)
        result = _apply_a_share_override(result, compact, [v for _, v in E_unique], cands)
    return result
