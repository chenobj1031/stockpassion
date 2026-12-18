"""全 A 股票池快照与试跑名单的确定性选法。

数据来源：新浪行情列表接口（2026-12-18 实测可用，带总市值字段 mktcap）。
选法（事先写死，不随运行时间变化）：

1. 股票池：快照内全部 A 股；剔除北交所（Stage 0 代码标准化明确不支持，
   本阶段不扩大改动面），剔除后按板块分层。
2. 分层：板块（沪主板/深主板/创业板/科创板）× 市值档（该板块内按
   ``(总市值, symbol)`` 升序后按三等分位切成 低/中/高 三档）。
3. 各层配额固定（合计 50）：
   沪主板 5/5/5，深主板 5/4/4，创业板 4/4/4，科创板 4/3/3。
4. 层内顺序：``sha256("<seed>|<symbol>")`` 十六进制升序，与抓取时间无关。
5. 代码前缀多样性：层内取候选时，优先取"该板块尚未出现过的 3 位前缀"中
   哈希最小者；都出现过则取哈希最小者。
6. 资格判定：按上述顺序逐只探测 2024 年日线，源返回非空且可解析才算合格；
   空数据或来源数据异常记入跳过清单并写明原因，继续取下一只，直到配额满。
"""

from __future__ import annotations

import csv
import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

from stockpassion.sources.base import SourceError

SINA_LIST_URL = (
    "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
    "Market_Center.getHQNodeData?page={page}&num={num}&sort=symbol&asc=1"
    "&node=hs_a&symbol=&_s_r_a=page"
)
SINA_COUNT_URL = (
    "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
    "Market_Center.getHQNodeStockCount?node=hs_a"
)

BOARDS = ("沪主板", "深主板", "创业板", "科创板")
ALL_BOARDS = BOARDS + ("北交所",)
TIERS = ("low", "mid", "high")
TIER_LABELS = {"low": "低市值", "mid": "中市值", "high": "高市值"}

DEFAULT_SEED = "stockpassion-stageA-2024-v1"
DEFAULT_QUOTAS = {
    "沪主板": {"low": 5, "mid": 5, "high": 5},
    "深主板": {"low": 5, "mid": 4, "high": 4},
    "创业板": {"low": 4, "mid": 4, "high": 4},
    "科创板": {"low": 4, "mid": 3, "high": 3},
}

CSV_FIELDS = ("symbol", "code", "name", "board", "mktcap_wan")


class UniverseError(RuntimeError):
    """股票池快照抓取或格式异常。"""


class SelectionError(RuntimeError):
    """选样失败（候选不足等）。"""


class SelectionAborted(RuntimeError):
    """跳过数量触发停止条件。"""


@dataclass(frozen=True, slots=True)
class UniverseEntry:
    symbol: str  # 源代码，如 sh600000
    code: str  # 6 位代码，如 600000
    name: str
    board: str
    mktcap_wan: float  # 总市值，单位：万元（源字段 mktcap，未换算）


@dataclass(frozen=True, slots=True)
class SelectedStock:
    code: str  # 标准代码，如 600000.SH
    symbol: str
    name: str
    board: str
    tier: str  # low / mid / high
    prefix: str  # 3 位代码前缀
    mktcap_wan: float
    selection_hash: str
    probe_n: int  # 选样探测时源返回的日线根数

    @property
    def tier_label(self) -> str:
        return TIER_LABELS[self.tier]

    def to_dict(self) -> dict:
        return {
            "code": self.code,
            "symbol": self.symbol,
            "name": self.name,
            "board": self.board,
            "tier": self.tier,
            "tier_label": self.tier_label,
            "prefix": self.prefix,
            "mktcap_wan": self.mktcap_wan,
            "selection_hash": self.selection_hash,
            "probe_n": self.probe_n,
        }


@dataclass
class SelectionResult:
    stocks: list[SelectedStock]
    skips: list[dict]
    probed: int
    excluded_not_in_scope: int


def classify_board(symbol: str) -> str:
    """按源代码前缀判断板块；认不出直接报错。"""
    text = symbol.strip().lower()
    if text.startswith("sh"):
        return "科创板" if text[2:5] in ("688", "689") else "沪主板"
    if text.startswith("sz"):
        return "创业板" if text[2:5] in ("300", "301") else "深主板"
    if text.startswith("bj"):
        return "北交所"
    raise UniverseError(f"无法判断板块的代码: {symbol!r}")


def standard_code(symbol: str) -> str:
    """源代码 -> 标准代码，如 sh600000 -> 600000.SH。"""
    text = symbol.strip().lower()
    body = text[2:]
    if len(body) != 6 or not body.isdigit():
        raise UniverseError(f"代码不是 6 位数字: {symbol!r}")
    board = classify_board(text)
    exchange = {"沪主板": "SH", "科创板": "SH", "深主板": "SZ", "创业板": "SZ", "北交所": "BJ"}[board]
    return f"{body}.{exchange}"


