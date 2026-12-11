"""versions/stack.lock: which revisions were proven together, and whether they agree.

REQ-INT-001 and REQ-INT-004. The lock is not decoration: two services that disagree about
the contract version can still exchange bytes and produce nonsense, so the gate refuses to
run a scenario until it has checked that every participant was built against the same
contract.

    python tools/stack_lock.py verify [--workspace ..] [--images]
    python tools/stack_lock.py update [--workspace ..]
    python tools/stack_lock.py write [--workspace ..]     # R360-DF-M1 candidate lock (E8)

`verify` runs in two modes, and says which one it used:

* with the sibling workspace present, it checks the pinned revisions against the
  checkouts and the contract pins against each repository's `contracts.lock`;
* without it, it checks the lock is internally consistent and complete, which is all that
  can honestly be checked from the file alone.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

# Repositories that participate in the M0 stack, and the two that join later. Sortie and
# the World-State Adapter are listed with their milestone rather than omitted, so the lock
# shows the whole intended stack instead of only the part that exists.
PARTICIPANTS = ("contracts", "rf_evidence", "reasoning", "integration")
# A repository cannot pin its own revision inside a file it contains: writing the pin
# changes the revision, which invalidates the pin it just wrote. The integration entry
# therefore records `self` -- the revision that proved this combination is the commit that
# carries this lock.
SELF_PINNED = "self"
# Real repository names, so the lock names something a person can actually clone.
DEFERRED = {
    "world_state_adapter": ("the-world-state-adapter", "M10"),
    "sortie": ("sortie", "M11"),
}

REPO_DIRS = {
    "contracts": "r360-contracts",
    "rf_evidence": "r360-rf-evidence",
    "reasoning": "r360-reasoning",
    "integration": "r360-integration",
    # R360-DF-M1 (E8, R360-DF-WP-003), additive: the data fabric and TAC-COP. Present in the lock
    # only once the R360-DF-M1 gate has passed and a human has committed its candidate lock.
    "fabric": "the-readiness-360",
    "taccop": "the_debrief_timeline_tool",
}

# R360-DF-M1: the two additive wire packages (pinned by their own version and digest, never inside
# the frozen tree) and one section per composed Fabric service, each with its revision and image ID.
ADDITIVE_LOCK = "additive/additive-contracts.lock"
FABRIC_ADDITIVE_COPY = "docs/architecture/data-fabric/proto/additive-contracts.lock"
ADDITIVE_PACKAGES = {"source": "r360.source.v1", "catalog": "r360.catalog.v1"}
FABRIC_SERVICES = {
    "fabric_capture": ("fabric", "r360-df-m1/fabric-capture:local"),
    "fabric_ingest": ("fabric", "r360-df-m1/fabric-ingest:local"),
    "fabric_catalog": ("fabric", "r360-df-m1/fabric-catalog:local"),
    "fabric_reasoning": ("reasoning", "r360-df-m1/reasoning:local"),
    "taccop_web": ("taccop", "r360-df-m1/taccop-web:local"),
}
# Every other image the R360-DF-M1 Compose project runs (WP3-010: the lock pins every composed
# image, not only the participants' builds). Third-party images pulled by tag.
EXTERNAL_IMAGES = {
    "broker_image": "eclipse-mosquitto:2.0.18",
    "store_image": "postgres:17.5",
    "ui_probe_image": "r360-df-m1/ui-probe:local",
}
# Paths an image is built from. A later commit (evidence, docs) leaves the pin valid only if none of
# these changed since the pinned revision; any source change needs a new gate run and a new lock.
FABRIC_SOURCE_PATHS = (
    "src",
    "docs/architecture/data-fabric/proto",
    "docs/architecture/data-fabric/schemas",
)

# Repositories that vendor the contracts and must therefore agree about them.
CONSUMERS = ("rf_evidence", "reasoning")


@dataclass
class Problem:
    text: str


def git_revision(path: Path) -> str:
    """The checked-out revision, or `unknown`.

    A repository with no commits yet prints the literal string `HEAD` and exits non-zero,
    which would otherwise be recorded as if it were a revision.
    """
    result = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return "unknown"
    return result.stdout.strip() or "unknown"


def read_toml(path: Path) -> dict[str, object]:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def verify(lock_path: Path, workspace: Path, check_images: bool = False) -> int:
    if not lock_path.exists():
        print(f"stack: FAIL {lock_path} is missing", file=sys.stderr)
        return 1
    lock = read_toml(lock_path)
    problems: list[str] = []

    # REQ-INT-001: every participant is pinned, and pinned to something real.
    for name in PARTICIPANTS:
        entry = lock.get(name)
        if not isinstance(entry, dict):
            problems.append(f"{name} is not pinned in the lock")
            continue
        revision = str(entry.get("revision", ""))
        if name == "integration":
            if revision != SELF_PINNED:
                problems.append(
                    f"integration must be recorded as {SELF_PINNED!r}; it is the commit "
                    f"carrying this lock, not something the lock can pin"
                )
            continue
        if not revision or revision == "UNPINNED":
            problems.append(f"{name} has no pinned revision")
        elif len(revision) != 40:
            problems.append(f"{name} revision {revision!r} is not a full git SHA")

    for name, (_repo, milestone) in DEFERRED.items():
        entry = lock.get(name)
        if not isinstance(entry, dict):
            problems.append(f"{name} is missing; it should be listed as deferred to {milestone}")

    # REQ-INT-004: every consumer pins the same contract version and the same proto tree.
    contracts = lock.get("contracts")
    if isinstance(contracts, dict):
        expected_version = str(contracts.get("contract_version", ""))
        expected_hash = str(contracts.get("proto_tree_sha256", ""))
        if not expected_version or not expected_hash:
            problems.append("the contracts entry must state contract_version and proto_tree_sha256")
        for name in CONSUMERS:
            entry = lock.get(name)
            if not isinstance(entry, dict):
                continue
            if str(entry.get("contract_version", "")) != expected_version:
                problems.append(
                    f"{name} pins contract {entry.get('contract_version')!r}, "
                    f"but the stack pins {expected_version!r}"
                )
            if str(entry.get("proto_tree_sha256", "")) != expected_hash:
                problems.append(f"{name} pins a different proto tree hash than the contracts entry")

    checked_workspace = workspace.exists() and (workspace / REPO_DIRS["contracts"]).exists()
    if checked_workspace:
        for name in PARTICIPANTS:
            if name == "integration":
                continue
            entry = lock.get(name)
            if not isinstance(entry, dict):
                continue
            repo = workspace / REPO_DIRS[name]
            if not repo.exists():
                problems.append(f"{repo} is missing from the workspace")
                continue
            actual = git_revision(repo)
            pinned = str(entry.get("revision", ""))
            if actual != pinned:
                problems.append(
                    f"{name} checkout is at {actual[:12]} but the lock pins {pinned[:12]}; "
                    f"run `make stack-lock` after deciding that this combination is proven"
                )
        # Each consumer's own contracts.lock is the authority on what it actually vendored.
        for name in CONSUMERS:
            consumer_lock = workspace / REPO_DIRS[name] / "contracts.lock"
            if not consumer_lock.exists():
                problems.append(f"{name} has no contracts.lock")
                continue
            vendored = read_toml(consumer_lock)
            entry = lock.get(name)
            if not isinstance(entry, dict):
                continue
            if vendored.get("proto_tree_sha256") != entry.get("proto_tree_sha256"):
                problems.append(
                    f"{name} vendored a different proto tree than versions/stack.lock records"
                )

    df_m1 = "fabric" in lock
    if df_m1:
        problems += verify_df_m1(lock, workspace if checked_workspace else None, check_images)

    for problem in problems:
        print(f"stack: FAIL {problem}", file=sys.stderr)
    if problems:
        return 1

    if df_m1:
        print(
            f"stack: R360-DF-M1 sections pinned: {', '.join(FABRIC_SERVICES)}"
            + (", image IDs present locally" if check_images else "")
        )
    mode = "against the sibling workspace" if checked_workspace else "from the lock alone"
    print(
        f"stack: {len(PARTICIPANTS)} repositories pinned and contract-compatible, verified {mode}"
    )
    return 0


def is_full_sha(value: object) -> bool:
    text = str(value)
    return len(text) == 40 and all(c in "0123456789abcdef" for c in text)


def image_id(tag: str) -> str:
    result = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", tag],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else "missing"


def additive_pins(workspace: Path) -> dict[str, dict[str, str]]:
    """The canonical additive pins, from r360-rf-contracts' additive lock."""
    lock = read_toml(workspace / REPO_DIRS["contracts"] / ADDITIVE_LOCK)
    packages = lock.get("packages", {})
    assert isinstance(packages, dict)
    return {
        key: {"version": str(packages[name]["version"]), "sha256": str(packages[name]["sha256"])}
        for key, name in ADDITIVE_PACKAGES.items()
    }


