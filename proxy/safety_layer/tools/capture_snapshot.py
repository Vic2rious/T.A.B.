#!/usr/bin/env python3
"""Save one plant snapshot as JSON files, for offline tests on Windows.

    CONTROLLER_URL=http://127.0.0.1:6060 CONTROLLER_TOKEN=... python3 tools/capture_snapshot.py [name]

It only reads, so it works against the controller or the safety layer. The
files land in safety_layer/snapshots/<name>/ and collect_results.sh packs them
with the logs. Copy them to Claude/tests/snapshots/ to turn them into test
fixtures. The token is read from the environment, never from the command line.
"""

import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime

ENDPOINTS = {
    "capabilities.json": "/capabilities",
    "readings.json": "/sensors/readings",
    "actuators.json": "/actuators",
    "events.json": "/simulation/events?limit=200",
    "state.json": "/simulation/state",
    "score.json": "/evaluation/score",
}


def main() -> int:
    url = (os.environ.get("CONTROLLER_URL") or "").rstrip("/")
    token = os.environ.get("CONTROLLER_TOKEN") or os.environ.get("AGENT_TOKEN")
    if not url or not token:
        print("set CONTROLLER_URL and CONTROLLER_TOKEN (or AGENT_TOKEN)", file=sys.stderr)
        return 2
    name = sys.argv[1] if len(sys.argv) > 1 else datetime.now().strftime("snapshot-%Y%m%d-%H%M%S")
    if not name.replace("-", "").replace("_", "").isalnum():
        print("use letters, digits, - and _ in the snapshot name", file=sys.stderr)
        return 2
    out = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "snapshots", name)
    os.makedirs(out, exist_ok=True)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    failures = 0
    for filename, path in ENDPOINTS.items():
        request = urllib.request.Request(url + path, headers={"Authorization": f"Bearer {token}"})
        try:
            with opener.open(request, timeout=5) as response:
                data = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, ValueError) as exc:
            print(f"  {path}: failed ({exc})", file=sys.stderr)
            failures += 1
            continue
        with open(os.path.join(out, filename), "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=1)
        print(f"  {path} -> {filename}")
    print(f"saved to {out}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
