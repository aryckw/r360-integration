"""R360-DF-M1 integration gate (E8, R360-DF-WP-003): the data-fabric mission evidence thread on one
host.

    .\\gate.ps1 r360-df-m1                                   # full gate (host; needs Docker)
    python tools/r360_df_m1_gate.py [--induce STAGE] [--out DIR]
    python tools/r360_df_m1_gate.py validate DIR    # gate-record-v1 check (gate image: jsonschema)

R360-DF-M1 is the reduced first increment of M11 (docs/E2E-TEST-PLAN.md), not the RF programme's
M1. The stages, their named assertions and the expected files are the-readiness-360 fabric-edges.md
E8; every stage writes one gate-record-v1 record. The first failing stage stops the run; teardown
always runs, and its record carries the run outcome (run_failure_stage). The exit code is 0 iff
that is `none`.

Runs on the host because the gate stops services and removes a volume (G7). Compose project
compose/r360-df-m1.yml; services are built from the workspace checkouts that versions/stack.lock
pins and must be the image IDs it records (`stack_lock.py verify --images`). Only after a full pass
does the gate write a candidate lock (out dir, `stack.lock.candidate`); a human commits it.

``--induce`` (criterion 3.20) breaks one stage on purpose and expects the run to fail there:
capture_verify (fixture A's artifact corrupted in the capture root), ingest (broker stopped),
persist (fixture B's stored rows deleted), query (query service stopped).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1])
)  # run as a script: make `tools` importable
from tools.stack_lock import locked_images, source_revision  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = ROOT.parent
FABRIC = WORKSPACE / "the-readiness-360"
EXPECTED = ROOT / "expected" / "r360-df-m1"
SNIPPETS = ROOT / "compose" / "r360-df-m1-snippets"
LOCK = ROOT / "versions" / "stack.lock"
PROJECT_FILE = ROOT / "compose" / "r360-df-m1.yml"
M0_M5_FILE = ROOT / "compose" / "docker-compose.yml"
MILESTONE = "R360-DF-M1"
STAGES = (
    "compose_up",
    "ready",
    "capture_verify",
    "ingest",
    "persist",
    "query",
    "ui",
    "recover",
    "teardown",
)
INDUCIBLE = ("capture_verify", "ingest", "persist", "query")
SERVICES = ("mqtt", "postgres", "reasoning", "catalog", "web", "capture-live", "rf-watch")
HEALTHY = ("mqtt", "postgres", "reasoning", "catalog", "web", "capture-live")
FIXTURES = {"cap-dfm1-a": "sess-dfm1-a", "cap-dfm1-b": "sess-dfm1-b"}
REPLAY_HOST = "172.31.250.30"
LIVE_ENDPOINT = "172.31.250.40:40020"

out: Path = ROOT / "out" / "r360-df-m1"
steps: list[dict[str, Any]] = []


# ------------------------------------------------------------------------------------------ helpers
def now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def run(
    cmd: list[str], *, timeout: float = 600, inp: bytes | None = None
) -> subprocess.CompletedProcess[bytes]:
    started = time.monotonic()
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=timeout, cwd=str(ROOT), input=inp)
    except subprocess.TimeoutExpired as exc:
        result = subprocess.CompletedProcess(
            cmd, 124, exc.stdout or b"", (exc.stderr or b"") + b"\ntimeout"
        )
    steps.append(
        {
            "cmd": " ".join(cmd[4:] if cmd[:2] == ["docker", "compose"] else cmd)[:300],
            "exit": result.returncode,
            "s": round(time.monotonic() - started, 2),
        }
    )
    return result


# Every one-shot `docker compose run` container the gate starts: service, image tag and image ID,
# read from the container before it is removed (WP3-010; checked against the lock in teardown).
RUN_IMAGES: list[dict[str, str]] = []


def dc(*args: str, **kw: Any) -> subprocess.CompletedProcess[bytes]:
    base = ["docker", "compose", "-f", str(PROJECT_FILE), "--profile", "tools"]
    if not args or args[0] != "run":
        return run([*base, *args], **kw)
    # A named container instead of --rm, so its image can be read after it exits; then removed.
    name = f"r360-df-m1-oneshot-{uuid.uuid4().hex[:12]}"
    result = run([*base, "run", "--name", name, *[a for a in args[1:] if a != "--rm"]], **kw)
    fmt = '{{index .Config.Labels "com.docker.compose.service"}}|{{.Config.Image}}|{{.Image}}'
    seen = run(["docker", "inspect", "--format", fmt, name]).stdout.decode().strip()
    service, tag, image = (seen.split("|") + ["", "", ""])[:3]
    RUN_IMAGES.append({"container": name, "service": service, "image": tag, "image_id": image})
    run(["docker", "rm", "-f", name])
    return result


def project_images() -> dict[str, dict[str, str]]:
    """Every container of the project now: name -> service, image tag, running image ID."""
    ids = run(["docker", "ps", "-aq", "--filter", "label=com.docker.compose.project=r360-df-m1"])
    out: dict[str, dict[str, str]] = {}
    fmt = (
        '{{.Name}}|{{index .Config.Labels "com.docker.compose.service"}}'
        "|{{.Config.Image}}|{{.Image}}"
    )
    for cid in ids.stdout.decode().split():
        seen = run(["docker", "inspect", "--format", fmt, cid]).stdout.decode().strip()
        name, service, tag, image = (seen.split("|") + ["", "", "", ""])[:4]
        out[name.lstrip("/")] = {"service": service, "image": tag, "image_id": image}
    return out


def save(name: str, data: Any) -> None:
    path = out / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        path.write_bytes(data)
    elif isinstance(data, str):
        path.write_text(data, encoding="utf-8", newline="\n")
    else:
        path.write_text(
            json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n"
        )


def last_json(text: bytes | str) -> dict[str, Any]:
    raw = text.decode("utf-8", "replace") if isinstance(text, bytes) else text
    lines = [ln for ln in raw.strip().splitlines() if ln.startswith("{")]
    try:
        doc = json.loads(lines[-1]) if lines else {}
    except json.JSONDecodeError:
        return {}
    return doc if isinstance(doc, dict) else {}


def expected(name: str) -> dict[str, Any]:
    doc: dict[str, Any] = json.loads((EXPECTED / name).read_text(encoding="utf-8"))
    return doc


def container(service: str) -> str:
    return (
        dc("ps", "-aq", service).stdout.decode().strip().splitlines()[0]
        if dc("ps", "-aq", service).stdout.strip()
        else ""
    )


def health(service: str) -> str:
    cid = container(service)
    if not cid:
        return "absent"
    return (
        run(
            [
                "docker",
                "inspect",
                "--format",
                "{{if .State.Health}}{{.State.Health.Status}}{{else}}" "{{.State.Status}}{{end}}",
                cid,
            ]
        )
        .stdout.decode()
        .strip()
    )


def wait_healthy(services: tuple[str, ...] | list[str], timeout: float) -> dict[str, str]:
    deadline = time.monotonic() + timeout
    status = {s: "unknown" for s in services}
    while time.monotonic() < deadline:
        status = {s: health(s) for s in services}
        if all(v == "healthy" for v in status.values()):
            break
        time.sleep(1)
    return status


def wait_log(service: str, needle: str, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if needle in dc("logs", "--no-color", service).stdout.decode("utf-8", "replace"):
            return True
        time.sleep(0.5)
    return False


def sql(query: str) -> str:
    return (
        dc(
            "exec",
            "-T",
            "postgres",
            "psql",
            "-U",
            "r360",
            "-d",
            "r360",
            "-At",
            "-F",
            "|",
            "-c",
            query,
        )
        .stdout.decode()
        .strip()
    )


def py_in(service: str, code: str, *args: str, timeout: float = 300) -> dict[str, Any]:
    """Run a Python snippet in a one-shot tools container; returns its last JSON line."""
    result = dc(
        "run", "--rm", "-T", "--entrypoint", "python", service, "-c", code, *args, timeout=timeout
    )
    doc = last_json(result.stdout)
    if not doc:
        doc = {"error": result.stderr.decode("utf-8", "replace")[-2000:], "exit": result.returncode}
    return doc


Assertion = tuple[str, bool, Any]


# ----------------------------------------------------------------------------------- ingest helpers
def ingest_artifact(capture_id: str, label: str) -> dict[str, Any]:
    result = dc(
        "run",
        "--rm",
        "-T",
        "ingest",
        "artifact",
        capture_id,
        "--session-id",
        FIXTURES[capture_id],
        timeout=300,
    )
    doc = last_json(result.stdout)
    save(f"ingest/{label}.json", doc or {"exit": result.returncode})
    save(f"ingest/{label}.log", result.stderr.decode("utf-8", "replace"))
    return doc


def replay_ingest(label: str, mode: str, port: int) -> tuple[dict[str, Any], dict[str, Any]]:
    """E3 strict sequence: replay-mode ingest listening first, then the replay controller, same
    attempt ID.
    """
    attempt_id = f"rpl-{uuid.uuid4().hex}"
    os.environ.update(
        R360_DF_REPLAY_ATTEMPT_ID=attempt_id,
        R360_DF_REPLAY_PORT=str(port),
        R360_DF_REPLAY_MODE=mode,
    )
    dc("rm", "-f", "-s", "ingest-replay")
    dc("up", "-d", "--no-deps", "ingest-replay")
    if not wait_log("ingest-replay", "ingest.started", 30):
        return {}, {"error": "ingest-replay never listened"}
    replay = dc(
        "run",
        "--rm",
        "-T",
        "replay-controller",
        "replay",
        "cap-dfm1-a",
        "--mode",
        mode,
        "--endpoint",
        f"{REPLAY_HOST}:{port}",
        "--attempt-id",
        attempt_id,
        timeout=300,
    )
    outcome = last_json(replay.stdout)
    cid = container("ingest-replay")
    run(["docker", "wait", cid], timeout=200)
    logs = run(["docker", "logs", cid])
    report = last_json(logs.stdout)
    save(f"ingest/replay-outcome-{label}.json", outcome)
    save(f"ingest/{label}.json", report)
    save(f"ingest/{label}.log", logs.stderr.decode("utf-8", "replace"))
    return outcome, report


def receipts_ok(report: dict[str, Any]) -> bool:
    return (
        report.get("state") == "complete"
        and report.get("store_capture_stored") is True
        and report.get("store_receipts") == report.get("published")
        and report.get("store_rejected") == 0
    )


def per_capture_rows() -> dict[str, dict[str, int]]:
    rows = {}
    for cid in FIXTURES:
        line = sql(
            f"SELECT count(*), count(DISTINCT source_evidence_id) FROM source_evidence "
            f"WHERE capture_id = '{cid}'"
        )
        total, distinct = (int(x) for x in line.split("|")) if "|" in line else (-1, -1)
        rows[cid] = {"rows": total, "distinct": distinct}
    return rows


QUERY = (SNIPPETS / "query.py").read_text(encoding="utf-8")


def query_cases() -> tuple[dict[str, Any], dict[str, Any]]:
    spec = expected("query.json")
    cases = [{"name": c["name"], "route": c["route"]} for c in spec["cases"]]
    result = dc("exec", "-T", "catalog", "python", "-c", QUERY, json.dumps(cases), timeout=120)
    got = last_json(result.stdout) or {"error": result.stderr.decode("utf-8", "replace")[-1500:]}
    return spec, got


def body_equal(want: dict[str, Any], have: Any) -> bool:
    if not isinstance(have, dict):
        return False
    have = {k: v for k, v in have.items() if k != "generated_utc"}
    want = dict(want)
    if (want.get("page_token") is None) != (have.get("page_token") is None):
        return False
    have["page_token"] = want["page_token"] = None
    return have == want


def bodies_assertions(spec: dict[str, Any], got: dict[str, Any]) -> list[Assertion]:
    diffs = {
        c["name"]: {"want_status": c["status"], "got": got.get(c["name"])}
        for c in spec["cases"]
        if not (
            isinstance(got.get(c["name"]), dict)
            and got[c["name"]].get("status") == c["status"]
            and body_equal(c["body"], got[c["name"]].get("body"))
        )
    }
    return [("bodies", not diffs, diffs)]


# ------------------------------------------------------------------------------------------- stages
class Gate:
    def __init__(self, induce: str | None, dev_skip_regression: bool) -> None:
        self.induce = induce
        self.dev_skip_regression = dev_skip_regression
        self.lock_sha = hashlib.sha256(LOCK.read_bytes()).hexdigest() if LOCK.exists() else "0" * 64
        self.records: list[dict[str, Any]] = []
        self.reports: dict[str, dict[str, Any]] = {}
        self.details: dict[str, Any] = {}

    # compose_up ----------------------------------------------------------------------------------
    def compose_up(self) -> list[Assertion]:
        a: list[Assertion] = []
        verify = run(
            [
                sys.executable,
                "tools/stack_lock.py",
                "verify",
                "--workspace",
                str(WORKSPACE),
                "--images",
            ]
        )
        save("compose_up/stack-lock-verify.txt", (verify.stdout + verify.stderr).decode())
        a.append(("stack_lock_verified", verify.returncode == 0, verify.stderr.decode()[-1500:]))
        if self.dev_skip_regression:
            a.append(("m0_m5_regression_dev_skipped", True, "DEV RUN: not evidence"))
        else:
            env_sha = (
                run(["git", "-C", str(WORKSPACE / "r360-rf-evidence"), "rev-parse", "HEAD"])
                .stdout.decode()
                .strip()
            )
            os.environ["R360_RF_GIT_SHA"] = env_sha
            m05 = ["docker", "compose", "-f", str(M0_M5_FILE)]
            build = run([*m05, "build"], timeout=3600)
            regression = run([*m05, "run", "--rm", "gate"], timeout=3600)
            down = run([*m05, "down", "-v", "--remove-orphans"], timeout=600)
            save(
                "compose_up/m0-m5-gate.log",
                (regression.stdout + regression.stderr).decode("utf-8", "replace"),
            )
            a.append(
                (
                    "m0_m5_regression",
                    build.returncode == 0
                    and regression.returncode == 0
                    and b"GATE PASSED" in regression.stdout + regression.stderr
                    and down.returncode == 0,
                    {
                        "build": build.returncode,
                        "gate": regression.returncode,
                        "down": down.returncode,
                    },
                )
            )
        if not all(x[1] for x in a):
            return a
        started = time.monotonic()
        seed = dc("run", "--rm", "-T", "seed")
        up = dc("up", "-d", *SERVICES, timeout=300)
        created = {s: bool(container(s)) for s in SERVICES}
        elapsed = time.monotonic() - started
        save("compose_up/seed.txt", seed.stdout.decode())
        a.append(
            (
                "created",
                seed.returncode == 0
                and up.returncode == 0
                and all(created.values())
                and elapsed <= 120,
                {
                    "seconds": round(elapsed, 1),
                    "created": created,
                    "up": up.stderr.decode()[-1500:],
                },
            )
        )
        # images_pinned (WP3-010): every container `up` started runs its locked image ID, and every
        # image tag the project file names (one-shot services too) is pinned, present with that ID.
        pins = locked_images(_toml(LOCK))
        running = project_images()
        config = json.loads(dc("config", "--format", "json").stdout or b"{}")
        tags = sorted({str(svc.get("image", "")) for svc in config.get("services", {}).values()})
        local = {
            tag: run(["docker", "image", "inspect", "--format", "{{.Id}}", tag])
            .stdout.decode()
            .strip()
            for tag in tags
        }
        images = {
            "running": running,
            "configured": {t: {"local": local[t], "locked": pins.get(t)} for t in tags},
        }
        save("compose_up/images.json", images)
        a.append(
            (
                "images_pinned",
                bool(running)
                and all(
                    v["image_id"] and v["image_id"] == pins.get(v["image"])
                    for v in running.values()
                )
                and bool(tags)
                and all(local[t] and local[t] == pins.get(t) for t in tags),
                images,
            )
        )
        return a

    # ready ---------------------------------------------------------------------------------------
    def ready(self) -> list[Assertion]:
        started = time.monotonic()
        status = wait_healthy(HEALTHY, 120)
        a: list[Assertion] = [
            (
                "healthy",
                all(v == "healthy" for v in status.values()),
                {"status": status, "seconds": round(time.monotonic() - started, 1)},
            )
        ]
        if not a[0][1]:
            return a
        dc("stop", "postgres")
        t0 = time.monotonic()
        withheld = dc(
            "run",
            "--rm",
            "-T",
            "ingest",
            "artifact",
            "cap-dfm1-b",
            "--session-id",
            "sess-dfm1-b",
            timeout=120,
        )
        took = time.monotonic() - t0
        report = last_json(withheld.stdout)
        save(
            "ready/fail-fast.json",
            {
                "exit": withheld.returncode,
                "seconds": round(took, 2),
                "report": report,
                "log_tail": withheld.stderr.decode("utf-8", "replace")[-3000:],
            },
        )
        dc("start", "postgres")
        wait_healthy(["postgres"], 60)
        # Reasoning does not reconnect to a restarted Postgres (its healthcheck is a TCP probe and
        # stays green), so both store clients are restarted, as an operator restoring the store
        # would.
        dc("restart", "reasoning", "catalog")
        back = wait_healthy(["postgres", "reasoning", "catalog"], 120)
        a.append(
            (
                "fail_fast",
                withheld.returncode != 0
                and took <= 30
                and report.get("error_code") not in (None, "none")
                and report.get("published") == 0,
                {
                    "exit": withheld.returncode,
                    "seconds": round(took, 2),
                    "error_code": report.get("error_code"),
                },
            )
        )
        a.append(("healthy_after_fail_fast", all(v == "healthy" for v in back.values()), back))
        return a

    # capture_verify ------------------------------------------------------------------------------
    def capture_verify(self) -> list[Assertion]:
        want = expected("capture_verify.json")
        if self.induce == "capture_verify":
            # Corrupt fixture A in the capture root (a copy; the fixture of record is untouched).
            run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "-v",
                    "r360-df-m1_captures:/c",
                    "--entrypoint",
                    "python",
                    "r360-df-m1/fabric-capture:local",
                    "-c",
                    "p='/c/cap-dfm1-a.artifact';b=bytearray(open(p,'rb').read());"
                    "b[20]^=0xFF;open(p,'wb').write(b)",
                ]
            )
        doc = py_in("replay-controller", VERIFY, json.dumps(want))
        save("capture_verify/verify.json", doc)
        a: list[Assertion] = []
        fixtures = doc.get("fixtures", {})
        a.append(
            (
                "fixtures_verify",
                all(
                    fixtures.get(c, {}).get("outcome") == want["fixtures"][c]
                    and fixtures.get(c, {}).get("consumer_accepts") is True
                    for c in FIXTURES
                ),
                fixtures,
            )
        )
        for name in ("mutated_byte", "truncated"):
            got = doc.get(name, {})
            a.append(
                (
                    name,
                    (got.get("outcome"), got.get("error_code"))
                    == (want[name]["outcome"], want[name]["error_code"]),
                    got,
                )
            )
        # Criterion 3.17 / #71: the replay controller delivers fixture A over UDP to the composed
        # capture endpoint on the isolated replay network; the finalized capture holds the same
        # frames.
        attempt = f"rpl-{uuid.uuid4().hex}"
        sent = dc(
            "run",
            "--rm",
            "-T",
            "replay-controller",
            "replay",
            "cap-dfm1-a",
            "--mode",
            "paced",
            "--endpoint",
            LIVE_ENDPOINT,
            "--attempt-id",
            attempt,
            timeout=300,
        )
        outcome = last_json(sent.stdout)
        time.sleep(1)
        dc(
            "exec",
            "-T",
            "capture-live",
            "python",
            "-m",
            "fabric_capture",
            "capture",
            "stop",
            "cap-dfm1-live",
        )
        cid = container("capture-live")
        code = run(["docker", "wait", cid], timeout=60).stdout.decode().strip()
        live = run(
            [
                "docker",
                "run",
                "--rm",
                "-v",
                "r360-df-m1_live:/live:ro",
                "-v",
                "r360-df-m1_captures:/c:ro",
                "--entrypoint",
                "python",
                "r360-df-m1/fabric-capture:local",
                "-c",
                SOURCE_DELIVERY,
            ]
        )
        delivery = last_json(live.stdout) or {"error": live.stderr.decode()[-1500:]}
        delivery.update(replay_outcome=outcome, capture_exit=code)
        save("capture_verify/source-delivery.json", delivery)
        sd = want["source_delivery"]
        a.append(
            (
                "source_delivery",
                outcome.get("outcome") == "ok"
                and outcome.get("replay_attempt_id") == attempt
                and code == "0"
                and delivery.get("records") == sd["records"]
                and delivery.get("frames_equal") is True
                and delivery.get("session_id") == "sess-dfm1-live"
                and delivery.get("verify") == "ok",
                delivery,
            )
        )
        return a

    # ingest --------------------------------------------------------------------------------------
    def ingest(self) -> list[Assertion]:
        want = expected("ingest.json")
        a: list[Assertion] = []
        net = json.loads(run(["docker", "network", "inspect", "fabric-replay"]).stdout or b"[{}]")[
            0
        ]
        a.append(
            ("isolated_network", net.get("Internal") is True, {"Internal": net.get("Internal")})
        )
        if self.induce == "ingest":
            dc("stop", "mqtt")
        record = json.loads((EXPECTED / "fixtures" / "cap-dfm1-a.capture.json").read_bytes())
        o1, paced = replay_ingest("fixture-a-paced", "paced", 40011)
        o2, unpaced = replay_ingest("fixture-a-unpaced", "unpaced", 40012)
        self.reports.update({"fixture-a-paced": paced, "fixture-a-unpaced": unpaced})
        artifact_sha = record["artifact"]["sha256"]
        a.append(
            (
                "replays_ok",
                all(
                    o.get("outcome") == "ok" and o.get("emitted_sha256") == artifact_sha
                    for o in (o1, o2)
                ),
                [o1, o2],
            )
        )
        a.append(
            (
                "attempts_complete",
                paced.get("state") == unpaced.get("state") == "complete"
                and paced.get("mode") == unpaced.get("mode") == "replay",
                [(r.get("state"), r.get("error_code")) for r in (paced, unpaced)],
            )
        )
        wa = want["cap-dfm1-a"]
        a.append(
            (
                "rows_match",
                paced.get("rows") == unpaced.get("rows") == wa["rows"]
                and paced.get("quarantined") == unpaced.get("quarantined") == wa["quarantined"],
                {
                    "paced": paced.get("rows"),
                    "unpaced": unpaced.get("rows"),
                    "expected": wa["rows"],
                },
            )
        )
        q = wa["quarantined"]
        last_row = max(
            (int(r["source_evidence_id"].rsplit("-", 1)[1]) for r in wa["rows"]), default=-1
        )
        a.append(
            (
                "quarantine_typed",
                paced.get("quarantined") == q
                and q["undecodable"] > 0
                and q["unsupported_pdu_type"] > 0
                and last_row > 0
                and paced.get("rows") == wa["rows"],
                paced.get("quarantined"),
            )
        )
        b = ingest_artifact("cap-dfm1-b", "fixture-b-artifact")
        self.reports["fixture-b-artifact"] = b
        wb = want["cap-dfm1-b"]
        a.append(
            (
                "fixture_b",
                b.get("state") == "complete"
                and b.get("mode") == "artifact"
                and b.get("rows") == wb["rows"]
                and b.get("quarantined") == wb["quarantined"],
                {"state": b.get("state"), "rows": b.get("rows")},
            )
        )
        rf = (
            dc("logs", "--no-color", "--no-log-prefix", "rf-watch")
            .stdout.decode("utf-8", "replace")
            .strip()
        )
        save("ingest/rf-watch.txt", rf + "\n")
        a.append(
            ("no_derived", rf == "" and health("rf-watch") == "running", {"messages": rf[:500]})
        )
        return a

    # persist -------------------------------------------------------------------------------------
    def persist(self) -> list[Assertion]:
        want = expected("ingest.json")
        if self.induce == "persist":
            sql("DELETE FROM source_evidence WHERE capture_id = 'cap-dfm1-b'")
        a: list[Assertion] = [
            (
                "receipts",
                all(receipts_ok(r) for r in self.reports.values()),
                {
                    k: {
                        f: r.get(f)
                        for f in (
                            "state",
                            "store_capture_stored",
                            "store_receipts",
                            "published",
                            "store_rejected",
                        )
                    }
                    for k, r in self.reports.items()
                },
            )
        ]
        rows = per_capture_rows()
        save("persist/rows.json", rows)
        a.append(
            (
                "no_duplicates",
                all(
                    rows[c]["rows"] == rows[c]["distinct"] == len(want[c]["rows"]) for c in FIXTURES
                ),
                rows,
            )
        )
        return a

    # query ---------------------------------------------------------------------------------------
    def query(self) -> list[Assertion]:
        if self.induce == "query":
            dc("stop", "catalog")
        spec, got = query_cases()
        save("query/responses.json", got)
        b = (
            got.get("list_captures_b", {}).get("body") or {},
            got.get("query_b", {}).get("body") or {},
        )
        leaked = [
            i
            for body in b
            for i in body.get("items", []) + body.get("captures", [])
            if i.get("capture_id") == "cap-dfm1-a"
        ]
        a: list[Assertion] = [
            (
                "session_scoped",
                bool(b[0])
                and bool(b[1])
                and not leaked
                and got.get("query_b_for_a_capture", {}).get("status") == 403
                and got.get("get_a_from_b", {}).get("status") == 403,
                {"leaked": leaked},
            )
        ]
        a += bodies_assertions(spec, got)
        lid = spec["lineage_evidence_id"]
        detail = (got.get("get_a_first", {}).get("body") or {}).get("items") or [{}]
        want = next(c for c in spec["cases"] if c["name"] == "get_a_first")["body"]["items"][0]
        a.append(
            (
                "lineage",
                detail[0].get("evidence_id") == lid
                and all(
                    detail[0].get(k) == want[k]
                    for k in (
                        "capture_id",
                        "manifest_sha256",
                        "artifact_locator",
                        "artifact_sha256",
                        "provenance_chain",
                    )
                ),
                detail[0],
            )
        )
        return a

    # ui -------------------------------------------------------------------------------------------
    def probe(self, phase: str) -> dict[str, Any]:
        spec = expected("query.json")
        result = dc(
            "run",
            "--rm",
            "-T",
            "ui-probe",
            phase,
            "sess-dfm1-a",
            spec["lineage_evidence_id"],
            timeout=180,
        )
        doc = last_json(result.stdout) or {
            "passed": False,
            "error": result.stderr.decode("utf-8", "replace")[-2000:],
        }
        save(f"ui/probe-{phase}.json", doc)
        return doc

    def ui(self) -> list[Assertion]:
        live = self.probe("live")
        a: list[Assertion] = [("fields_live", live.get("passed") is True, live)]
        dc("stop", "catalog")
        error = self.probe("error")
        a.append(("error_state", error.get("passed") is True, error))
        dc("start", "catalog")
        back = wait_healthy(["catalog"], 60)
        recovered = self.probe("recover")
        a.append(
            (
                "recovers",
                back["catalog"] == "healthy" and recovered.get("passed") is True,
                recovered,
            )
        )
        return a

    # recover -------------------------------------------------------------------------------------
    def recover(self) -> list[Assertion]:
        """fabric-edges.md E8 "Store volume recovery", step by step as written."""
        log: list[dict[str, Any]] = []
        s1 = dc("stop", "catalog", "reasoning", "postgres")
        log.append({"step": 1, "exit": s1.returncode})
        dc("rm", "-f", "postgres")  # the stopped container still holds the volume
        s2 = run(["docker", "volume", "rm", "r360-df-m1_pgdata"])
        gone = run(["docker", "volume", "inspect", "r360-df-m1_pgdata"]).returncode != 0
        log.append({"step": 2, "exit": s2.returncode, "volume_gone": gone})
        s3 = dc("up", "-d", "postgres", "reasoning", "catalog")
        status = wait_healthy(["postgres", "reasoning", "catalog"], 120)
        log.append({"step": 3, "exit": s3.returncode, "health": status})
        listing = run(
            [
                "docker",
                "run",
                "--rm",
                "-v",
                "r360-df-m1_captures:/c:ro",
                "--entrypoint",
                "python",
                "r360-df-m1/fabric-capture:local",
                "-c",
                "import json,pathlib;print(json.dumps(sorted("
                "p.name[:-len('.capture.json')] for p in "
                "pathlib.Path('/c').glob('*.capture.json'))))",
            ]
        )
        finalized = json.loads(listing.stdout or b"[]")
        rebuilt = {cid: ingest_artifact(cid, f"rebuild-{cid}") for cid in finalized}
        log.append(
            {
                "step": 4,
                "captures": finalized,
                "ingest_attempt_ids": {c: r.get("ingest_attempt_id") for c, r in rebuilt.items()},
            }
        )
        log.append({"step": 5, "states": {c: r.get("state") for c, r in rebuilt.items()}})
        save("recover/procedure.json", log)
        a: list[Assertion] = [("store_volume_lost", s2.returncode == 0 and gone, log[1])]
        a.append(
            (
                "procedure_followed",
                s1.returncode == 0
                and s3.returncode == 0
                and all(v == "healthy" for v in status.values())
                and sorted(finalized) == sorted(FIXTURES)
                and all(r.get("ingest_attempt_id") for r in rebuilt.values()),
                log,
            )
        )
        a.append(
            (
                "rebuild_receipts",
                len(rebuilt) == len(FIXTURES) and all(receipts_ok(r) for r in rebuilt.values()),
                {
                    c: (r.get("state"), r.get("store_receipts"), r.get("published"))
                    for c, r in rebuilt.items()
                },
            )
        )
        want = expected("ingest.json")
        rows = per_capture_rows()
        spec, got = query_cases()
        save("recover/rows.json", rows)
        save("recover/query-responses.json", got)
        bodies = bodies_assertions(spec, got)[0]
        a.append(
            (
                "green_again",
                all(
                    rows[c]["rows"] == rows[c]["distinct"] == len(want[c]["rows"]) for c in FIXTURES
                )
                and all(rebuilt[c].get("rows") == want[c]["rows"] for c in FIXTURES if c in rebuilt)
                and bodies[1],
                {"rows": rows, "bodies": bodies[2]},
            )
        )
        return a

    # teardown ------------------------------------------------------------------------------------
    def teardown(self) -> list[Assertion]:
        # `down` is always attempted, whatever the evidence steps before it raise (an unreadable
        # lock, a failed inspect): E8 teardown is unconditional (WP3-011).
        a: list[Assertion] = []
        try:
            logs = dc("logs", "--no-color", "--timestamps")
            save("teardown/compose-logs.txt", logs.stdout.decode("utf-8", "replace"))
            # Every container that ran, long-running and one-shot, used its locked image (WP3-010).
            pins = locked_images(_toml(LOCK))
            ran = [*project_images().values(), *RUN_IMAGES]
            save("teardown/run-images.json", {"containers": ran, "one_shot_runs": len(RUN_IMAGES)})
            bad = [c for c in ran if not c["image_id"] or c["image_id"] != pins.get(c["image"])]
            a.append(("all_images_pinned", bool(RUN_IMAGES) and not bad, bad))
        except Exception as exc:  # noqa: BLE001 - recorded as this assertion's failure
            a.append(("all_images_pinned", False, repr(exc)))
        try:
            down = dc("down", "-v", "--remove-orphans", timeout=300)
            a.append(("down", down.returncode == 0, down.stderr.decode()[-800:]))
        except Exception as exc:  # noqa: BLE001
            a.append(("down", False, repr(exc)))
        return a

    # driver --------------------------------------------------------------------------------------
    def record(
        self, stage: str, started: str, assertions: list[Assertion], run_failure: str | None
    ) -> dict[str, Any]:
        passed = bool(assertions) and all(x[1] for x in assertions)
        rec = {
            "milestone": MILESTONE,
            "stage": stage,
            "result": "pass" if passed else "fail",
            "failure_stage": "none" if passed else stage,
            "stack_lock_sha256": self.lock_sha,
            "started_utc": started,
            "finished_utc": now(),
            "stage_assertions": [{"name": n, "passed": bool(p)} for n, p, _ in assertions]
            or [{"name": "stage_ran", "passed": False}],
            "run_failure_stage": run_failure,
        }
        self.details[stage] = {
            n: {"passed": bool(p), "detail": None if p else d} for n, p, d in assertions
        }
        self.records.append(rec)
        print(
            f"{'PASS' if passed else 'FAIL'} {stage}: "
            + ", ".join(f"{n}{'' if p else ' FAILED'}" for n, p, _ in assertions),
            flush=True,
        )
        for n, p, d in assertions:
            if not p:
                print(f"     {n}: {json.dumps(d, default=str)[:1200]}", flush=True)
        return rec

    def execute(self) -> str:
        # Startup must begin from empty volumes (3.16): a clean-slate `down -v` that fails stops the
        # run at compose_up before the build (WP3-014). A startup exception (down or build cannot
        # be launched) is also the compose_up failure; the run still records it and reaches
        # teardown (WP3-013).
        startup_failure: Assertion | None = None
        try:
            clean = dc("down", "-v", "--remove-orphans", timeout=300)
            if clean.returncode != 0:
                startup_failure = ("clean_slate", False, clean.stderr.decode()[-800:])
            else:
                build = dc("build", timeout=3600)
                log = (build.stdout + build.stderr).decode("utf-8", "replace")
                save("compose_up/build.log", log)
                if build.returncode != 0:
                    startup_failure = ("images_built", False, "build failed")
        except Exception as exc:  # noqa: BLE001
            startup_failure = ("images_built", False, repr(exc))
        failure = "none"
        for stage in STAGES[:-1]:
            started = now()
            try:
                assertions = (
                    getattr(self, stage)() if startup_failure is None else [startup_failure]
                )
            except Exception as exc:  # noqa: BLE001 - a crash in a stage is that stage's failure
                assertions = [("stage_completed", False, repr(exc))]
            rec = self.record(stage, started, assertions, None)
            if rec["result"] == "fail":
                failure = stage
                break
        started = now()
        try:
            assertions = self.teardown()
        except Exception as exc:  # noqa: BLE001
            assertions = [("down", False, repr(exc))]
        torn = all(x[1] for x in assertions)
        if failure == "none" and not torn:
            failure = "teardown"
        self.record("teardown", started, assertions, failure)
        return failure


def _toml(path: Path) -> dict[str, Any]:
    import tomllib

    return tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


VERIFY = (SNIPPETS / "verify.py").read_text(encoding="utf-8")

SOURCE_DELIVERY = (SNIPPETS / "source_delivery.py").read_text(encoding="utf-8")


def validate(directory: Path) -> int:
    """gate-record-v1 check of a run's records (run in the integration gate image, which has
    jsonschema).
    """
    from jsonschema import (  # type: ignore[import-untyped]
        Draft202012Validator,
        FormatChecker,
    )

    schema_path = Path(
        "/workspace/the-readiness-360/docs/architecture/data-fabric/schemas/"
        "gate-record-v1.schema.json"
    )
    validator = Draft202012Validator(
        json.loads(schema_path.read_text(encoding="utf-8")), format_checker=FormatChecker()
    )
    records = json.loads((directory / "gate-records.json").read_text(encoding="utf-8"))
    errors = [f"{r.get('stage')}: {e.message}" for r in records for e in validator.iter_errors(r)]
    stages = [r["stage"] for r in records]
    if stages[-1:] != ["teardown"] or stages[:-1] != list(STAGES[: len(stages) - 1]):
        errors.append(f"stage order {stages}")
    for e in errors:
        print("gate-record-v1: FAIL", e)
    print(f"gate-record-v1: {len(records)} records, {len(errors)} errors")
    return 1 if errors else 0


def main() -> int:
    global out
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("command", nargs="?", default="run", choices=["run", "validate"])
    parser.add_argument("directory", nargs="?")
    parser.add_argument("--induce", choices=INDUCIBLE)
    parser.add_argument("--out", type=Path)
    parser.add_argument(
        "--dev-skip-regression",
        action="store_true",
        help="development only: skip the M0-M5 gate; never evidence, writes no lock",
    )
    args = parser.parse_args()
    if args.command == "validate":
        return validate(Path(args.directory))
    label = f"induce-{args.induce}" if args.induce else "full"
    out = (
        args.out
        or ROOT / "out" / "r360-df-m1" / f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-{label}"
    )
    out = out.resolve()
    if out.exists():
        shutil.rmtree(out)
    (out / "ui").mkdir(parents=True)
    os.environ["R360_DF_UI_OUT"] = str(
        out / "ui"
    )  # an absolute bind path, set before any compose call
    revisions = {
        d: run(["git", "-C", str(WORKSPACE / d), "rev-parse", "HEAD"]).stdout.decode().strip()
        for d in (
            "r360-contracts",
            "r360-rf-evidence",
            "r360-reasoning",
            "r360-integration",
            "the-readiness-360",
            "the_debrief_timeline_tool",
        )
    }
    dirty = {
        d: bool(
            run(
                ["git", "-C", str(WORKSPACE / d), "status", "--porcelain", "--untracked-files=no"]
            ).stdout.strip()
        )
        for d in revisions
    }
    # Images are built from, and labelled with, the last commit that changed their sources.
    os.environ["R360_FABRIC_GIT_SHA"] = source_revision(FABRIC)
    environment_note = {"fabric_source_revision": os.environ["R360_FABRIC_GIT_SHA"]}
    # No build attestations: their timestamps would give every rebuild a new image ID, and the lock
    # pins IDs.
    os.environ["BUILDX_NO_DEFAULT_ATTESTATIONS"] = "1"
    gate = Gate(args.induce, args.dev_skip_regression)
    environment = {
        **environment_note,
        "milestone": MILESTONE,
        "label": label,
        "started_utc": now(),
        "revisions": revisions,
        "dirty": dirty,
        "stack_lock_sha256": gate.lock_sha,
        "host": platform.platform(),
        "python": sys.version.split()[0],
        "docker": run(
            ["docker", "version", "--format", "{{.Server.Version}} {{.Server.Os}}/{{.Server.Arch}}"]
        )
        .stdout.decode()
        .strip(),
        "compose": run(["docker", "compose", "version", "--short"]).stdout.decode().strip(),
        "cpus_memory": run(["docker", "info", "--format", "{{.NCPU}} cpu {{.MemTotal}} bytes"])
        .stdout.decode()
        .strip(),
    }
    print(f"{MILESTONE} gate ({label}) -> {out}", flush=True)
    failure = gate.execute()
    environment["finished_utc"] = now()
    save("environment.json", environment)
    save("gate-records.json", gate.records)
    save("gate-records.jsonl", "".join(json.dumps(r, sort_keys=True) + "\n" for r in gate.records))
    save("assertion-details.json", gate.details)
    save("steps.json", steps)
    summary = {
        "run_failure_stage": failure,
        "induced": args.induce,
        "expected_failure_observed": (failure == args.induce) if args.induce else None,
        "dev_run": args.dev_skip_regression,
    }
    if failure == "none" and not args.induce and not args.dev_skip_regression:
        candidate = out / "stack.lock.candidate"
        shutil.copyfile(LOCK, candidate)
        wrote = run(
            [
                sys.executable,
                "tools/stack_lock.py",
                "write",
                "--lock",
                str(candidate),
                "--workspace",
                str(WORKSPACE),
            ]
        )
        # `write` regenerates the whole file; compare with the lock this run verified.
        summary["candidate_lock"] = {
            "path": str(candidate),
            "exit": wrote.returncode,
            "identical_to_verified_lock": candidate.read_bytes() == LOCK.read_bytes(),
            "sha256": hashlib.sha256(candidate.read_bytes()).hexdigest(),
        }
    save("summary.json", summary)
    print(json.dumps(summary, indent=2), flush=True)
    if args.dev_skip_regression:
        return 3
    return 0 if failure == "none" else 1


if __name__ == "__main__":
    sys.exit(main())
