"""系统级“不能判”闸门：统一状态、原因码、输出禁令与温度隔离断言。

状态只有两种：
- ``ok``：可以判，正常进入原规则分支；
- ``cannot_judge``：不能判，必须带原因码与原因说明，且不得产生产出
  （档位 ``tier``、数量 ``quantity``、目标 ``target_each``、``output`` 一律为 None）。

四类原因码（至少覆盖）：
- ``primary_indicator_missing``：主指标缺失（该有的字段/该有的日子没有值）；
- ``before_field_start``：落在字段起始日之前（个股成交额 2021-01-04 起、估值 2018-01-02 起）；
- ``not_applicable``：口径不适用（无 PIT 历史行业分类、无北交所覆盖）；
- ``insufficient_sample``：样本不足（N<30，不可用于统计或调参）。

硬约束：
- 判定侧遇到 ``cannot_judge`` 就停在这一步，不产出档位、不产出数量；
- 页面/日报/账本必须如实透传原因码，不得被默认值或替代指标顶掉；
- 温度不得影响仓位：``assert_temperature_not_affecting_positions()`` 用 AST 检查
  判定/仓位相关模块，发现任何温度引用即抛 AssertionError。
"""

from __future__ import annotations

import ast
import importlib
import inspect
from dataclasses import dataclass, field as dc_field
from typing import Any, Mapping, Sequence

STATUS_OK = "ok"
STATUS_CANNOT_JUDGE = "cannot_judge"

REASON_PRIMARY_INDICATOR_MISSING = "primary_indicator_missing"
REASON_BEFORE_FIELD_START = "before_field_start"
REASON_NOT_APPLICABLE = "not_applicable"
REASON_INSUFFICIENT_SAMPLE = "insufficient_sample"

REASON_CODES = (
    REASON_PRIMARY_INDICATOR_MISSING,
    REASON_BEFORE_FIELD_START,
    REASON_NOT_APPLICABLE,
    REASON_INSUFFICIENT_SAMPLE,
)

REASON_LABELS = {
    REASON_PRIMARY_INDICATOR_MISSING: "主指标缺失",
    REASON_BEFORE_FIELD_START: "落在字段起始日之前",
    REASON_NOT_APPLICABLE: "口径不适用",
    REASON_INSUFFICIENT_SAMPLE: "样本不足",
}

# 字段起始日（事前写死；早于该日一律不能判，不用默认值/替代值顶替）
FIELD_START_DATES = {
    "stock_amount": "2021-01-04",   # 个股成交额 raw_bars.amount
    "valuation": "2018-01-02",      # 估值（PE/PB/股息率等）
}
FIELD_LABELS = {
    "stock_amount": "个股成交额",
    "valuation": "估值",
}

# N<30 一票否决：不可用于统计或调参
MIN_SAMPLE_N = 30

APPLICABILITY_SCOPES = {
    "pit_industry_history": "无 PIT 历史行业分类",
    "bse_coverage": "无北交所覆盖",
}

# 判定/仓位相关模块：不得引用市场温度
DECISION_MODULES = (
    "paper_trading.a_leg",
    "paper_trading.v2_leg",
    "paper_trading.data_a",
    "paper_trading.data_v2",
    "paper_trading.benchmarks",
    "paper_trading.trial_run",
    "paper_trading.trial_run_v2",
    "stockpassion.value_v2.engine",
    "stockpassion.value_v2.rules",
    "stockpassion.value_v2.config",
)


@dataclass(frozen=True)
class JudgmentGate:
    status: str = STATUS_OK
    reason_code: str | None = None
    reason: str | None = None
    reason_label: str | None = None
    field: str | None = None
    field_start: str | None = None
    scope: str | None = None
    n: int | None = None
    min_n: int | None = None
    details: dict[str, Any] = dc_field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.status not in (STATUS_OK, STATUS_CANNOT_JUDGE):
            raise AssertionError(f"非法闸门状态：{self.status!r}")
        if self.status == STATUS_CANNOT_JUDGE:
            if self.reason_code not in REASON_CODES:
                raise AssertionError(f"不能判必须带合法原因码，实际：{self.reason_code!r}")
            if not self.reason:
                raise AssertionError("不能判必须带原因说明")
            if self.reason_label is None:
                object.__setattr__(self, "reason_label", REASON_LABELS[self.reason_code])
        else:
            if self.reason_code is not None or self.reason is not None:
                raise AssertionError("可判闸门不应携带不能判原因")

    @property
    def can_judge(self) -> bool:
        return self.status == STATUS_OK

    @property
    def cannot_judge(self) -> bool:
        return self.status == STATUS_CANNOT_JUDGE

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "status": self.status,
            "can_judge": self.can_judge,
            "cannot_judge": self.cannot_judge,
            "reason_code": self.reason_code,
            "reason_label": self.reason_label,
            "reason": self.reason,
            "field": self.field,
            "field_start": self.field_start,
            "scope": self.scope,
            "n": self.n,
            "min_n": self.min_n,
            # 不能判时一律不产出档位/数量/目标（显式写 None，避免默认值冒充结论）
            "tier": None,
            "quantity": None,
            "target_each": None,
            "output": None,
        }
        if self.details:
            out["details"] = dict(self.details)
        return out