def source_revision(repo: Path) -> str:
    """The last commit that changed an image source path: the revision the Fabric images are
    built from and labelled with, so a later docs or evidence commit neither rebuilds nor relabels
    them."""
    result = subprocess.run(
        ["git", "-C", str(repo), "log", "-1", "--format=%H", "HEAD", "--", *FABRIC_SOURCE_PATHS],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else "unknown"


def source_equivalent(repo: Path, pinned: str) -> bool:
    """The checkout builds the same images as the pinned revision: it is the pinned commit, or a
    descendant whose image source paths are unchanged."""
    if git_revision(repo) == pinned:
        return True
    ancestor = (
        subprocess.run(
            ["git", "-C", str(repo), "merge-base", "--is-ancestor", pinned, "HEAD"],
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )
    same = (
        subprocess.run(
            ["git", "-C", str(repo), "diff", "--quiet", pinned, "HEAD", "--", *FABRIC_SOURCE_PATHS],
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )
    return ancestor and same


def locked_images(lock: dict[str, object]) -> dict[str, str]:
    """Image tag -> pinned image ID, over every R360-DF-M1 section that pins an image."""
    pins: dict[str, str] = {}
    for entry in lock.values():
        if isinstance(entry, dict) and "image" in entry and "image_id" in entry:
            pins[str(entry["image"])] = str(entry["image_id"])
    return pins


def verify_df_m1(lock: dict[str, object], workspace: Path | None, check_images: bool) -> list[str]:
    problems: list[str] = []
    for name in ("fabric", "taccop"):
        entry = lock.get(name)
        if not isinstance(entry, dict) or not is_full_sha(entry.get("revision")):
            problems.append(f"{name} must be pinned to a full git SHA in an R360-DF-M1 lock")
    additive = lock.get("additive_contracts")
    if not isinstance(additive, dict):
        problems.append("additive_contracts is missing from an R360-DF-M1 lock")
        additive = {}
    for name, (participant, tag) in FABRIC_SERVICES.items():
        entry = lock.get(name)
        if not isinstance(entry, dict):
            problems.append(f"{name} is missing from an R360-DF-M1 lock")
            continue
        participant_entry = lock.get(participant)
        if entry.get("participant") != participant or entry.get("image") != tag:
            problems.append(f"{name} must name participant {participant!r} and image {tag!r}")
        if isinstance(participant_entry, dict) and entry.get("revision") != participant_entry.get(
            "revision"
        ):
            problems.append(f"{name} revision differs from the {participant} entry")
        digest = str(entry.get("image_id", ""))
        if not (digest.startswith("sha256:") and len(digest) == 71):
            problems.append(f"{name} image_id {digest!r} is not a sha256 image ID")
        elif check_images and image_id(tag) != digest:
            problems.append(f"{name}: local image {tag} is {image_id(tag)}, the lock pins {digest}")
    for name, tag in EXTERNAL_IMAGES.items():
        entry = lock.get(name)
        if not isinstance(entry, dict) or entry.get("image") != tag:
            problems.append(f"{name} must pin image {tag!r} in an R360-DF-M1 lock")
            continue
        digest = str(entry.get("image_id", ""))
        if not (digest.startswith("sha256:") and len(digest) == 71):
            problems.append(f"{name} image_id {digest!r} is not a sha256 image ID")
        elif check_images and image_id(tag) != digest:
            problems.append(f"{name}: local image {tag} is {image_id(tag)}, the lock pins {digest}")
    if workspace is None:
        return problems
    for name in ("fabric", "taccop"):
        entry = lock.get(name)
        repo = workspace / REPO_DIRS[name]
        if not isinstance(entry, dict) or not repo.exists():
            problems.append(f"{repo} is missing from the workspace")
            continue
        pinned = str(entry.get("revision"))
        ok = source_equivalent(repo, pinned) if name == "fabric" else git_revision(repo) == pinned
        if not ok:
            problems.append(
                f"{name} checkout {git_revision(repo)[:12]} does not build what the lock pins "
                f"({pinned[:12]}); rerun the R360-DF-M1 gate"
            )
    try:
        canonical = additive_pins(workspace)
    except (OSError, KeyError, AssertionError, tomllib.TOMLDecodeError) as exc:
        return [*problems, f"r360-contracts {ADDITIVE_LOCK} unreadable: {exc}"]
    for key, pin in canonical.items():
        for field in ("version", "sha256"):
            if str(additive.get(f"{key}_{field}")) != pin[field]:
                problems.append(
                    f"additive_contracts {key}_{field} differs from r360-contracts {ADDITIVE_LOCK}"
                )
    fabric_copy = read_toml(workspace / REPO_DIRS["fabric"] / FABRIC_ADDITIVE_COPY)
    fabric_packages = fabric_copy.get("packages", {})
    assert isinstance(fabric_packages, dict)
    for key, name in ADDITIVE_PACKAGES.items():
        vendored = fabric_packages.get(name, {})
        if (
            vendored.get("version") != canonical[key]["version"]
            or vendored.get("sha256") != canonical[key]["sha256"]
        ):
            problems.append(f"the-readiness-360 vendored {name} differs from r360-contracts")
    reasoning_copy = read_toml(workspace / REPO_DIRS["reasoning"] / "contracts-additive.lock")
    if (
        reasoning_copy.get("source_version") != canonical["source"]["version"]
        or reasoning_copy.get("source_proto_sha256") != canonical["source"]["sha256"]
    ):
        problems.append(
            "r360-reasoning contracts-additive.lock differs from r360-contracts r360.source.v1"
        )
    return problems


def write(lock_path: Path, workspace: Path) -> int:
    """The R360-DF-M1 candidate lock: `update`'s sections, then the additive pins and the Fabric
    services.

    Run by the R360-DF-M1 gate only after a full pass; a human commits the result.
    """
    status = update(lock_path, workspace)
    if status:
        return status
    pins = additive_pins(workspace)
    revisions = {
        name: git_revision(workspace / REPO_DIRS[name]) for name in ("taccop", "reasoning")
    }
    revisions["fabric"] = source_revision(workspace / REPO_DIRS["fabric"])
    lines = [
        "",
        "# R360-DF-M1 (E8): written by `tools/stack_lock.py write` after a full R360-DF-M1 gate",
        "# pass.",
        "[additive_contracts]",
        f'repo = "{REPO_DIRS["contracts"]}"',
        f'lock = "{ADDITIVE_LOCK}"',
        *[
            f'{key}_{field} = "{pins[key][field]}"'
            for key in ADDITIVE_PACKAGES
            for field in ("version", "sha256")
        ],
        "",
    ]
    for name in ("fabric", "taccop"):
        lines += [f"[{name}]", f'repo = "{REPO_DIRS[name]}"', f'revision = "{revisions[name]}"', ""]
    for name, (participant, tag) in FABRIC_SERVICES.items():
        lines += [
            f"[{name}]",
            f'participant = "{participant}"',
            f'revision = "{revisions[participant]}"',
            f'image = "{tag}"',
            f'image_id = "{image_id(tag)}"',
            "",
        ]
    for name, tag in EXTERNAL_IMAGES.items():
        lines += [f"[{name}]", f'image = "{tag}"', f'image_id = "{image_id(tag)}"', ""]
    with lock_path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write("\n".join(lines))
    print(f"stack: appended R360-DF-M1 sections to {lock_path}")
    return verify(lock_path, workspace, check_images=True)


def update(lock_path: Path, workspace: Path) -> int:
    contracts_dir = workspace / REPO_DIRS["contracts"]
    if not contracts_dir.exists():
        print(f"stack: FAIL {contracts_dir} does not exist", file=sys.stderr)
        return 1

    consumer_lock = read_toml(workspace / REPO_DIRS["rf_evidence"] / "contracts.lock")
    contract_version = str(consumer_lock["contract_version"])
    contract_tag = str(consumer_lock["contract_tag"])
    proto_hash = str(consumer_lock["proto_tree_sha256"])

    lines = [
        "# Which revisions were proven to work together.",
        "#",
        "# Written by tools/stack_lock.py. A change here is a claim that this combination",
        "# passed the integration gate; make it deliberately.",
        "format_version = 1",
        "",
        "[contracts]",
        f'repo = "{REPO_DIRS["contracts"]}"',
        f'revision = "{git_revision(contracts_dir)}"',
        f'contract_version = "{contract_version}"',
        f'contract_tag = "{contract_tag}"',
        f'proto_tree_sha256 = "{proto_hash}"',
        "",
    ]
    for name in ("rf_evidence", "reasoning"):
        repo = workspace / REPO_DIRS[name]
        vendored = read_toml(repo / "contracts.lock")
        lines += [
            f"[{name}]",
            f'repo = "{REPO_DIRS[name]}"',
            f'revision = "{git_revision(repo)}"',
            f'service_version = "{(repo / "VERSION").read_text(encoding="utf-8").strip()}"',
            f'contract_version = "{vendored["contract_version"]}"',
            f'proto_tree_sha256 = "{vendored["proto_tree_sha256"]}"',
            "",
        ]
    lines += [
        "[integration]",
        f'repo = "{REPO_DIRS["integration"]}"',
        "# The commit that carries this file. See SELF_PINNED in tools/stack_lock.py.",
        f'revision = "{SELF_PINNED}"',
        "",
    ]
    for name, (repo_name, milestone) in DEFERRED.items():
        lines += [
            f"[{name}]",
            f'repo = "{repo_name}"',
            f'revision = "DEFERRED_UNTIL_{milestone}"',
            "",
        ]

    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text("\n".join(lines), encoding="utf-8", newline="\n")
    print(f"stack: wrote {lock_path} for contract {contract_version}")
    return 0


def main() -> int:
    # Shared options are attached to both the top level and each subcommand, so that
    # `verify --workspace X` and `--workspace X verify` both work. The defaults are
    # SUPPRESS rather than real values: an argparse subparser writes its defaults over
    # whatever the top level already parsed, so a real default here would silently
    # discard an option given before the subcommand.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--lock", type=Path, default=argparse.SUPPRESS)
    common.add_argument("--workspace", type=Path, default=argparse.SUPPRESS)

    parser = argparse.ArgumentParser(description=__doc__, parents=[common])
    sub = parser.add_subparsers(dest="command", required=True)
    verify_parser = sub.add_parser("verify", parents=[common])
    verify_parser.add_argument(
        "--images",
        action="store_true",
        help="also check each R360-DF-M1 image ID against the local Docker images",
    )
    sub.add_parser("update", parents=[common])
    sub.add_parser("write", parents=[common])
    args = parser.parse_args()

    lock_path: Path = getattr(args, "lock", Path("versions/stack.lock"))
    workspace: Path = getattr(args, "workspace", Path(".."))

    if args.command == "verify":
        return verify(lock_path, workspace, check_images=args.images)
    if args.command == "write":
        return write(lock_path, workspace)
    return update(lock_path, workspace)


if __name__ == "__main__":
    raise SystemExit(main())
