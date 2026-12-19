"""重核 50 只试点公司行为：公告原文 -> 双口径（ex-rights / entitlement）核验。

输入：
* ``pilot/actions_pilot50_20261219.json``（修复前快照，提供股票名单/状态/公告 URL）；
* 公告文本缓存目录（``--ann-dir``，文件名 ``<announcement_id>.txt``；缺失时从
  ``announcement_url`` 下载 PDF 并用 pdftotext 抽取）。

输出：
* ``pilot/actions_pilot50_20261219_v2.json``：双口径核验后的公司行为；
* ``pilot/actions_pilot50_diff_20261219.json``：与修复前逐条差异清单。

用法：
    python scripts/verify_actions_pilot.py --ann-dir /tmp/ann_txt \
        --out pilot/actions_pilot50_20261219_v2.json \
        --diff pilot/actions_pilot50_diff_20261219.json
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stockpassion.actions_parse import ActionParseError, parse_announcement_text  # noqa: E402

DEFAULT_SOURCE = ROOT / "pilot" / "actions_pilot50_20261219.json"
DEFAULT_OUT = ROOT / "pilot" / "actions_pilot50_20261219_v2.json"
DEFAULT_DIFF = ROOT / "pilot" / "actions_pilot50_diff_20261219.json"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Referer": "https://www.cninfo.com.cn/",
}


def ensure_text(ann_id: str, url: str, ann_dir: Path) -> str:
    ann_dir.mkdir(parents=True, exist_ok=True)
    txt = ann_dir / f"{ann_id}.txt"
    if txt.exists() and txt.stat().st_size > 0:
        return txt.read_text(encoding="utf-8", errors="replace")
    pdf = ann_dir / f"{ann_id}.pdf"
    if not pdf.exists():
        request = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(request, timeout=30) as response:
            pdf.write_bytes(response.read())
    result = subprocess.run(
        ["pdftotext", "-layout", str(pdf), str(txt)],
        capture_output=True, text=True, timeout=60)
    if result.returncode != 0 or not txt.exists():
        raise RuntimeError(f"pdftotext 失败: {result.stderr[:120]}")
    return txt.read_text(encoding="utf-8", errors="replace")


def _round_float(value: float) -> float:
    return float(value)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--ann-dir", type=Path, default=Path("/tmp/ann_txt"))
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--diff", type=Path, default=DEFAULT_DIFF)
    args = parser.parse_args()

    source = json.loads(args.source.read_text(encoding="utf-8"))
    new_stocks = []
    diffs = []
    errors = []
    total_events = 0
    verified_events = 0

    for stock in source["stocks"]:
        code = stock["code"]
        old_events = stock.get("events", [])
        total_events += len(old_events)
        # 按公告聚合（同一公告可能含现金+转增）
        by_ann: dict[str, dict] = {}
        for event in old_events:
            by_ann.setdefault(event["announcement_id"], {
                "url": event["announcement_url"],
                "old_events": [],
            })["old_events"].append(event)

        parsed_by_ann = {}
        stock_errors = []
        for ann_id, meta in by_ann.items():
            try:
                text = ensure_text(ann_id, meta["url"], args.ann_dir)
                parsed_by_ann[ann_id] = parse_announcement_text(text)
            except Exception as exc:  # 任何公告核不出 -> 整只股票 unverifiable
                stock_errors.append(f"{ann_id}: {type(exc).__name__}: {exc}")
                errors.append((code, ann_id, str(exc)))

        if stock_errors:
            new_stocks.append({
                "code": code,
                "name": stock.get("name"),
                "status": "unverifiable",
                "announcement_ids": stock.get("announcement_ids", []),
                "events": [],
                "sources": [],
                "errors": stock_errors,
                "notes": ["存在无法核对/数字矛盾的公告，按 unverifiable 处理，不写事件"],
            })
            continue

        new_events = []
        sources = []
        for ann_id, parsed in sorted(
                parsed_by_ann.items(),
                key=lambda item: (item[1]["ex_date"], item[0]),
        ):
            meta = by_ann[ann_id]
            old_by_type = {e["action_type"]: e for e in meta["old_events"]}
            ref_old = meta["old_events"][0]
            base_fields = {
                "code": code,
                "ex_date": parsed["ex_date"],
                "announcement_date": ref_old.get("announcement_date"),
                "announcement_id": ann_id,
                "announcement_source": ref_old.get("announcement_source", "cninfo"),
                "announcement_url": ref_old.get("announcement_url"),
                "total_shares": parsed["total_shares"],
                "repurchase_shares": parsed["repurchase_shares"],
                "dividend_base_shares": parsed["dividend_base_shares"],
                "total_cash_dividend": parsed["total_cash_dividend"],
                "total_transfer_shares": parsed["total_transfer_shares"],
            }
            notes = list(parsed.get("notes", []))
            if parsed["cash_dividend_per_share_entitlement"] is not None:
                old_e = old_by_type.get("cash_dividend", {})
                old_x = old_e.get("cash_dividend_per_share")
                new_x = parsed["cash_dividend_per_share_ex_rights"]
                new_e = parsed["cash_dividend_per_share_entitlement"]
                note = ref_old.get("note") or ""
                new_events.append({
                    **base_fields,
                    "action_type": "cash_dividend",
                    "cash_dividend_per_share_ex_rights": _round_float(new_x),
                    "cash_dividend_per_share_entitlement": _round_float(new_e),
                    "share_ratio_ex_rights": None,
                    "share_ratio_entitlement": None,
                    "rights_price": None,
                    "rights_ratio": None,
                    "note": note,
                    "verification": {
                        "sources": parsed["sources"],
                        "notes": notes,
                    },
                })
                diffs.append({
                    "code": code,
                    "ex_date": parsed["ex_date"],
                    "action_type": "cash_dividend",
                    "old_value": old_x,
                    "new_ex_rights": new_x,
                    "new_entitlement": new_e,
                    "ex_rights_changed": old_x is None or abs(old_x - new_x) > 1e-9,
                    "entitlement_differs_from_old": old_x is None or abs(old_x - new_e) > 1e-9,
                    "old_total_shares": old_e.get("total_shares"),
                    "new_total_shares": parsed["total_shares"],
                    "old_base_shares": old_e.get("dividend_base_shares"),
                    "new_base_shares": parsed["dividend_base_shares"],
                    "old_repurchase_shares": old_e.get("repurchase_shares"),
                    "new_repurchase_shares": parsed["repurchase_shares"],
                    "old_total_cash": old_e.get("total_cash_dividend"),
                    "new_total_cash": parsed["total_cash_dividend"],
                    "sources": parsed["sources"],
                    "notes": notes,
                })
                verified_events += 1
            if parsed["bonus_share_ratio_entitlement"] is not None:
                old_e = old_by_type.get("bonus_share", {})
                old_x = old_e.get("share_ratio")
                new_x = parsed["bonus_share_ratio_ex_rights"]
                new_e = parsed["bonus_share_ratio_entitlement"]
                new_events.append({
                    **base_fields,
                    "action_type": "bonus_share",
                    "cash_dividend_per_share_ex_rights": None,
                    "cash_dividend_per_share_entitlement": None,
                    "share_ratio_ex_rights": _round_float(new_x),
                    "share_ratio_entitlement": _round_float(new_e),
                    "rights_price": None,
                    "rights_ratio": None,
                    "note": ref_old.get("note") or "",
                    "verification": {"sources": parsed["sources"], "notes": notes},
                })
                diffs.append({
                    "code": code, "ex_date": parsed["ex_date"], "action_type": "bonus_share",
                    "old_value": old_x, "new_ex_rights": new_x, "new_entitlement": new_e,
                    "ex_rights_changed": old_x is None or abs(old_x - new_x) > 1e-9,
                    "entitlement_differs_from_old": old_x is None or abs(old_x - new_e) > 1e-9,
                    "sources": parsed["sources"], "notes": notes,
                })
                verified_events += 1
            if parsed["transfer_share_ratio_entitlement"] is not None:
                old_e = old_by_type.get("transfer_share", {})
                old_x = old_e.get("share_ratio")
                new_x = parsed["transfer_share_ratio_ex_rights"]
                new_e = parsed["transfer_share_ratio_entitlement"]
                new_events.append({
                    **base_fields,
                    "action_type": "transfer_share",
                    "cash_dividend_per_share_ex_rights": None,
                    "cash_dividend_per_share_entitlement": None,
                    "share_ratio_ex_rights": _round_float(new_x),
                    "share_ratio_entitlement": _round_float(new_e),
                    "rights_price": None,
                    "rights_ratio": None,
                    "note": ref_old.get("note") or "",
                    "verification": {"sources": parsed["sources"], "notes": notes},
                })
                diffs.append({
                    "code": code, "ex_date": parsed["ex_date"], "action_type": "transfer_share",
                    "old_value": old_x, "new_ex_rights": new_x, "new_entitlement": new_e,
                    "ex_rights_changed": old_x is None or abs(old_x - new_x) > 1e-9,
                    "entitlement_differs_from_old": old_x is None or abs(old_x - new_e) > 1e-9,
                    "old_total_shares": old_e.get("total_shares"),
                    "new_total_shares": parsed["total_shares"],
                    "old_base_shares": old_e.get("dividend_base_shares"),
                    "new_base_shares": parsed["dividend_base_shares"],
                    "old_repurchase_shares": old_e.get("repurchase_shares"),
                    "new_repurchase_shares": parsed["repurchase_shares"],
                    "sources": parsed["sources"], "notes": notes,
                })
                verified_events += 1
            sources.append({"announcement_id": ann_id, "sources": parsed["sources"], "notes": notes})

        old_keys = sorted((e["ex_date"], e["action_type"]) for e in old_events)
        new_keys = sorted((e["ex_date"], e["action_type"]) for e in new_events)
        status = "covered" if new_events else "no_event"
        if old_keys != new_keys:
            stock_errors.append(f"事件集合变化: old={old_keys} new={new_keys}")
            status = "unverifiable"
            new_events = []
        new_stocks.append({
            "code": code,
            "name": stock.get("name"),
            "status": status,
            "announcement_ids": sorted(parsed_by_ann),
            "events": new_events,
            "sources": sources,
            "errors": stock_errors,
            "notes": stock.get("notes", []) if status == "no_event" else [],
        })

    covered = sum(1 for s in new_stocks if s["status"] == "covered")
    no_event = sum(1 for s in new_stocks if s["status"] == "no_event")
    unverifiable = sum(1 for s in new_stocks if s["status"] == "unverifiable")
    changed = [d for d in diffs if d["ex_rights_changed"] or d["entitlement_differs_from_old"]]
    summary = {
        "stocks": len(new_stocks),
        "covered": covered,
        "no_event": no_event,
        "unverifiable": unverifiable,
        "events": verified_events,
        "old_events": total_events,
        "diff_events": len(changed),
        "ex_rights_changed_events": sum(1 for d in diffs if d["ex_rights_changed"]),
        "entitlement_differs_from_old_events": sum(1 for d in diffs if d["entitlement_differs_from_old"]),
    }
    payload = {
        "version": 2,
        "batch": "pilot_50",
        "collected_on": source.get("collected_on"),
        "verified_on": "2026-12-19",
        "source": "巨潮资讯网权益分派实施公告原文；双口径核验（ex-rights / entitlement）",
        "verification_rule": "参与分配股本×名义/明示比例≈实际总额；公告数字矛盾或无法核出标 unverifiable，不入账不猜",
        "summary": summary,
        "stocks": new_stocks,
    }
    args.out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    args.diff.write_text(json.dumps({
        "version": 1,
        "summary": summary,
        "differences": diffs,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"[重核] 股票={len(new_stocks)} covered={covered} no_event={no_event} "
          f"unverifiable={unverifiable} 事件={verified_events}/{total_events}")
    print(f"[差异] 受影响事件={len(changed)}（ex-rights 变化 {summary['ex_rights_changed_events']}，"
          f"entitlement 与旧值不同 {summary['entitlement_differs_from_old_events']}）")
    if errors:
        print("[错误]")
        for code, ann_id, msg in errors[:20]:
            print(f"  {code} {ann_id}: {msg}")
    print(f"已写入 {args.out} 与 {args.diff}")
    return 0 if unverifiable == 0 and not errors and verified_events == total_events else 2


if __name__ == "__main__":
    raise SystemExit(main())
