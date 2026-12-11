# R360-DF-M1 gate, capture_verify stage, source_delivery (criterion 3.17, #71): compares the composed
# capture endpoint's finalized capture with fixture A, frame by frame. Runs in the fabric-capture image.
import json
from pathlib import Path
from fabric_capture.artifact import iter_frames
from fabric_capture.verify import verify
live = json.loads(Path("/live/cap-dfm1-live.capture.json").read_bytes())
a = json.loads(Path("/c/cap-dfm1-a.capture.json").read_bytes())
lf = [f.data for f in iter_frames(Path("/live", live["artifact"]["path"]).read_bytes())]
af = [f.data for f in iter_frames(Path("/c", a["artifact"]["path"]).read_bytes())]
print(json.dumps({"records": live["counts"]["total"], "frames_equal": lf == af, "session_id": live["session_id"],
                  "counts_equal": live["counts"]["by_pdu_type"] == a["counts"]["by_pdu_type"]
                  and live["counts"]["undecodable"] == a["counts"]["undecodable"],
                  "verify": verify(Path("/live"), "cap-dfm1-live")["outcome"], "input": live["input"]}))
