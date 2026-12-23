"""模拟盘账本 JSON 持久化（默认 data/paper_trading/，不入库）。

只写模拟账本/报告，不写生产库、不写真实库。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from . import config as C
from .common import to_jsonable


def save_state(state: dict[str, Any], path: Path | str | None = None) -> Path:
    target = Path(path) if path else C.repo_root() / C.STATE_DIR_DEFAULT / "state.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(to_jsonable(state), ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    os.replace(tmp, target)
    return target


def load_state(path: Path | str | None = None) -> dict[str, Any]:
    target = Path(path) if path else C.repo_root() / C.STATE_DIR_DEFAULT / "state.json"
    if not target.exists():
        return {}
    return json.loads(target.read_text(encoding="utf-8"))
