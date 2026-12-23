"""排除名单版本化、滚动刷新、变更日志与缺数据分支测试。"""

from __future__ import annotations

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
    load_versioned_exclusions,
)
from stockpassion.value_v2.data import load_exclusions  # noqa: E402


def _base_doc():
    return {
        "schema_version": 1, "current_version": "v1",
        "versions": [{
            "version": "v1", "effective_date": "2026-12-24", "created_at": "2026-12-23",
            "entries": [
                {"code": "000001.SZ", "category": "旧", "reason": "r1", "basis": "b1",
                 "effective_date": "2026-12-24"},
                {"code": "000002.SZ", "category": "旧", "reason": "r2", "basis": "b2",
                 "effective_date": "2026-12-24"},
                {"code": "000003.SZ", "category": "旧", "reason": "r3", "basis": "b3",
                 "effective_date": "2026-12-24"},
            ],
        }],
        "unresolved": [], "refresh_runs": [], "changelog": [],
    }


def test_refresh_add_remove_and_missing_data_branch():
    doc = _base_doc()
    status = {
        # 000001：已确认解除风险 -> 移出
        "000001.SZ": {"list_status": "listed", "current_st_confirmed": True,
                      "is_current_st": False, "st_basis": "wind/announcement 复核"},
        # 000002：状态快照缺失 -> 不得自动保留或剔除
        # 000003：确认当前 ST -> 保留
        "000003.SZ": {"list_status": "listed", "current_st_confirmed": True,
                      "is_current_st": True, "st_basis": "风险警示公告"},
        # 000004：新代码确认当前 ST -> 新增
        "000004.SZ": {"list_status": "listed", "current_st_confirmed": True,
                      "is_current_st": True, "st_basis": "风险警示公告"},
        # 000005：新代码状态查不到 -> 不默认加入
    }
    res = evaluate_refresh(
        doc["versions"][0]["entries"], status,
        run_at="2026-12-31T15:00:00+08:00", effective_date="2026-12-31",
        universe_codes={"000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ", "000005.SZ"},
    )
    assert [a["code"] for a in res["added"]] == ["000004.SZ"]
    assert [r["code"] for r in res["removed"]] == ["000001.SZ"]
    assert [u["code"] for u in res["unresolved"]] == ["000002.SZ"]
    assert [m["code"] for m in res["missing_universe"]] == ["000005.SZ"]
    assert res["status"] == "incomplete_missing_data"
    # 缺数据不默认剔除：000002 仍在原名单，不产生 remove 日志
    assert not any(c["code"] == "000002.SZ" and c["action"] == "remove" for c in res["changelog"])
    assert any(c["code"] == "000002.SZ" and c["action"] == "unresolved_missing" for c in res["changelog"])
    # 变更日志可追溯：每条带时间、生效日、代码、原因、依据
    for c in res["changelog"]:
        assert c["time"] and c["effective_date"] and c["code"] and c["reason"] and c["basis"]
    new_doc = apply_refresh(doc, res, create_version=True, version_id="v2")
    assert new_doc["current_version"] == "v2"
    # 生效日前后读取不同版本
    codes_before, _, _ = load_versioned_exclusions_from_doc(new_doc, "2026-12-30")
    codes_after, _, _ = load_versioned_exclusions_from_doc(new_doc, "2026-12-31")
    assert codes_before == {"000001.SZ", "000002.SZ", "000003.SZ"}
    assert codes_after == {"000002.SZ", "000003.SZ", "000004.SZ"}
    assert "000004.SZ" in new_doc["changelog"][-1]["code"] or any(
        c["action"] == "add" and c["code"] == "000004.SZ" for c in new_doc["changelog"])


def load_versioned_exclusions_from_doc(doc, as_of):
    # 复用生产加载函数：写入临时文件
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "excl.json"
        p.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        codes, details, meta = load_versioned_exclusions(p, as_of=as_of)
        return codes, details, meta


def test_missing_all_status_no_change_and_logged():
    doc = _base_doc()
    res = evaluate_refresh(
        doc["versions"][0]["entries"], {}, run_at="2026-12-31", effective_date="2026-12-31",
        universe_codes={"000001.SZ", "000999.SZ"},
    )
    assert res["added"] == [] and res["removed"] == []
    assert {u["code"] for u in res["unresolved"]} == {"000001.SZ", "000002.SZ", "000003.SZ"}
    assert [m["code"] for m in res["missing_universe"]] == ["000999.SZ"]
    assert res["status"] == "incomplete_missing_data"
    assert all(c["action"] == "unresolved_missing" for c in res["changelog"])


def test_first_refresh_versioned_file_against_static_19():
    baseline = load_baseline_csv(ROOT / "v2_exclusions.csv")
    assert len(baseline) == 19
    vpath = ROOT / "paper_trading" / "v2_exclusions_versioned.json"
    codes, details, meta = load_versioned_exclusions(vpath, as_of="2026-12-24")
    assert len(codes) == 19 and codes == {e["code"] for e in baseline}
    assert meta["effective_date"] == "2026-12-24"
    doc = json.loads(vpath.read_text(encoding="utf-8"))
    run = doc["refresh_runs"][-1]
    assert run["added"] == [] and run["removed"] == []
    assert len(run["unresolved"]) == 15
    assert run["status"] == "incomplete_missing_data"
    # 15 只未核实项在加载结果中明确标“查不到”，不冒充已确认
    unresolved_codes = set(run["unresolved"])
    assert all(details[c]["verification_status"] == "查不到" for c in unresolved_codes)
    assert all(details[c]["verification_status"] == "confirmed" for c in codes - unresolved_codes)
    # 现有 CSV 加载仍可用；JSON 版本化名单同样可被统一加载
    csv_codes, _ = load_exclusions(ROOT / "v2_exclusions.csv")
    json_codes, json_details = load_exclusions(vpath)
    assert csv_codes == json_codes == codes
    assert all(json_details[c]["verification_status"] in ("confirmed", "查不到") for c in json_codes)
