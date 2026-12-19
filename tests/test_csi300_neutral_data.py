"""第二步中性化数据门禁测试：行业/市值 PIT 数据缺失时不硬做、不编造代理。"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RESEARCH_DB = ROOT / "data" / "research_v1.db"


def _load_script():
    spec = importlib.util.spec_from_file_location(
        "check_csi300_neutral_data", ROOT / "scripts" / "check_csi300_neutral_data.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.skipif(not RESEARCH_DB.exists(), reason="运行期研究库未生成")
def test_neutral_data_missing_blocks_neutralization():
    module = _load_script()
    result = module.check(RESEARCH_DB)
    assert result["eligible_codes"] == 410
    assert result["trading_days"] == 960
    assert result["eligible_stock_days"] == 393_600
    # 研究库没有行业/市值字段，不能偷用当前行业/市值倒推
    assert result["industry_or_market_cap_columns"] == []
    assert result["industry_available"] is False
    assert result["market_cap_pit_available"] is False
    assert result["can_run_neutralization"] is False
    # total_shares 只有事件日快照，远不足以覆盖每日 PIT 总股本
    ts = result["total_shares_field"]
    assert ts["codes_with_snapshot"] == 391
    assert ts["snapshot_rows"] == 2050
    assert ts["snapshot_rows"] < result["eligible_stock_days"]
    assert ts["no_event_codes_without_snapshot"] == 18
    assert "查不到" in result["stop_reason"]
