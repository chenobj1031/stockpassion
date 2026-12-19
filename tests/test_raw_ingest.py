"""P0-1：脚本入口只接受 raw（不再提供 --adjust forward）。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("script", ["stage0_ingest.py", "run_pilot.py"])
def test_scripts_reject_adjust_argument(script):
    """旧脚本接受 --adjust forward；改后 argparse 直接拒绝（退出码 2，不联网）。"""
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / script), "--adjust", "forward"],
        cwd=ROOT, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 2
    assert "--adjust" in result.stderr


@pytest.mark.parametrize("script", ["stage0_ingest.py", "run_pilot.py"])
def test_scripts_help_has_no_adjust_option(script):
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / script), "--help"],
        cwd=ROOT, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0
    assert "--adjust" not in result.stdout
