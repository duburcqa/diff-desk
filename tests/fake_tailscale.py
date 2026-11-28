"""A stand-in for Tailscale's command line: it records what it is asked, and serves the paths it is told to.

What it serves is kept as a map from each path to what it forwards to.
"""

import json
import pathlib
import sys

held = pathlib.Path(sys.argv[1])
asked = sys.argv[2:]
with (held / "asked.log").open("a") as log:
    log.write(" ".join(asked) + "\n")
serving = held / "serving"
served = json.loads(serving.read_text()) if serving.exists() else {}
if asked[:2] == ["status", "--json"]:
    print(json.dumps({"BackendState": "Running", "Self": {"DNSName": "desk.tail0.ts.net."}}))
elif asked[:2] == ["serve", "--bg"]:
    served[asked[3].removeprefix("--set-path=")] = asked[4]
    serving.write_text(json.dumps(served))
elif asked[0] == "serve" and asked[-1] == "off":
    served.pop(asked[2].removeprefix("--set-path="), None)
    serving.write_text(json.dumps(served))