def parse_sina_rows(rows: list[dict]) -> list[UniverseEntry]:
    """解析新浪列表接口的一页数据。"""
    if not isinstance(rows, list):
        raise UniverseError("新浪列表返回不是数组")
    entries: list[UniverseEntry] = []
    for row in rows:
        if not isinstance(row, dict):
            raise UniverseError(f"行结构异常: {row!r}")
        symbol = row.get("symbol")
        code = row.get("code")
        name = row.get("name")
        mktcap = row.get("mktcap")
        if not isinstance(symbol, str) or not isinstance(code, str):
            raise UniverseError(f"缺少 symbol/code: {row!r}")
        if not isinstance(name, str):
            raise UniverseError(f"缺少 name: {row!r}")
        if mktcap is None or mktcap == "":
            raise UniverseError(f"{symbol} 缺少 mktcap，拒绝把缺失当 0")
        try:
            mktcap_wan = float(mktcap)
        except (TypeError, ValueError):
            raise UniverseError(f"{symbol} mktcap 无法解析: {mktcap!r}") from None
        if mktcap_wan <= 0:
            raise UniverseError(f"{symbol} mktcap 非正: {mktcap_wan}")
        entries.append(
            UniverseEntry(
                symbol=symbol.strip().lower(),
                code=code,
                name=name,
                board=classify_board(symbol),
                mktcap_wan=mktcap_wan,
            )
        )
    return entries


def fetch_universe(fetcher, *, page_size: int = 100, max_pages: int = 100) -> list[UniverseEntry]:
    """抓取全 A 快照；必须与源声明的总数完全一致，否则报错。"""
    count_text = fetcher(SINA_COUNT_URL)
    try:
        expected = int(json.loads(count_text))
    except (json.JSONDecodeError, TypeError, ValueError):
        raise UniverseError(f"总数接口返回无法解析: {count_text[:80]!r}") from None

    collected: dict[str, UniverseEntry] = {}
    for page in range(1, max_pages + 1):
        url = SINA_LIST_URL.format(page=page, num=page_size)
        text = fetcher(url)
        try:
            rows = json.loads(text)
        except json.JSONDecodeError as exc:
            raise UniverseError(f"第 {page} 页 JSON 解析失败: {exc}") from None
        if not rows:
            break
        for entry in parse_sina_rows(rows):
            existing = collected.get(entry.symbol)
            if existing is not None and existing != entry:
                raise UniverseError(f"{entry.symbol} 在多页中出现且内容不一致")
            collected[entry.symbol] = entry
        if len(collected) >= expected:
            break

    if len(collected) != expected:
        raise UniverseError(f"快照不完整：源声明 {expected} 只，实际拿到 {len(collected)} 只")
    return sorted(collected.values(), key=lambda e: e.symbol)


def board_counts(entries) -> dict[str, int]:
    counts = Counter(entry.board for entry in entries)
    return {board: counts.get(board, 0) for board in ALL_BOARDS}


def save_snapshot(entries, path: str | Path) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(CSV_FIELDS))
        writer.writeheader()
        for entry in entries:
            writer.writerow(
                {
                    "symbol": entry.symbol,
                    "code": entry.code,
                    "name": entry.name,
                    "board": entry.board,
                    "mktcap_wan": repr(entry.mktcap_wan),
                }
            )
    return target


def load_snapshot(path: str | Path) -> list[UniverseEntry]:
    entries: list[UniverseEntry] = []
    with Path(path).open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        if tuple(reader.fieldnames or ()) != CSV_FIELDS:
            raise UniverseError(f"快照表头不符: {reader.fieldnames!r}")
        for row in reader:
            symbol = row["symbol"].strip().lower()
            entries.append(
                UniverseEntry(
                    symbol=symbol,
                    code=row["code"].strip(),
                    name=row["name"],
                    board=classify_board(symbol),
                    mktcap_wan=float(row["mktcap_wan"]),
                )
            )
    if not entries:
        raise UniverseError("快照为空")
    return entries


def assign_tiers(entries) -> dict[str, list[UniverseEntry]]:
    """按 (mktcap_wan, symbol) 升序后按三等分位切成 low/mid/high。"""
    ordered = sorted(entries, key=lambda e: (e.mktcap_wan, e.symbol))
    n = len(ordered)
    if n < 3:
        raise SelectionError(f"样本不足以分三档: {n} 只")
    first = n // 3
    second = (2 * n) // 3
    return {
        "low": ordered[:first],
        "mid": ordered[first:second],
        "high": ordered[second:],
    }


def selection_hash(seed: str, symbol: str) -> str:
    return hashlib.sha256(f"{seed}|{symbol}".encode("utf-8")).hexdigest()


