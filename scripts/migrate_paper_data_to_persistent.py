#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 value_market.db / v2_inputs.db / 模拟盘账本与状态文件迁移到持久目录。

- 路径唯一配置项：paper_trading.config.PERSISTENT_ROOT（默认 /home/trae/stockpassion，
  可用环境变量 STOCKPASSION_DATA_ROOT 覆盖）。
- 迁移前记录 SHA256 / 大小 / SQLite 关键表行数；迁移后逐项核对。
- 缺失文件如实记录“查不到/不存在”，不创建空库、不估算。
- 旧副本保留，不自动删除；清理候选列在报告里供确认。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))
from paper_trading import config as PC  # noqa: E402

KEY_TABLES = {
    "value_market.db": ["stocks", "raw_bars", "valuation_daily", "financial_reports",
                        "corporate_actions", "risk_status", "index_membership"],
    "v2_inputs.db": ["stock_industry_current", "delist_consolidation", "delisted_st_supplement"],
}


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sqlite_counts(path: Path, tables: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {"opened": False, "tables": {}, "error": None}
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        out["opened"] = True
        existing = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        for t in tables:
            if t in existing:
                out["tables"][t] = int(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
            else:
                out["tables"][t] = "查不到（表不存在）"
        conn.close()
    except sqlite3.Error as exc:
        out["error"] = str(exc)
    return out


def inv(path: Path, tables: list[str] | None = None) -> dict[str, Any]:
    if not path.exists():
        return {"path": str(path), "exists": False, "status": "查不到（文件不存在）"}
    info: dict[str, Any] = {
        "path": str(path), "exists": True, "size_bytes": path.stat().st_size,
        "sha256": sha256(path),
    }
    if tables is not None:
        info["row_counts"] = sqlite_counts(path, tables)
    elif path.suffix == ".json":
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            info["json_parsed"] = isinstance(data, dict)
        except Exception as exc:
            info["json_parsed"] = False
            info["error"] = str(exc)
    return info


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source-data", default=str(ROOT / "data"))
    ap.add_argument("--target-root", default=str(PC.PERSISTENT_ROOT))
    ap.add_argument("--report", default=str(ROOT / "docs" / "paper_data_migration_v1.json"))
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    source_data = Path(args.source_data)
    target_root = Path(args.target_root)
    target_data = target_root / "data"
    target_state = target_root / "paper_trading"
    target_root.mkdir(parents=True, exist_ok=True)
    target_data.mkdir(parents=True, exist_ok=True)
    target_state.mkdir(parents=True, exist_ok=True)

    expected = [
        ("value_market.db", source_data / "value_market.db", target_data / "value_market.db",
         KEY_TABLES["value_market.db"]),
        ("v2_inputs.db", source_data / "v2_inputs.db", target_data / "v2_inputs.db",
         KEY_TABLES["v2_inputs.db"]),
        ("paper_state.json", source_data / "paper_trading" / "state.json",
         target_state / "state.json", None),
    ]
    # 账本/状态目录下其它文件（如 journal、报告）一并列入
    src_state_dir = source_data / "paper_trading"
    extra = []
    if src_state_dir.exists():
        for p in sorted(src_state_dir.rglob("*")):
            if p.is_file() and p.name != "state.json":
                rel = p.relative_to(src_state_dir)
                extra.append((f"paper_state/{rel.as_posix()}", p, target_state / rel, None))
    # 现有其它 data 文件（如 universe 快照）一并迁移，保持相对目录
    aux = []
    if source_data.exists():
        for p in sorted(source_data.iterdir()):
            if p.is_file() and p.name not in ("value_market.db", "v2_inputs.db"):
                aux.append((f"data/{p.name}", p, target_data / p.name, None))

    entries = []
    for name, src, dst, tables in expected + extra + aux:
        pre = inv(src, tables)
        item = {"name": name, "source": pre, "target": str(dst), "target_pre": inv(dst, tables)}
        if pre["exists"] and args.apply:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if not dst.exists():
                shutil.copy2(src, dst)
            post = inv(dst, tables)
            item["target_post"] = post
            item["sha256_match"] = post.get("sha256") == pre.get("sha256")
            item["size_match"] = post.get("size_bytes") == pre.get("size_bytes")
            item["opened_ok"] = (post.get("row_counts", {}).get("opened")
                                 if tables is not None else (post.get("json_parsed", True) if dst.suffix == ".json" else True))
            if tables is not None:
                item["row_counts_match"] = (post.get("row_counts", {}).get("tables")
                                            == pre.get("row_counts", {}).get("tables"))
            else:
                item["row_counts_match"] = None
            item["status"] = "migrated_verified" if (item["sha256_match"] and item["size_match"]
                                                     and item["opened_ok"] and item["row_counts_match"] is not False) else "mismatch"
        elif pre["exists"] and not args.apply:
            item["status"] = "dry_run"
        else:
            item["status"] = "missing_source"
        entries.append(item)

    missing = [e["name"] for e in entries if e["status"] == "missing_source"]
    mismatches = [e["name"] for e in entries if e["status"] == "mismatch"]
    report = {
        "schema_version": 1,
        "generated_on": "2026-12-23",
        "config_root": str(PC.PERSISTENT_ROOT),
        "env_var": PC.PERSISTENT_ROOT_ENV,
        "source_data": str(source_data),
        "target_root": str(target_root),
        "entries": entries,
        "summary": {
            "total_checked": len(entries),
            "migrated_verified": sum(1 for e in entries if e["status"] == "migrated_verified"),
            "missing_source": missing,
            "mismatches": mismatches,
            "note": "缺失文件如实标查不到，不创建空库、不估算；旧副本全部保留，未删除。",
        },
        "cleanup_candidates_old_copies": [
            e["source"]["path"] for e in entries if e["source"].get("exists")
        ],
    }
    Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"summary": report["summary"], "report": args.report,
                      "entries": [{"name": e["name"], "status": e["status"],
                                   "exists": e["source"]["exists"],
                                   "size": e["source"].get("size_bytes"),
                                   "sha256_match": e.get("sha256_match"),
                                   "row_counts_match": e.get("row_counts_match")} for e in entries]},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
