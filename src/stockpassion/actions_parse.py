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
from decimal import ROUND_DOWN, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Any

from stockpassion.models import ACTION_BONUS_SHARE, ACTION_CASH_DIVIDEND, ACTION_TRANSFER_SHARE


class ActionParseError(ValueError):
    """公告无法核对（缺字段、数字矛盾等），必须标 unverifiable，不得猜。"""


_TAX_WORDS = (
    "扣税后", "税后", "QFII", "RQFII", "香港", "沪股通", "深股通", "补缴",
    "应纳税", "实际税负", "股息红利税", "个人所得税", "企业所得税", "代扣代缴",
)
_EXR_WORDS = ("按总股本折算", "按总股本计算", "虚拟分派", "摊薄", "除权", "折算")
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


def compact_announcement_text(text: str) -> str:
    """去掉独立页码行后压缩空白，避免“3.30\\n1”被拼成“3.301”。"""
    lines = [
        line for line in text.splitlines()
        if not re.fullmatch(r"\s*(?:\d+\s*/\s*\d+|\d{1,3})\s*", line)
    ]
    return re.sub(r"\s+", "", "\n".join(lines))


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


def extract_ex_date(compact: str, spaced: str) -> str:
    matches = re.findall(r"除权除息日[为：:]*" + _DATE_CN, compact)
    if matches:
        year, month, day = (int(x) for x in matches[0])
        return f"{year:04d}-{month:02d}-{day:02d}"
    matches = re.findall(r"除权[（(]息[）)]日[为：:]*" + _DATE_CN, compact)
    if matches:
        year, month, day = (int(x) for x in matches[0])
        return f"{year:04d}-{month:02d}-{day:02d}"
    for pat in (
        r"除息日及现金红利发放日[为：:]*" + _DATE_CN,
        r"除权[（(]息[）)]日及现金红利发放日[为：:]*" + _DATE_CN,
        r"除权日[（(]除息日[）)][为：:]*" + _DATE_CN,
        r"A股除息日[为：:]*" + _DATE_CN,
        r"除息日[为：:]*" + _DATE_CN,
        r"A股除息日[为：:]*" + _DATE_SLASH,
        r"除息日[为：:]*" + _DATE_SLASH,
    ):
        m = re.search(pat, compact)
        if m:
            year, month, day = (int(x) for x in m.groups())
            return f"{year:04d}-{month:02d}-{day:02d}"
    for marker in ("除权（息）日", "除权(息)日", "除权（息）", "除权(息)"):
        index = spaced.find(marker)
        if index >= 0:
            window = spaced[index:index + 220]
            dates = re.findall(_DATE_SLASH, window) or re.findall(_DATE_CN, window)
            parsed = [f"{int(y):04d}-{int(m):02d}-{int(d):02d}" for y, m, d in dates]
            if len(parsed) >= 2:
                return parsed[1]
            if len(parsed) == 1:
                return parsed[0]
    raise ActionParseError("未找到除权除息日")


