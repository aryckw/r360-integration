# R360-DF-M1 gate, capture_verify stage: runs in the replay-controller (fabric-capture) image.
# fixtures_verify (+ consumer recompute), mutated_byte and truncated on temporary copies.
import json, shutil, sys
from pathlib import Path
from fabric_capture.verify import consumer_accepts, verify
want = json.loads(sys.argv[1])
root = Path("/captures")
def keep(o):
    v = o["verification"]
    return {"outcome": o["outcome"], "error_code": o["error_code"], "manifest_sha256": o["manifest_sha256"],
            "records_expected": o["records_expected"],
            "verification": {k: v[k] for k in ("expected_sha256", "observed_sha256", "digest_match",
                             "expected_record_count", "observed_record_count", "count_match",
                             "expected_bytes", "observed_bytes", "bytes_match", "scope")}}
res = {"fixtures": {}}
for cid in want["fixtures"]:
    o = verify(root, cid)
    rb = (root / f"{cid}.capture.json").read_bytes()
    res["fixtures"][cid] = {"outcome": keep(o), "consumer_accepts": consumer_accepts(o, json.loads(rb), rb)}
for name, change in (("mutated_byte", lambda b: b[:20] + bytes([b[20] ^ 0xFF]) + b[21:]),
                     ("truncated", lambda b: b[:-5])):
    cid = want[name]["capture_id"]
    tmp = Path("/tmp") / name
    tmp.mkdir()
    shutil.copyfile(root / f"{cid}.capture.json", tmp / f"{cid}.capture.json")
    (tmp / f"{cid}.artifact").write_bytes(change((root / f"{cid}.artifact").read_bytes()))
    o = verify(tmp, cid)
    res[name] = {"outcome": o["outcome"], "error_code": o["error_code"]}
print(json.dumps(res))