def ok(*, scope: str | None = None, field: str | None = None,
       field_start: str | None = None, n: int | None = None,
       min_n: int | None = None, **details: Any) -> JudgmentGate:
    return JudgmentGate(
        status=STATUS_OK, scope=scope, field=field, field_start=field_start,
        n=n, min_n=min_n, details=dict(details))


def cannot_judge(
    reason_code: str,
    reason: str,
    *,
    field: str | None = None,
    field_start: str | None = None,
    scope: str | None = None,
    n: int | None = None,
    min_n: int | None = None,
    **details: Any,
) -> JudgmentGate:
    return JudgmentGate(
        status=STATUS_CANNOT_JUDGE,
        reason_code=reason_code,
        reason=reason,
        field=field,
        field_start=field_start,
        scope=scope,
        n=n,
        min_n=min_n,
        details=dict(details),
    )


def gate_primary_missing(
    reason: str,
    *,
    scope: str | None = None,
    **details: Any,
) -> JudgmentGate:
    return cannot_judge(
        REASON_PRIMARY_INDICATOR_MISSING, reason, scope=scope, **details)


def check_field_start(field: str, day: str | None, *,
                      scope: str | None = None) -> JudgmentGate:
    """字段起始日闸门：早于起始日直接不能判（不得用默认值/替代值带过）。"""
    if field not in FIELD_START_DATES:
        raise KeyError(f"未登记字段起始日：{field}")
    start = FIELD_START_DATES[field]
    label = FIELD_LABELS.get(field, field)
    if day is None:
        return cannot_judge(
            REASON_BEFORE_FIELD_START,
            f"{label}无法判断：输入日期查不到（字段 {field} 自 {start} 起才有值）",
            field=field, field_start=start, scope=scope,
        )
    if str(day)[:10] < start:
        return cannot_judge(
            REASON_BEFORE_FIELD_START,
            f"落在字段起始日之前：{label}（{field}）自 {start} 起才有值，输入 {str(day)[:10]}",
            field=field, field_start=start, scope=scope,
        )
    return ok(scope=scope, field=field, field_start=start, day=str(day)[:10])


def field_start_gates(day: str | None, *,
                      fields: Sequence[str] | None = None) -> list[JudgmentGate]:
    names = tuple(fields) if fields is not None else tuple(FIELD_START_DATES)
    return [check_field_start(f, day) for f in names]


def check_sample_size(n: int | None, *, min_n: int = MIN_SAMPLE_N,
                      scope: str | None = None) -> JudgmentGate:
    """样本量闸门：N<30（默认）不能判，不可用于统计或调参。"""
    if n is None or n < min_n:
        return cannot_judge(
            REASON_INSUFFICIENT_SAMPLE,
            f"样本不足：N={n} < {min_n}，不可用于统计或调参",
            scope=scope, n=n, min_n=min_n,
        )
    return ok(scope=scope, n=n, min_n=min_n)


def gate_insufficient_sample(n: int | None, *, min_n: int = MIN_SAMPLE_N,
                             scope: str | None = None,
                             reason: str | None = None,
                             **details: Any) -> JudgmentGate:
    if n is not None and n >= min_n and reason is None:
        return ok(scope=scope, n=n, min_n=min_n)
    text = reason or f"样本不足：N={n} < {min_n}，不可用于统计或调参"
    return cannot_judge(
        REASON_INSUFFICIENT_SAMPLE, text, scope=scope, n=n, min_n=min_n,
        **details)