def extract_record_date(compact: str, spaced: str) -> str | None:
    """股权登记日（缺失返回 None，不猜）。"""
    for pat in (
        r"股权登记日[为：:]*" + _DATE_CN,
        r"股权登记日[为：:]*" + _DATE_SLASH,
    ):
        m = re.search(pat, compact)
        if m:
            year, month, day = (int(x) for x in m.groups())
            return f"{year:04d}-{month:02d}-{day:02d}"
    index = spaced.find("股权登记日")
    if index >= 0:
        window = spaced[index:index + 120]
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
        "exr_cash": [], "tr10": [], "tr1": [], "exr_tr": [],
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
        (r"A股股本([0-9][0-9,]*(?:\.[0-9]+)?)股", 1),
    ):
        for m in re.finditer(pat, c):
            pre = c[max(0, m.start() - 25):m.start()]
            if any(w in pre for w in (
                "转增后", "分红后", "变更后", "增至", "变更为", "增加至",
                "本次分配后", "分配后", "实施后", "将增加至", "本次转增后",
                "参与分配", "可参与", "股本基数", "扣除", "剔除", "扣减", "后的",
            )):
                continue
            if "由" in pre[-8:]:
                continue
            value = int(_D(m.group(1)) * scale)
            if value >= 1_000_000:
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
    )
    for pat in rep_patterns:
        for m in re.finditer(pat, c):
            value = int(_D(m.group(1)) * (10000 if "万股" in m.group(0) else 1))
            if value == 0 or value >= 1000:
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
    )
    for pat in base_patterns:
        for m in re.finditer(pat, c):
            groups = [int(_D(x) * (10000 if "万股" in m.group(0) else 1)) for x in m.groups()]
            value = groups[-1] if ("后为" in m.group(0) or "后的" in m.group(0)) else groups[0]
            if value >= 1_000_000:
                out["base"].append((m.start(), value))
    for m in re.finditer(r"[（(]([0-9][0-9,]*)股-([0-9][0-9,]*)股[）)]", c):
        first = int(_D(m.group(1))); second = int(_D(m.group(2)))
        if first > second >= 0 and first - second >= 1_000_000:
            out["base"].append((m.start(), first - second))
    for m in re.finditer(r"以([^。]{0,220}?)为基数", c):
        clause = m.group(1)
        for mm in re.finditer(r"([0-9][0-9,]*(?:\.[0-9]+)?)(万股|股)", clause):
            value = int(_D(mm.group(1)) * (10000 if mm.group(2) == "万股" else 1))
            if value >= 1_000_000:
                out["base"].append((m.start() + mm.start(), value))
    # 名义每 10 股派现
    for pat in (
        r"每10股(?:派发现金红利|派发现金股利|派发现金分红|派发现金|派现金|派送|派息|派发)(?:（含税）|\(含税\))?(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"每10股派(?:（含税）|\(含税\))?(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"每10股派(?:人民币)?现金(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"每10股股息为(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"每10股派送现金股利(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"每10股派(?:送)?现金股利(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
    ):
        for m in re.finditer(pat, c):
            pre = _sentence_prefix(c, m.start())
            if any(w in pre for w in _TAX_WORDS) or any(w in pre for w in _EXR_WORDS):
                continue
            sentence = _sentence_text(c, m.start())
            if "回购价格" in sentence or "价格上限" in sentence:
                continue
            out["cash10"].append((m.start(), _D(m.group(1))))
    # 每股 entitlement 明示值
    for pat in (
        r"每股分配比例[^。；]{0,25}?每股现金红利(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"A股(?:末期|中期)?每股现金红利(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"A股(?:末期|中期)?每股派发现金股息(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"A股每股派发[^。；]{0,20}?现金红利(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"每股派发现金股息(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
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
            pre = _sentence_prefix(c, m.start())
            if any(w in pre for w in _TAX_WORDS) or any(w in pre for w in _EXR_WORDS):
                continue
            sentence = _sentence_text(c, m.start())
            if "每股收益" in sentence or "每股净资产" in sentence:
                continue
            out["cash1"].append((m.start(), _D(m.group(1))))
    # ex-rights 明示每股现金
    for pat, div10 in (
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
    ):
        for m in re.finditer(pat, c):
            pre = _sentence_prefix(c, m.start())
            if any(w in pre for w in _TAX_WORDS):
                continue
            prefix_in_match = m.group(0)[:m.start(1) - m.start()]
            if "回购价格" in m.group(0) or "价格上限" in m.group(0) or "元/股" in prefix_in_match:
                continue
            value = _D(m.group(1))
            if div10:
                value = value / 10
            out["exr_cash"].append((m.start(), value))
    # 名义每 10 股送转
    for pat, kind in (
        (r"每10股转增(?:股本)?(?:股份)?(?:人民币)?([0-9]+(?:\.[0-9]+)?)股", "transfer"),
        (r"每10股送(?:红股)?([0-9]+(?:\.[0-9]+)?)股", "bonus"),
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
    ):
        for m in re.finditer(pat, c):
            pre = _sentence_prefix(c, m.start())
            if any(w in pre for w in _EXR_WORDS):
                continue
            value = _D(m.group(1))
            if value > 0:
                out["tr1"].append((m.start(), kind, value))
    # ex-rights 明示送转比例
    for pat, div10 in (
        (r"每10股转增股份(?:数|数量)?[^。；]{0,120}?[=＝]([0-9]+(?:\.[0-9]+)?)股", True),
        (r"按总股本计算的每10股转增股份([0-9]+(?:\.[0-9]+)?)股", True),
        (r"即每股转增股份(?:为|[=＝])?([0-9]+(?:\.[0-9]+)?)股", False),
        (r"虚拟分派的(?:每股)?(?:流通股份变动比例|股份变动比例)[^。；]{0,180}?[≈=]([0-9]+(?:\.[0-9]+)?)", False),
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
    )
    for pat in total_cash_patterns:
        for m in re.finditer(pat, c):
            pre = c[max(0, m.start() - 8):m.start()]
            if "每股" in pre or "每10股" in pre or "每1股" in pre:
                continue
            sentence = _sentence_text(c, m.start())
            if any(w in sentence for w in _BAD_TOTAL_WORDS):
                continue
            value = _D(m.group(1))
            if m.group(2) == "亿元":
                value *= 100_000_000
            elif m.group(2) == "万元":
                value *= 10000
            if value < 1000:
                continue
            out["total_cash"].append((m.start(), value))
    # 实际转增总数
    for pat in (
        r"(?:共计|合计|实际)转增(?:股本)?([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"转增股本([0-9][0-9,]*(?:\.[0-9]+)?)股",
        r"转增([0-9][0-9,]*(?:\.[0-9]+)?)股",
    ):
        for m in re.finditer(pat, c):
            pre4 = c[max(0, m.start() - 4):m.start()]
            pre12 = c[max(0, m.start() - 12):m.start()]
            if "每10股" in pre4 or "每股" in pre4 or "转增后" in pre12:
                continue
            if "转增后" in _sentence_text(c, m.start())[:20]:
                continue
            value = int(_D(m.group(1)))
            if value >= 1000:
                out["total_transfer"].append((m.start(), value))
    return out


def _matches_precision(candidate: Decimal, exact: Decimal) -> bool:
    places = _dec_places(candidate)
    quant = Decimal(1).scaleb(-places)
    rounded = exact.quantize(quant, rounding=ROUND_HALF_UP)
    truncated = exact.quantize(quant, rounding=ROUND_DOWN)
    return candidate == rounded or candidate == truncated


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


def _choose_shares(cands: dict[str, list], a_only: bool) -> tuple[int | None, int, int | None, list[str]]:
    tot = _uniq_pairs(cands["total"])
    rep = _uniq_pairs(cands["rep"])
    base = _uniq_pairs(cands["base"])
    tot_opts = [v for _, v in tot] or [None]
    rep_opts = sorted({0} | {v for _, v in rep})
    base_opts = sorted({v for _, v in base})
    best = None
    for T in tot_opts:
        for R in rep_opts:
            if T is not None and R > T:
                continue
            bset = set(base_opts)
            if T is not None and R is not None:
                bset.add(T - R)
            for B in sorted(bset, reverse=True):
                if B <= 0:
                    continue
                if T is not None and B + R != T:
                    continue
                if T is None and R != 0:
                    continue
                tpos = dict((v, p) for p, v in tot).get(T, 0)
                bpos = dict((v, p) for p, v in base).get(B, 0)
                rpos = dict((v, p) for p, v in rep).get(R, 0)
                score = (
                    1 if T is not None else 0,
                    1 if B in base_opts else 0,
                    1 if R in rep_opts else 0,
                    tpos + bpos + rpos,
                )
                if best is None or score > best[0]:
                    best = (score, T, R, B)
    if best is None:
        return None, 0, None, []
    _, T, R, B = best
    if T is None and R == 0 and B is not None and not a_only:
        T = B
    return T, R, B, []


def parse_announcement_text(text: str) -> dict:
    """解析一份权益分派实施公告并做双口径核验；核不出抛 ActionParseError。"""
    compact = compact_announcement_text(text)
    spaced = re.sub(r"\s+", " ", "\n".join(
        line for line in text.splitlines()
        if not re.fullmatch(r"\s*\d{1,3}\s*", line)
    ))
    ex_date = extract_ex_date(compact, spaced)
    record_date = extract_record_date(compact, spaced)
    cands = _extract_candidates(compact)

    a_only = (
        "以公司A股股数" in compact or "A股实施公告" in compact
        or "A股利润分派" in compact or "A股末期" in compact
    )
    markers = ("本次实施的", "本次实施权益", "本次权益分派方案为", "本次利润分配方案为", "A股派息方案为")
    marker_positions = [compact.find(m) for m in markers if compact.find(m) >= 0]
    impl_start = min(marker_positions) if marker_positions else 0
    base_pref = [item for item in cands["base"] if item[0] >= impl_start]
    if base_pref:
        cands = {**cands, "base": base_pref}
    T, R, B, share_notes = _choose_shares(cands, a_only)
    C_list = _uniq_pairs(cands["total_cash"])
    E_cand = [(pos, v / 10) for pos, v in cands["cash10"]] + list(cands["cash1"])
    E_pref = [(pos, v) for pos, v in E_cand if pos >= impl_start]
    E_unique = _uniq_pairs(E_pref if E_pref else E_cand)
    X_unique = _uniq_pairs(cands["exr_cash"])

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
        "repurchase_shares": R if (T is not None or B is not None) else None,
        "dividend_base_shares": B,
        "total_cash_dividend": None,
        "total_transfer_shares": None,
        "sources": {},
        "notes": list(share_notes),
    }

    # ---------- 现金分红 ----------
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
                raise ActionParseError(
                    f"现金分红无法核对：参与分配股本 {B} 与总额候选 "
                    f"{[str(v) for _, v in C_list]} / 比例候选 {[str(v) for _, v in E_unique]} 无一致组合")
            pairs.sort()
            _, _, _, chosen_C, chosen_E = pairs[0]
            C_source = "announcement"
            exact = chosen_C / Decimal(B)
            inconsistent = [str(E) for _, E in E_unique if not _matches_precision(E, exact)]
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
            inconsistent = [str(TE) for _, TE in TE_unique if not _matches_precision(TE, exact)]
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
