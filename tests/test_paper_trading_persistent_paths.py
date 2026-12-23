"""持久目录配置与账本默认路径测试。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from paper_trading import config as C  # noqa: E402
from paper_trading import store  # noqa: E402


def test_paths_derive_from_single_persistent_root():
    assert C.VALUE_MARKET_DB_PATH == C.PERSISTENT_ROOT / "data" / "value_market.db"
    assert C.V2_INPUTS_DB_PATH == C.PERSISTENT_ROOT / "data" / "v2_inputs.db"
    assert C.PAPER_STATE_PATH == C.PERSISTENT_ROOT / "paper_trading" / "state.json"
    assert C.PAPER_STATE_DIR == C.PERSISTENT_ROOT / "paper_trading"


def test_store_default_uses_configured_state_path(monkeypatch, tmp_path):
    target = tmp_path / "state.json"
    monkeypatch.setattr(C, "PAPER_STATE_PATH", target)
    p = store.save_state({"test": 1})
    assert p == target and target.exists()
    assert store.load_state() == {"test": 1}