def not_applicable(scope: str, reason: str | None = None,
                   **details: Any) -> JudgmentGate:
    label = APPLICABILITY_SCOPES.get(scope, scope)
    text = reason or f"口径不适用：{label}"
    return cannot_judge(REASON_NOT_APPLICABLE, text, scope=scope, **details)


def pit_industry_history_gate() -> JudgmentGate:
    return not_applicable(
        "pit_industry_history",
        "口径不适用：无 PIT 历史行业分类（仅有当前分类，不能冒充历史时点分类）",
    )


def bse_coverage_gate(code: str | None = None) -> JudgmentGate:
    detail = f"（{code}）" if code else ""
    return not_applicable(
        "bse_coverage",
        f"口径不适用：无北交所覆盖{detail}（北交所数据源未验证）",
        code=code,
    )


def is_bse_stock(code: str | None = None, board: str | None = None) -> bool:
    """判断是否北交所标的：看板块名或代码（.BJ / 4、8 开头六位码）。"""
    text = str(board or "").upper()
    if any(k in text for k in ("北交所", "北证", "北京证券", "BSE")) or text == "BJ":
        return True
    raw = str(code or "").strip().upper()
    if raw.endswith(".BJ"):
        return True
    body = raw.split(".", 1)[0]
    return len(body) == 6 and body.isdigit() and body[0] in ("4", "8")


def assert_cannot_judge_has_no_output(verdict: Mapping[str, Any] | JudgmentGate) -> None:
    """代码级断言：不能判的结论不得带档位/数量/目标等产出。"""
    data = verdict.to_dict() if isinstance(verdict, JudgmentGate) else dict(verdict)
    if data.get("status") == STATUS_CANNOT_JUDGE or data.get("can_judge") is False:
        for key in ("tier", "quantity", "target_each", "output"):
            if data.get(key) is not None:
                raise AssertionError(
                    f"不能判时不得产出 {key}：{data.get('reason_code')} -> {data.get(key)!r}")


# ---------- 温度不得影响仓位：代码级断言 ----------

def find_temperature_references(sources: Mapping[str, str]) -> list[str]:
    """扫描源码 AST，找出任何对市场温度模块/标识符的引用。"""
    refs: list[str] = []
    for mod, src in sources.items():
        tree = ast.parse(src)
        for node in ast.walk(tree):
            hit: str | None = None
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if "temperature" in alias.name.lower():
                        hit = f"import {alias.name}"
                        break
            elif isinstance(node, ast.ImportFrom):
                modname = node.module or ""
                names = ",".join(a.name for a in node.names)
                if "temperature" in modname.lower():
                    hit = f"from {modname} import {names}"
                elif "temperature" in names.lower():
                    hit = f"from {modname} import {names}"
            elif (isinstance(node, ast.Name) and "temperature" in node.id.lower()
                  and node.id != "assert_temperature_not_affecting_positions"):
                hit = f"name {node.id}"
            elif (isinstance(node, ast.Attribute) and "temperature" in node.attr.lower()
                  and node.attr != "assert_temperature_not_affecting_positions"):
                hit = f"attribute {node.attr}"
            elif isinstance(node, ast.arg) and "temperature" in node.arg.lower():
                hit = f"arg {node.arg}"
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and \
                    "temperature" in node.name.lower():
                hit = f"function {node.name}"
            elif isinstance(node, ast.keyword) and node.arg and "temperature" in node.arg.lower():
                hit = f"keyword {node.arg}"
            elif (isinstance(node, ast.Constant) and isinstance(node.value, str)
                  and "market_temperature" in node.value.lower()):
                hit = f"string {node.value[:40]!r}"
            if hit:
                refs.append(f"{mod}:{getattr(node, 'lineno', '?')} {hit}")
    return refs


def decision_module_sources(modules: Sequence[str] | None = None) -> dict[str, str]:
    out: dict[str, str] = {}
    for name in (modules or DECISION_MODULES):
        out[name] = inspect.getsource(importlib.import_module(name))
    return out


def assert_temperature_not_affecting_positions(
    sources: Mapping[str, str] | None = None,
    *,
    modules: Sequence[str] | None = None,
) -> None:
    """代码级断言：判定/仓位模块不得引用市场温度，防止以后有人接上去。"""
    refs = find_temperature_references(
        sources if sources is not None else decision_module_sources(modules))
    if refs:
        raise AssertionError(
            "温度不得影响仓位：判定/仓位模块出现温度引用：" + "；".join(refs))
