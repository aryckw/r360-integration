"""R360-DF-M1 teardown is unconditional (E8; WP3-011).

`docker compose down -v` is attempted even when the lock cannot be read or image evidence cannot be
collected, and the image-evidence failure stays recorded. Docker is substituted; no daemon needed."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from tools import r360_df_m1_gate as gate


def fake_dc(calls: list[tuple[str, ...]]) -> Any:
    def dc(*args: str, **_: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(args)
        return subprocess.CompletedProcess(list(args), 0, b"", b"")

    return dc


@pytest.mark.parametrize("breakage", ["malformed_lock", "inspect_raises"])
def test_down_is_attempted_and_failure_kept(
    breakage: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(gate, "dc", fake_dc(calls))
    monkeypatch.setattr(gate, "out", tmp_path)
    monkeypatch.setattr(gate, "RUN_IMAGES", [])
    lock = tmp_path / "stack.lock"
    if breakage == "malformed_lock":
        lock.write_text("this is [not toml", encoding="utf-8")
        monkeypatch.setattr(gate, "project_images", lambda: {})
    else:
        lock.write_text("", encoding="utf-8")

        def boom() -> dict[str, dict[str, str]]:
            raise RuntimeError("docker inspect failed")

        monkeypatch.setattr(gate, "project_images", boom)
    monkeypatch.setattr(gate, "LOCK", lock)
    g = gate.Gate(None, dev_skip_regression=True)
    result = dict((n, p) for n, p, _ in g.teardown())
    assert ("down", "-v", "--remove-orphans") in calls
    assert result == {"all_images_pinned": False, "down": True}
