"""Tests for the suite-wide block on launching the real agy CLI."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile

import pytest

from conftest import is_real_agy_command


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["agy", "models"], True),
        ("agy models", True),
        (["agy.cmd"], True),
        ([r"C:\Program Files\Antigravity\bin\agy.exe", "models"], True),
        (r'"C:\Program Files\x\agy.exe" models', True),
        (os.path.join(tempfile.gettempdir(), "fake-agy", "agy.cmd"), False),
        ([os.path.join(tempfile.gettempdir(), "fake-agy", "agy.cmd"), "models"], False),
        (["python", "-c", "1"], False),
        ([], False),
    ],
)
def test_is_real_agy_command(args, expected: bool) -> None:
    assert is_real_agy_command(args) is expected


def test_real_agy_subprocess_is_blocked() -> None:
    with pytest.raises(FileNotFoundError, match="the real agy is blocked in tests"):
        subprocess.run(["agy", "models"], check=False)


def test_non_agy_subprocess_still_works() -> None:
    result = subprocess.run([sys.executable, "-c", "print(1)"], capture_output=True)
    assert result.returncode == 0
    assert result.stdout.strip() == b"1"
