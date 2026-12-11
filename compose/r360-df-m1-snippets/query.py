# R360-DF-M1 gate, query and recover stages: the fixed E7 requests, run inside the catalog container.
import json, sys, urllib.error, urllib.request
cases = json.loads(sys.argv[1])
got = {}
for c in cases:
    try:
        with urllib.request.urlopen("http://127.0.0.1:8080" + c["route"], timeout=10) as r:
            got[c["name"]] = {"status": r.status, "body": json.loads(r.read())}
    except urllib.error.HTTPError as e:
        got[c["name"]] = {"status": e.code, "body": json.loads(e.read() or b"null")}
    except Exception as e:
        got[c["name"]] = {"status": None, "body": None, "error": repr(e)}
print(json.dumps(got))