def _validate_quotas(quotas: dict[str, dict[str, int]]) -> None:
    for board, tiers in quotas.items():
        if board not in BOARDS:
            raise SelectionError(f"配额里有不支持的板块: {board!r}")
        for tier, value in tiers.items():
            if tier not in TIERS:
                raise SelectionError(f"配额里有不支持的市值档: {tier!r}")
            if not isinstance(value, int) or value < 0:
                raise SelectionError(f"配额必须是非负整数: {board}/{tier}={value!r}")


def _pick_index(pool: list[UniverseEntry], used_prefixes: set[str]) -> int:
    for index, entry in enumerate(pool):
        if entry.code[:3] not in used_prefixes:
            return index
    return 0


def select_pilot(
    universe,
    probe,
    *,
    seed: str = DEFAULT_SEED,
    quotas: dict[str, dict[str, int]] | None = None,
    max_skips: int = 30,
    max_consecutive_skips: int = 20,
) -> SelectionResult:
    """按文档写死的规则选出试跑名单。

    ``probe(entry) -> list[DailyBar]``：返回该只 2024 年日线；空列表表示无数据。
    来源解析异常（``SourceError``）记为跳过；网络/限流异常向上抛出，不吞。
    """
    quotas = quotas or DEFAULT_QUOTAS
    _validate_quotas(quotas)

    entries = list(universe)
    in_scope = [e for e in entries if e.board in BOARDS]
    excluded = len(entries) - len(in_scope)

    by_board: dict[str, list[UniverseEntry]] = defaultdict(list)
    for entry in in_scope:
        by_board[entry.board].append(entry)

    stocks: list[SelectedStock] = []
    skips: list[dict] = []
    probed = 0
    consecutive_skips = 0

    for board in BOARDS:
        board_entries = by_board.get(board, [])
        if sum(quotas.get(board, {}).values()) == 0:
            continue
        if not board_entries:
            raise SelectionError(f"股票池里没有 {board} 的股票")
        tiers = assign_tiers(board_entries)
        used_prefixes: set[str] = set()

        for tier in TIERS:
            quota = quotas.get(board, {}).get(tier, 0)
            if quota == 0:
                continue
            pool = sorted(
                tiers[tier], key=lambda e: (selection_hash(seed, e.symbol), e.symbol))
            while quota > 0:
                if not pool:
                    raise SelectionError(
                        f"{board}/{TIER_LABELS[tier]} 候选耗尽，仍缺 {quota} 只")
                index = _pick_index(pool, used_prefixes)
                entry = pool.pop(index)
                probed += 1
                reason: str | None = None
                bars = []
                try:
                    bars = probe(entry)
                except SourceError as exc:
                    reason = f"来源数据异常: {exc}"
                if reason is None and not bars:
                    reason = "2024 年无日线（源返回空数据，具体原因查不到）"

                if reason is not None:
                    skips.append(
                        {
                            "symbol": entry.symbol,
                            "code": standard_code(entry.symbol),
                            "name": entry.name,
                            "board": board,
                            "tier": TIER_LABELS[tier],
                            "prefix": entry.code[:3],
                            "selection_hash": selection_hash(seed, entry.symbol),
                            "reason": reason,
                        }
                    )
                    consecutive_skips += 1
                    if len(skips) > max_skips or consecutive_skips >= max_consecutive_skips:
                        raise SelectionAborted(
                            f"跳过 {len(skips)} 只（连续 {consecutive_skips} 只），"
                            f"触发停止条件（上限 {max_skips} / 连续 {max_consecutive_skips}）")
                    continue

                consecutive_skips = 0
                stocks.append(
                    SelectedStock(
                        code=standard_code(entry.symbol),
                        symbol=entry.symbol,
                        name=entry.name,
                        board=board,
                        tier=tier,
                        prefix=entry.code[:3],
                        mktcap_wan=entry.mktcap_wan,
                        selection_hash=selection_hash(seed, entry.symbol),
                        probe_n=len(bars),
                    )
                )
                used_prefixes.add(entry.code[:3])
                quota -= 1

    return SelectionResult(
        stocks=stocks,
        skips=skips,
        probed=probed,
        excluded_not_in_scope=excluded,
    )


def summarize_selection(stocks) -> dict:
    """给报告用的分层/前缀统计。"""
    return {
        "total": len(stocks),
        "by_board": dict(Counter(s.board for s in stocks)),
        "by_board_tier": {
            board: {
                TIER_LABELS[tier]: sum(
                    1 for s in stocks if s.board == board and s.tier == tier)
                for tier in TIERS
            }
            for board in BOARDS
        },
        "by_board_prefix": {
            board: dict(sorted(Counter(s.prefix for s in stocks if s.board == board).items()))
            for board in BOARDS
        },
    }
