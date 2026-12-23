#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v2 排除名单滚动刷新：带生效日期版本 + 变更日志；缺数据标查不到。

用法（首次生成版本化名单，使用仓库现有最新快照，不联网）：
  python3 scripts/refresh_v2_exclusions.py --init --apply

后续调仓日前重抓状态后刷新：
  python3 scripts/refresh_v2_exclusions.py --refresh --effective-date YYYY-MM-DD --apply
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from paper_trading.exclusions import (  # noqa: E402
    apply_refresh,
    evaluate_refresh,
    load_baseline_csv,
    load_latest_status_snapshot,
)


def main() -> int:
    ap = argparse.ArgumentParser(description="v2 排除名单滚动刷新")
    ap.add_argument("--init", action="store_true", help="首次把静态 CSV 版本化并刷新")
    ap.add_argument("--refresh", action="store_true", help="用最新状态快照刷新现有版本化名单")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--baseline", default=str(ROOT / "v2_exclusions.csv"))
    ap.add_argument("--versioned", default=str(ROOT / "paper_trading" / "v2_exclusions_versioned.json"))
    ap.add_argument("--active-json", default=str(ROOT / "pilot" / "value_active5222.json"))
    ap.add_argument("--delisted-json", default=str(ROOT / "pilot" / "value_delisted216.json"))
    ap.add_argument("--active-coverage", default=str(ROOT / "docs" / "value_active5222_coverage_v1.csv"))
    ap.add_argument("--delisted-coverage", default=str(ROOT / "docs" / "value_delisted216_coverage_v1.csv"))
    ap.add_argument("--effective-date", default="2026-12-24")
    ap.add_argument("--run-at", default="2026-12-23")
    args = ap.parse_args()

    status_map = load_latest_status_snapshot(
        active_json=args.active_json, delisted_json=args.delisted_json,
        active_coverage_csv=args.active_coverage, delisted_coverage_csv=args.delisted_coverage,
    )
    versioned_path = Path(args.versioned)
    if args.init:
        baseline = load_baseline_csv(args.baseline)
        entries = [{
            **e, "effective_date": args.effective_date,
            "basis_source": f"{Path(args.baseline).name}（原静态 19 只，无原始生效日期；首次版本化生效日 {args.effective_date}）",
        } for e in baseline]
        doc = {
            "schema_version": 1,
            "generated_at": args.run_at,
            "baseline_csv": Path(args.baseline).name,
            "current_version": "v1",
            "versions": [{
                "version": "v1", "effective_date": args.effective_date,
                "created_at": args.run_at, "entries": entries,
            }],
            "unresolved": [],
            "refresh_runs": [],
            "changelog": [{
                "time": args.run_at, "effective_date": args.effective_date,
                "action": "baseline_import", "code": e["code"],
                "reason": e["reason"], "basis": e["basis"],
            } for e in entries],
            "source_snapshot": {
                "as_of": "仓库现有最新快照（value_active5222/value_delisted216 + coverage_v1；raw_end 2026-12-18）",
                "sources": {
                    "active_json": Path(args.active_json).name,
                    "delisted_json": Path(args.delisted_json).name,
                    "active_coverage": Path(args.active_coverage).name,
                    "delisted_coverage": Path(args.delisted_coverage).name,
                },
                "note": "现有快照无“当前 ST 状态/退市整理期起止”字段；缺项标查不到，不默认保留或剔除。",
            },
        }
    else:
        doc = json.loads(versioned_path.read_text(encoding="utf-8"))
        entries = sorted(doc["versions"], key=lambda v: v["effective_date"])[-1]["entries"]

    existing_entries = sorted(doc["versions"], key=lambda v: v["effective_date"])[-1]["entries"]
    universe = set(status_map)
    result = evaluate_refresh(
        existing_entries, status_map, run_at=args.run_at,
        effective_date=args.effective_date, universe_codes=universe,
    )
    # 与静态 CSV 19 只的直接差异（首次刷新）
    baseline_codes = {e["code"] for e in load_baseline_csv(args.baseline)}
    current_codes = {e["code"] for e in existing_entries}
    stdout_result = {
        "run_at": result["run_at"], "effective_date": result["effective_date"],
        "status": result["status"],
        "existing_n": len(existing_entries),
        "added": [a["code"] for a in result["added"]],
        "removed": [r["code"] for r in result["removed"]],
        "verified_keep_n": len(result["verified_keep"]),
        "verified_keep": [k["code"] for k in result["verified_keep"]],
        "unresolved_n": len(result["unresolved"]),
        "unresolved": result["unresolved"],
        "diff_vs_static_19": {
            "baseline_n": len(baseline_codes),
            "added_vs_static": sorted(current_codes - baseline_codes),
            "removed_vs_static": sorted(baseline_codes - current_codes),
            "unresolved_vs_static": sorted(u["code"] for u in result["unresolved"]),
        },
        "universe_n": len(universe),
        "missing_universe_n": len(result["missing_universe"]),
        "unverified_universe_count": result.get("unverified_universe_count", 0),
    }
    if args.apply:
        new_doc = apply_refresh(doc, result, create_version=False)
        versioned_path.write_text(json.dumps(new_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(stdout_result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
