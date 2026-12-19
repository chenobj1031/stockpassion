"""回测结果组装、内容指纹与逐笔/每日文件输出。"""

from __future__ import annotations

import csv
import hashlib
import json
from collections import Counter
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from .config import BASELINE_ID, BASELINE_NAME, DISCLAIMER, BacktestConfig
from .engine import BacktestResult
from .metrics import (
    compute_metrics,
    compute_sample_sizes,
    compute_sample_warnings,
    compute_yearly,
)

TRADE_COLUMNS = (
    "date", "code", "side", "quantity", "open_price", "price",
    "gross_amount", "commission", "stamp_duty", "transfer_fee",
    "slippage_cost", "total_fees", "total_cost", "cash_flow",
    "realized_pnl", "reason", "shares_after",
)
NAV_COLUMNS = ("date", "cash", "positions_value", "nav", "holdings_count")


def _fmt(value: Decimal | None, places: int = 2) -> str:
    if value is None:
        return ""
    quant = Decimal(1).scaleb(-places)
    return str(Decimal(value).quantize(quant, rounding=ROUND_HALF_UP))


def _trade_rows(result: BacktestResult) -> list[dict]:
    rows = []
    for fill in result.trades:
        rows.append({
            "date": fill.date.isoformat(),
            "code": fill.code,
            "side": fill.side,
            "quantity": fill.quantity,
            "open_price": _fmt(fill.open_price),
            "price": _fmt(fill.price),
            "gross_amount": _fmt(fill.gross_amount),
            "commission": _fmt(fill.commission),
            "stamp_duty": _fmt(fill.stamp_duty),
            "transfer_fee": _fmt(fill.transfer_fee),
            "slippage_cost": _fmt(fill.slippage_cost),
            "total_fees": _fmt(fill.total_fees),
            "total_cost": _fmt(fill.total_cost),
            "cash_flow": _fmt(fill.cash_flow),
            "realized_pnl": _fmt(fill.realized_pnl),
            "reason": fill.reason,
            "shares_after": fill.shares_after,
        })
    return rows


def _daily_rows(result: BacktestResult) -> list[dict]:
    return [
        {
            "date": row.date.isoformat(),
            "cash": _fmt(row.cash),
            "positions_value": _fmt(row.positions_value),
            "nav": _fmt(row.nav),
            "holdings_count": row.holdings_count,
        }
        for row in result.daily
    ]


def _rebalance_rows(result: BacktestResult) -> list[dict]:
    return [
        {
            "signal_date": item.signal_date.isoformat(),
            "exec_date": item.exec_date.isoformat(),
            "targets": list(item.targets),
            "returns": [
                {"code": code, "return_20d": _fmt(ret, 8)}
                for code, ret in item.returns
            ],
        }
        for item in result.rebalances
    ]


def _corporate_action_rows(result: BacktestResult) -> list[dict]:
    return [
        {
            "date": item.date.isoformat(),
            "code": item.code,
            "action_types": list(item.action_types),
            "shares_before": item.shares_before,
            "shares_after": item.shares_after,
            "cash_delta": _fmt(item.cash_delta),
            "note": item.note,
        }
        for item in result.corporate_actions
    ]


def _rejected_rows(result: BacktestResult) -> list[dict]:
    return [
        {
            "date": item.date.isoformat(),
            "code": item.code,
            "side": item.side,
            "reason": item.reason,
            "requested_qty": item.requested_qty,
            "detail": item.detail,
        }
        for item in result.rejected
    ]


def _no_limit_rows(result: BacktestResult) -> list[dict]:
    return [
        {"date": item.date.isoformat(), "code": item.code, "reason": item.reason}
        for item in result.no_limit_days
    ]


def _open_position_rows(result: BacktestResult) -> list[dict]:
    return [
        {
            "code": item.code,
            "shares": item.shares,
            "last_price": _fmt(item.last_price),
            "market_value": _fmt(item.market_value),
            "cost_total": _fmt(item.cost_total),
            "dividends_received": _fmt(item.dividends_received),
        }
        for item in result.open_positions
    ]


def canonical_json(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def build_report(
    result: BacktestResult,
    config: BacktestConfig,
    *,
    display_qfq: dict | None = None,
    extra: dict | None = None,
) -> dict:
    metrics = compute_metrics(result, config)
    yearly = compute_yearly(result, config)
    sample_sizes = compute_sample_sizes(result)
    sample_warnings = compute_sample_warnings(sample_sizes)
    trades = _trade_rows(result)
    daily_nav = _daily_rows(result)
    rebalances = _rebalance_rows(result)
    corporate_actions = _corporate_action_rows(result)
    rejected = _rejected_rows(result)
    open_positions = _open_position_rows(result)
    no_limit_days = _no_limit_rows(result)
    rejected_counts = dict(sorted(Counter(item["reason"] for item in rejected).items()))

    digest_payload = {
        "version": 1,
        "config": config.to_dict(),
        "window": [config.start.isoformat(), config.end.isoformat()],
        "universe": {
            "N": len(result.codes),
            "codes": list(result.codes),
            "coverage": result.coverage,
        },
        "trades": trades,
        "daily_nav": daily_nav,
        "rebalances": rebalances,
        "corporate_actions_applied": corporate_actions,
        "rejected": rejected,
        "open_positions": open_positions,
        "no_limit_days": no_limit_days,
        "metrics": metrics,
        "yearly": yearly,
        "sample_sizes": sample_sizes,
        "sample_warnings": sample_warnings,
    }
    if extra is not None:
        digest_payload["extra"] = extra
    result_digest = sha256_text(canonical_json(digest_payload))

    return {
        "version": 1,
        "baseline_id": BASELINE_ID,
        "baseline_name": BASELINE_NAME,
        "disclaimer": DISCLAIMER,
        "window": [config.start.isoformat(), config.end.isoformat()],
        "assumptions": config.to_dict(),
        "universe": {
            "N": len(result.codes),
            "covered": sample_sizes["covered"],
            "no_event": sample_sizes["no_event"],
            "codes": list(result.codes),
            "coverage": result.coverage,
        },
        "input_digest": result.input_digest,
        "result_digest": result_digest,
        "metrics": metrics,
        "yearly": yearly,
        "sample_sizes": sample_sizes,
        "sample_warnings": sample_warnings,
        "rejected_counts": rejected_counts,
        "rejected": rejected,
        "rebalances": rebalances,
        "corporate_actions_applied": corporate_actions,
        "open_positions": open_positions,
        "no_limit_days": no_limit_days,
        "trades": trades,
        "daily_nav": daily_nav,
        "display_qfq": display_qfq,
        "extra": extra,
    }


def write_outputs(report: dict, out_dir: Path) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    report_path = out_dir / "report.json"
    trades_path = out_dir / "trades.csv"
    nav_path = out_dir / "nav.csv"

    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    with trades_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=TRADE_COLUMNS)
        writer.writeheader()
        for row in report["trades"]:
            writer.writerow(row)

    with nav_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=NAV_COLUMNS)
        writer.writeheader()
        for row in report["daily_nav"]:
            writer.writerow(row)

    return {
        "report": str(report_path),
        "trades": str(trades_path),
        "nav": str(nav_path),
    }
