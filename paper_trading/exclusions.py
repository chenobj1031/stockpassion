"""v2 排除名单：带生效日期、变更日志、调仓日前滚动刷新。

规则：
- R2-11 排除 ST/*ST、退市整理期（以可得状态为准）；缺数据标“查不到”；
- 不得静默增减，不得为名单好看放宽标准；
- 缺数据时不默认保留也不默认剔除：记录为 unresolved，等待补抓/人工复核；
- 每次变更写 changelog（time、effective_date、code、action、reason、basis）。
"""

from __future__ import annotations

import csv
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def load_baseline_csv(path: Path | str) -> list[dict[str, str]]:
    rows = []
    with Path(path).open("r", encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            code = (r.get("代码") or "").strip()
            if not code:
                continue
            rows.append({
                "code": code,
                "category": (r.get("类别") or "").strip(),
                "reason": (r.get("原因") or "").strip(),
                "basis": (r.get("公告/证据") or "").strip(),
            })
    return rows


def load_latest_status_snapshot(
    *,
    active_json: Path | str | None = None,
    delisted_json: Path | str | None = None,
    active_coverage_csv: Path | str | None = None,
    delisted_coverage_csv: Path | str | None = None,
) -> dict[str, dict[str, Any]]:
    """把仓库现有最新快照整理成 代码→状态；缺字段明确标查不到，不推断。"""
    risk: dict[str, dict[str, str]] = {}
    for cov_path in (active_coverage_csv, delisted_coverage_csv):
        if not cov_path or not Path(cov_path).exists():
            continue
        with Path(cov_path).open("r", encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                code = (r.get("code") or "").strip()
                if not code:
                    continue
                risk[code] = {
                    "risk_n": (r.get("risk_n") or "").strip(),
                    "risk_types": (r.get("risk_types") or "").strip(),
                    "flags": (r.get("flags") or "").strip(),
                }
    status: dict[str, dict[str, Any]] = {}
    if active_json and Path(active_json).exists():
        for s in json.loads(Path(active_json).read_text(encoding="utf-8")).get("stocks", []):
            code = s["code"]
            r = risk.get(code, {})
            status[code] = {
                "list_status": s.get("status") or "listed",
                "delist_date": s.get("delist_date"),
                "current_st": "查不到（现有快照无当前 ST 状态字段）",
                "st_history": (f"历史有风险记录（{r.get('risk_types')}），非当前状态"
                               if int(r.get("risk_n") or 0) > 0 else "查不到"),
                "delisting_period": "查不到（现有快照无退市整理期起止字段）",
                "risk_n": r.get("risk_n"),
                "risk_types": r.get("risk_types"),
                "flags": r.get("flags"),
            }
    if delisted_json and Path(delisted_json).exists():
        for s in json.loads(Path(delisted_json).read_text(encoding="utf-8")).get("stocks", []):
            code = s["code"]
            r = risk.get(code, {})
            has_st = int(r.get("risk_n") or 0) > 0
            status[code] = {
                "list_status": s.get("status") or "delisted",
                "delist_date": s.get("delist_date"),
                "current_st": "不适用（已退市）",
                "st_history": (f"已确认历史 ST/*ST（{r.get('risk_types')}）" if has_st
                               else "查不到（现有快照无 ST 记录）"),
                "delisting_period": "查不到（现有快照无退市整理期起止字段）",
                "st_confirmed": has_st,
                "risk_n": r.get("risk_n"),
                "risk_types": r.get("risk_types"),
                "flags": r.get("flags"),
            }
    return status


def evaluate_refresh(
    existing_entries: Iterable[dict[str, Any]],
    status_map: dict[str, dict[str, Any]],
    *,
    run_at: str | None = None,
    effective_date: str,
    universe_codes: Iterable[str] | None = None,
) -> dict[str, Any]:
    """对比现有名单与状态快照：只对已确认状态增减；缺失标查不到、不自动保留/剔除。"""
    run_at = run_at or _now()
    existing = {e["code"]: e for e in existing_entries}
    added: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    verified_keep: list[dict[str, Any]] = []

    for code, entry in sorted(existing.items()):
        st = status_map.get(code)
        if st is None:
            unresolved.append({
                "code": code, "reason": "查不到（状态快照无此代码）",
                "detail": "不默认保留、不默认剔除，等待补抓/人工复核",
                "basis": "status_map missing", "run_at": run_at,
            })
            continue
        list_status = st.get("list_status")
        if list_status == "delisted":
            if st.get("st_confirmed"):
                verified_keep.append({
                    "code": code,
                    "reason": "已退市且历史确认 *ST/ST；退市整理期查不到",
                    "basis": f"list_status=delisted, delist_date={st.get('delist_date')}, "
                             f"risk_types={st.get('risk_types')}",
                })
            else:
                unresolved.append({
                    "code": code, "reason": "ST 历史查不到；退市整理期查不到",
                    "detail": "已退市但无法确认 ST/退市整理期，不默认保留、不默认剔除",
                    "basis": f"list_status=delisted, delist_date={st.get('delist_date')}, risk_n={st.get('risk_n')}",
                    "run_at": run_at,
                })
            continue
        # listed：当前 ST 状态是否明确
        current_st = st.get("current_st")
        if st.get("current_st_confirmed") is True:
            if st.get("is_current_st") is True:
                verified_keep.append({
                    "code": code, "reason": "当前确认 ST/*ST",
                    "basis": str(st.get("st_basis") or "current_st_confirmed"),
                })
            else:
                removed.append({
                    "code": code, "reason": "当前确认非 ST 且非退市整理期",
                    "basis": str(st.get("st_basis") or "current_st_confirmed"),
                    "run_at": run_at,
                })
        else:
            unresolved.append({
                "code": code, "reason": "当前 ST 状态查不到",
                "detail": f"{current_st or '查不到'}；不默认保留、不默认剔除",
                "basis": "current_st unverified", "run_at": run_at,
            })

    # 新增检查：只加已确认当前 ST 或已确认处于退市整理期的代码
    candidates = set(universe_codes) if universe_codes is not None else set(status_map)
    for code in sorted(candidates - set(existing)):
        st = status_map.get(code)
        if st is None:
            continue
        confirmed_st = st.get("current_st_confirmed") is True and st.get("is_current_st") is True
        confirmed_period = st.get("delisting_period_status") == "confirmed_in_period"
        if confirmed_st or confirmed_period:
            reason = ("当前确认 ST/*ST" if confirmed_st else "确认处于退市整理期")
            basis = str(st.get("st_basis") or st.get("delisting_period_basis") or "confirmed")
            added.append({
                "code": code, "reason": reason, "basis": basis, "run_at": run_at,
            })

    # 缺失状态对新增候选同样标查不到，不当成“非 ST”也不默认剔除
    active_universe = [c for c in sorted(candidates) if c not in existing]
    missing_universe = [
        {"code": c, "reason": "查不到（状态快照无此代码）",
         "detail": "无法判断是否应新增，不默认加入也不默认忽略"}
        for c in active_universe if c not in status_map
    ]
    unverified_universe = [
        c for c in active_universe
        if c in status_map
        and not (status_map[c].get("current_st_confirmed") is True)
        and status_map[c].get("delisting_period_status") != "confirmed_in_period"
    ]

    changelog: list[dict[str, Any]] = []
    for a in added:
        changelog.append({
            "time": run_at, "effective_date": effective_date, "action": "add",
            "code": a["code"], "reason": a["reason"], "basis": a["basis"],
        })
    for r in removed:
        changelog.append({
            "time": run_at, "effective_date": effective_date, "action": "remove",
            "code": r["code"], "reason": r["reason"], "basis": r["basis"],
        })
    for u in unresolved:
        changelog.append({
            "time": run_at, "effective_date": effective_date, "action": "unresolved_missing",
            "code": u["code"], "reason": u["reason"], "basis": u["basis"],
        })
    for k in verified_keep:
        changelog.append({
            "time": run_at, "effective_date": effective_date, "action": "verified_keep",
            "code": k["code"], "reason": k["reason"], "basis": k["basis"],
        })

    status = "ok" if not unresolved and not missing_universe else "incomplete_missing_data"
    return {
        "run_at": run_at, "effective_date": effective_date, "status": status,
        "added": added, "removed": removed, "unresolved": unresolved,
        "verified_keep": verified_keep, "missing_universe": missing_universe,
        "unverified_universe_count": len(unverified_universe),
        "changelog": changelog,
    }


def load_versioned_exclusions(
    path: Path | str, as_of: str | None = None
) -> tuple[set[str], dict[str, dict[str, Any]], dict[str, Any]]:
    """按生效日期读取版本化排除名单；返回 (codes, details, meta)。"""
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    versions = sorted(doc.get("versions", []), key=lambda v: v.get("effective_date", ""))
    eligible = [v for v in versions if as_of is None or v.get("effective_date", "") <= as_of]
    if not eligible:
        raise ValueError(f"查不到：{as_of} 没有已生效的排除名单版本")
    ver = eligible[-1]
    unresolved_by_code = {u["code"]: u for u in doc.get("unresolved", [])}
    details = {}
    for e in ver.get("entries", []):
        entry = dict(e)
        u = unresolved_by_code.get(e["code"])
        entry["verification_status"] = "查不到" if u else "confirmed"
        if u:
            entry["unresolved_reason"] = u.get("reason", "查不到")
        details[e["code"]] = entry
    meta = {
        "version": ver.get("version"), "effective_date": ver.get("effective_date"),
        "as_of": as_of, "source": str(path),
        "unresolved": [u for u in doc.get("unresolved", []) if u.get("code") in details],
    }
    return set(details), details, meta


def apply_refresh(
    doc: dict[str, Any],
    result: dict[str, Any],
    *,
    create_version: bool = False,
    version_id: str | None = None,
) -> dict[str, Any]:
    """把刷新结果落入版本化文档：变更写日志；不静默增减；缺数据只记 unresolved。"""
    doc = json.loads(json.dumps(doc))  # deep copy
    doc.setdefault("refresh_runs", []).append({
        "run_at": result["run_at"], "effective_date": result["effective_date"],
        "status": result["status"],
        "added": [a["code"] for a in result["added"]],
        "removed": [r["code"] for r in result["removed"]],
        "unresolved": [u["code"] for u in result["unresolved"]],
        "verified_keep": [k["code"] for k in result["verified_keep"]],
        "missing_universe_count": len(result.get("missing_universe", [])),
        "unverified_universe_count": result.get("unverified_universe_count", 0),
    })
    doc.setdefault("changelog", []).extend(result["changelog"])
    doc["unresolved"] = result["unresolved"]
    if result["added"] or result["removed"]:
        if not create_version:
            raise ValueError("有新增/移出变更时必须显式 create_version=True，避免静默改名单")
        versions = doc.setdefault("versions", [])
        latest = sorted(versions, key=lambda v: v.get("effective_date", ""))[-1]
        entries = {e["code"]: e for e in latest.get("entries", [])}
        for r in result["removed"]:
            entries.pop(r["code"], None)
        for a in result["added"]:
            entries[a["code"]] = {
                "code": a["code"], "category": "滚动刷新",
                "reason": a["reason"], "basis": a["basis"],
                "effective_date": result["effective_date"],
            }
        new_ver = version_id or f"v{len(versions) + 1}"
        versions.append({
            "version": new_ver, "effective_date": result["effective_date"],
            "created_at": result["run_at"], "entries": list(entries.values()),
        })
        doc["current_version"] = new_ver
    return doc
