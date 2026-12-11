"""R360-DF-M1 sections of versions/stack.lock (E8, R360-DF-WP-003): checked from the lock alone.

REQ-INT-001: a lock that names the R360-DF-M1 Fabric participants pins each of them completely: the
two additive wire packages, the Fabric and TAC-COP revisions, and one section per composed service
with its revision and image ID. These checks need no workspace and no Docker.
"""

from __future__ import annotations

import copy
from typing import Any

from tools.stack_lock import EXTERNAL_IMAGES, FABRIC_SERVICES, locked_images, verify_df_m1

SHA = "a" * 40
IMAGE = "sha256:" + "b" * 64


def complete() -> dict[str, Any]:
    lock: dict[str, Any] = {
        "reasoning": {"revision": "c" * 40},
        "fabric": {"repo": "the-readiness-360", "revision": SHA},
        "taccop": {"repo": "the_debrief_timeline_tool", "revision": "d" * 40},
        "additive_contracts": {
            "source_version": "1.0.0-alpha.1",
            "source_sha256": "e" * 64,
            "catalog_version": "0.3.0-alpha.1",
            "catalog_sha256": "f" * 64,
        },
    }
    for name, (participant, tag) in FABRIC_SERVICES.items():
        lock[name] = {
            "participant": participant,
            "revision": lock[participant]["revision"],
            "image": tag,
            "image_id": IMAGE,
        }
    for name, tag in EXTERNAL_IMAGES.items():
        lock[name] = {"image": tag, "image_id": IMAGE}
    return lock


def test_a_complete_df_m1_lock_has_no_problems() -> None:
    assert verify_df_m1(complete(), None, check_images=False) == []


def test_every_fabric_service_section_is_required() -> None:
    for name in FABRIC_SERVICES:
        lock = complete()
        del lock[name]
        assert any(name in p for p in verify_df_m1(lock, None, check_images=False)), name


def test_a_service_must_carry_its_participants_revision_and_an_image_id() -> None:
    lock = complete()
    lock["fabric_catalog"]["revision"] = "0" * 40
    lock["taccop_web"]["image_id"] = "latest"
    problems = verify_df_m1(lock, None, check_images=False)
    assert any("fabric_catalog revision" in p for p in problems)
    assert any("taccop_web image_id" in p for p in problems)


def test_fabric_and_taccop_are_pinned_to_full_revisions() -> None:
    lock = copy.deepcopy(complete())
    lock["fabric"]["revision"] = "main"
    assert any("fabric must be pinned" in p for p in verify_df_m1(lock, None, check_images=False))


def test_every_composed_image_is_pinned() -> None:
    """WP3-010: broker, store and ui-probe images are pinned like the participants' builds."""
    for name in EXTERNAL_IMAGES:
        lock = complete()
        del lock[name]
        assert any(name in p for p in verify_df_m1(lock, None, check_images=False)), name
    pins = locked_images(complete())
    assert set(pins) == {tag for _, tag in FABRIC_SERVICES.values()} | set(EXTERNAL_IMAGES.values())
