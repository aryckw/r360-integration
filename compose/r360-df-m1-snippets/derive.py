# R360-DF-M1 expected files (tools/r360_df_m1_fixtures.py expected): runs in the fabric-ingest image
# over the fixtures. WP-1 verifier and E3 mapping only; no broker, Reasoning or database.
import calendar, hashlib, json, struct, sys
from pathlib import Path
from fabric_capture.artifact import iter_frames
from fabric_capture.verify import consumer_accepts, verify
from fabric_ingest.mapping import bind, content_sha256, map_frames

# Independent check (r360-integration AGENTS.md: an expectation computed only by the code under test
# proves nothing). The rows come from the E3 mapping; each row's identity, datagram digest and event time
# are recomputed here from the frame bytes with the E3 rules written out again (fabric-edges.md E3).
HOUR = 3600 * 10**9


def utc_ns(text):
    date, frac = text[:-1].split(".") if "." in text else (text[:-1], "")
    seconds = calendar.timegm(tuple(int(x) for x in date.replace("T", "-").replace(":", "-").split("-")) + (0, 0, 0))
    return seconds * 10**9 + int(frac[:9].ljust(9, "0"))


def fmt_ns(ns):
    import datetime
    s, f = divmod(ns, 10**9)
    return datetime.datetime.fromtimestamp(s, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + f".{f:09d}Z"


def independent(record, frame):
    d = frame.data
    timestamp = struct.unpack(">I", d[4:8])[0]
    site, app, number = struct.unpack(">HHH", d[12:18])
    arrival = utc_ns(record["first_arrival_utc"]) + frame.clock
    event = arrival
    if timestamp & 1:  # absolute DIS timestamp: the arrival's hour plus the time past the hour
        event = arrival - arrival % HOUR + (timestamp >> 1) * HOUR // (1 << 31)
        if event - arrival > HOUR // 2:
            event -= HOUR
        elif arrival - event > HOUR // 2:
            event += HOUR
    return {"pdu_type": d[2], "entity_id": f"{site}:{app}:{number}", "observed_utc": fmt_ns(event),
            "datagram_sha256": hashlib.sha256(d).hexdigest()}


root = Path("/fixtures")
sessions = json.loads(sys.argv[1])
verify_out, ingest_out, items = {}, {}, {}
def keep(o):
    v = o["verification"]
    return {"outcome": o["outcome"], "error_code": o["error_code"], "manifest_sha256": o["manifest_sha256"],
            "records_expected": o["records_expected"],
            "verification": {k: v[k] for k in ("expected_sha256", "observed_sha256", "digest_match",
                             "expected_record_count", "observed_record_count", "count_match",
                             "expected_bytes", "observed_bytes", "bytes_match", "scope")}}
for cid, session in sessions.items():
    record_bytes = (root / f"{cid}.capture.json").read_bytes()
    record = json.loads(record_bytes)
    o = verify(root, cid)
    assert o["outcome"] == "ok" and consumer_accepts(o, record, record_bytes), o
    verify_out[cid] = keep(o)
    sha = hashlib.sha256(record_bytes).hexdigest()
    frames = list(iter_frames((root / record["artifact"]["path"]).read_bytes()))
    mapped = map_frames(record, sha, frames)
    by_index = {f.index: f for f in frames}
    for r in mapped.rows:
        mine = independent(record, by_index[r["record_index"]])
        theirs = {"pdu_type": 1, "entity_id": r["entity_id"], "observed_utc": r["observed_utc"],
                  "datagram_sha256": r["datagram_sha256"]}
        assert mine == theirs, (r["source_evidence_id"], mine, theirs)
        assert r["source_evidence_id"] == f"se-{cid}-{r['record_index']}" and r["capture_id"] == cid
    rows = [{"source_evidence_id": r["source_evidence_id"],
             "content_sha256": content_sha256(bind(r, "ing-expected", None, "2000-01-01T00:00:00.000000Z"))}
            for r in mapped.rows]
    ingest_out[cid] = {"session_id": session, "rows": rows, "quarantined": mapped.quarantined,
                       "counts_total": record["counts"]["total"],
                       "independent_field_check": {"rows": len(mapped.rows), "fields": [
                           "pdu_type", "entity_id", "observed_utc", "datagram_sha256", "source_evidence_id"]}}
    inp = record["input"]
    source_input = (f"dis_udp_endpoint {inp['multicast_group'] or inp['address']}:{inp['port']}" if inp["kind"] == "dis_udp_endpoint"
                    else f"native_recording_file {inp['path']}")
    for r in mapped.rows:
        items[r["source_evidence_id"]] = {
            "evidence_id": r["source_evidence_id"], "evidence_class": "source", "observed_utc": r["observed_utc"],
            "source_evidence_id": r["source_evidence_id"], "artifact_locator": record["artifact"]["path"],
            "artifact_sha256": record["artifact"]["sha256"], "capture_id": cid, "manifest_sha256": sha,
            "provenance_chain": [
                {"from_id": r["source_evidence_id"], "to_id": cid, "relation": "extracted_from"},
                {"from_id": cid, "to_id": record["artifact"]["sha256"], "relation": "recorded_in"}],
            "model_identity": None, "model_version": None, "config_sha256": None, "git_sha": None,
            "image_digest": record["receiver"]["container_image_digest"], "confidence": None,
            "execution_history": None, "evidence_state": "live", "attestation": record["attestation"],
            "entity_id": r["entity_id"], "decoder_revision": record["receiver"]["decoder_revision"],
            "source_input": source_input, "_session": session}
print(json.dumps({"verify": verify_out, "ingest": ingest_out, "items": items}))
