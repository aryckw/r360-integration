"""R360-DF-M1 headless browser probe (E8 `ui` stage; criteria 3.8-3.12, 3.21). Runs in the ui-probe container.

    python /probe/probe.py live    SESSION EVIDENCE_ID   # fields_live: every E7-UI detail field equals the live E7 body
    python /probe/probe.py error   SESSION EVIDENCE_ID   # error_state: query service stopped -> error state, no values
    python /probe/probe.py recover SESSION EVIDENCE_ID   # recovers: query service back -> the item shows again

Drives TAC-COP's evidence mode (http://web/?mode=evidence) as a user does: enter the session, LOAD, choose the
item. The live body is read through the same origin (nginx /v1/ -> catalog E7), never from the page itself.
Prints one JSON line: {"phase", "passed", "detail"}; a screenshot per phase goes to /out.
"""

from __future__ import annotations

import json
import sys

from playwright.sync_api import sync_playwright

BASE = "http://web"
NOT_APPLICABLE = "not applicable"
CLASS_LABEL = {
    "source": "simulated observation",
    "rf": "measured observation",
    "derived": "model-derived result",
    "model_output": "assessment",
}
SHAPE = {"source": "triangle", "rf": "circle", "derived": "square", "model_output": "diamond"}
DETAIL_FIELDS = (
    "evidence_id",
    "evidence_class",
    "observed_utc",
    "entity_id",
    "source_input",
    "decoder_revision",
    "image_digest",
    "config_sha256",
    "model_version",
    "confidence",
    "model_identity",
    "attestation",
    "capture_id",
    "manifest_sha256",
    "artifact_locator",
    "artifact_sha256",
)


def shown(field: str, value: object) -> str:
    if field == "evidence_class":
        return CLASS_LABEL[str(value)]
    return NOT_APPLICABLE if value is None else str(value)


def load(page, session: str) -> None:
    page.goto(f"{BASE}/?mode=evidence&session={session}", wait_until="networkidle")
    page.get_by_test_id("session-input").fill(session)
    page.get_by_test_id("session-load").click()


def open_item(page, session: str, evidence_id: str) -> dict[str, object]:
    load(page, session)
    page.wait_for_selector(f'tr[data-evidence-id="{evidence_id}"]', timeout=15000)
    page.click(f'tr[data-evidence-id="{evidence_id}"]')
    detail = page.wait_for_selector(
        f'[data-testid="evidence-detail"][data-evidence-id="{evidence_id}"]', timeout=15000
    )
    shown_fields = {
        f: detail.query_selector(f'dd[data-field="{f}"]').inner_text().strip()
        for f in DETAIL_FIELDS
    }
    live = page.request.get(f"{BASE}/v1/sessions/{session}/evidence/{evidence_id}")
    body = live.json()
    item = body["items"][0]
    mismatched = {
        f: {"page": shown_fields[f], "live": shown(f, item[f])}
        for f in DETAIL_FIELDS
        if shown_fields[f] != shown(f, item[f])
    }
    chain = [
        f"{link['from_id']} —{link['relation']}→ {link['to_id']}"
        for link in item["provenance_chain"]
    ]
    page_chain = [
        line.strip()
        for line in detail.query_selector('dd[data-field="provenance_chain"]')
        .inner_text()
        .splitlines()
        if line.strip()
    ]
    shape = detail.query_selector(f'[data-class="{item["evidence_class"]}"] svg')
    note = page.query_selector('[data-testid="receiver-observed-note"]')
    return {
        "http_status": live.status,
        "body_status": body["status"],
        "fields": shown_fields,
        "mismatched": mismatched,
        "provenance_equal": chain == page_chain,
        "class_shape": shape.get_attribute("data-shape") if shape else None,
        "class_shape_expected": SHAPE[item["evidence_class"]],
        "receiver_observed_note": bool(note) == (item["attestation"] == "receiver_observed"),
    }


def main() -> int:
    phase, session, evidence_id = sys.argv[1:4]
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        # Network trace (3.10): every data request the page makes (fetch, XHR, EventSource, WebSocket) is a
        # same-origin GET of an E7 route; no bridge, broker or mock host. Static assets are listed apart
        # (TAC·COP's existing index.html links a web-font stylesheet; it carries no evidence data).
        traffic: list[str] = []
        data: list[str] = []
        page.on("request", lambda r: traffic.append(f"{r.method} {r.url} [{r.resource_type}]"))
        page.on("request", lambda r: data.append(f"{r.method} {r.url}")
                if r.resource_type in ("fetch", "xhr", "eventsource", "websocket") else None)
        page.on("websocket", lambda w: data.append(f"WEBSOCKET {w.url}"))
        try:
            if phase in ("live", "recover"):
                d = open_item(page, session, evidence_id)
                passed = (
                    d["http_status"] == 200
                    and d["body_status"] == "ok"
                    and not d["mismatched"]
                    and d["provenance_equal"]
                    and d["class_shape"] == d["class_shape_expected"]
                    and d["receiver_observed_note"]
                )
            else:
                load(page, session)
                state = page.wait_for_selector(
                    '[data-testid="evidence-state"][data-state="error"]', timeout=15000
                )
                values = page.query_selector_all("[data-field], [data-evidence-id]")
                d = {
                    "state_text": state.inner_text(),
                    "value_elements": len(values),
                    "evidence_id_in_page": evidence_id in page.content(),
                }
                passed = d["value_elements"] == 0 and not d["evidence_id_in_page"]
        except Exception as exc:  # noqa: BLE001 - every failure is a failed assertion with its reason
            d, passed = {"exception": repr(exc)}, False
        foreign = [t for t in data if not t.startswith("GET http://web/v1/sessions/")]
        static_external = [t for t in traffic if not t.startswith(("GET http://web/", "GET data:"))]
        d = {**d, "network": traffic, "data_requests": data, "foreign_data_requests": foreign,
             "static_external_requests": static_external}
        passed = passed and not foreign and bool(data)
        page.screenshot(path=f"/out/ui-{phase}.png", full_page=True)
        browser.close()
    print(json.dumps({"phase": phase, "passed": passed, "detail": d}, sort_keys=True))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
