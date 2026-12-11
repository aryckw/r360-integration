"""R360-DF-M1 teardown is unconditional (E8; WP3-011).

`docker compose down -v` is attempted even when the lock cannot be read or image evidence cannot be
collected, and the image-evidence failure stays recorded. Docker is substituted (no daemon)."""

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


def test_build_launch_failure_is_recorded_and_torn_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WP3-013: a build that cannot be launched yields a failed compose_up record, a teardown record
    and a final `down` attempt."""
    calls: list[tuple[str, ...]] = []
    ok = fake_dc(calls)

    def dc(*args: str, **kw: Any) -> subprocess.CompletedProcess[bytes]:
        if args[:1] == ("build",):
            calls.append(args)
            raise FileNotFoundError("docker")
        return ok(*args, **kw)

    monkeypatch.setattr(gate, "dc", dc)
    monkeypatch.setattr(gate, "out", tmp_path)
    monkeypatch.setattr(gate, "RUN_IMAGES", [])
    monkeypatch.setattr(gate, "project_images", lambda: {})
    lock = tmp_path / "stack.lock"
    lock.write_text("", encoding="utf-8")
    monkeypatch.setattr(gate, "LOCK", lock)
    g = gate.Gate(None, dev_skip_regression=True)
    assert g.execute() == "compose_up"
    stages = [r["stage"] for r in g.records]
    assert stages == ["compose_up", "teardown"]
    assert g.records[0]["result"] == "fail"
    assert g.records[-1]["run_failure_stage"] == "compose_up"
    assert calls[-1] == ("down", "-v", "--remove-orphans")


def test_failed_clean_slate_down_stops_at_compose_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WP3-014: a nonzero initial `down -v` (volumes not removed) fails compose_up before any build;
    the run is still recorded and torn down."""
    calls: list[tuple[str, ...]] = []
    first = [True]

    def dc(*args: str, **_: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(args)
        rc = 1 if args[:1] == ("down",) and first[0] else 0
        if args[:1] == ("down",):
            first[0] = False
        return subprocess.CompletedProcess(list(args), rc, b"", b"volume in use")

    monkeypatch.setattr(gate, "dc", dc)
    monkeypatch.setattr(gate, "out", tmp_path)
    monkeypatch.setattr(gate, "RUN_IMAGES", [])
    monkeypatch.setattr(gate, "project_images", lambda: {})
    lock = tmp_path / "stack.lock"
    lock.write_text("", encoding="utf-8")
    monkeypatch.setattr(gate, "LOCK", lock)
    g = gate.Gate(None, dev_skip_regression=True)
    assert g.execute() == "compose_up"
    assert not any(c[:1] == ("build",) for c in calls)
    assert [r["stage"] for r in g.records] == ["compose_up", "teardown"]
    assert g.details["compose_up"]["clean_slate"]["passed"] is False
    assert calls[-1] == ("down", "-v", "--remove-orphans")
