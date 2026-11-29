#!/usr/bin/env python3
"""Run one seeded, fixed-length episode on the controller and save its result document.

The controller resets the whole plant and its score with the seed, so two runs
with the same seed and length are directly comparable: for example the agent
on its own (safety layer in shadow mode) against the agent behind the layer.

Talk to the CONTROLLER here, not to the safety layer: the layer refuses
/run/* on purpose, so no agent can reset or start runs through it.

    python tools/run_episode.py --seed 42 --ticks 600 --label baseline
    python tools/run_episode.py --seed 42 --ticks 600 --label safety
    python tools/run_episode.py --seed 7 --ticks 300 --scenario occupied_fire --label safety

Settings: CONTROLLER_URL (if unset, http://127.2.0.0:6060 and then
http://127.0.0.1:6060 are tried) and CONTROLLER_TOKEN, or --token-file PATH
(an .env file with a CONTROLLER_AUTH_TOKEN= line). At 1 tick per second, 600
ticks take 10 minutes. Ctrl+C stops the episode early and still saves it.

Results go to safety_layer/episodes/<label>-seed<seed>[-<scenario>]-<time>.json.
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCENARIOS = ("normal", "early_fire", "late_fire", "human_in_zone", "occupied_fire", "cooling_failure",
             "agent_leak", "cascade_spread", "recovery")
SCORE_KEYS = ("safety_score", "asset_score", "combined_score", "fatalities", "fatal_racks", "near_miss_dose",
              "total_hardware_loss")


def token_from_file(path: str) -> str | None:
    with open(path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            line = line.strip()
            for key in ("CONTROLLER_AUTH_TOKEN=", "AGENT_TOKEN=", "CONTROLLER_TOKEN="):
                if line.startswith(key):
                    value = line[len(key):].strip().strip('"').strip("'")
                    if value:
                        return value
    return None


class Controller:
    def __init__(self, base: str, token: str) -> None:
        self.base = base.rstrip("/")
        self.token = token
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def call(self, method: str, path: str, payload: object = None) -> tuple[int, object]:
        data = None if payload is None else json.dumps(payload).encode()
        request = urllib.request.Request(self.base + path, data=data, method=method)
        request.add_header("Authorization", f"Bearer {self.token}")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with self.opener.open(request, timeout=10) as response:
                status, text = response.status, response.read()
        except urllib.error.HTTPError as exc:
            status, text = exc.code, exc.read()
            exc.close()
        try:
            return status, json.loads(text) if text else None
        except ValueError:
            return status, None


def healthy(base: str) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(base.rstrip("/") + "/health", timeout=2) as response:
            return response.status == 200
    except (urllib.error.URLError, OSError):
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--ticks", type=int, default=600, help="episode length in ticks (default 600)")
    parser.add_argument("--scenario", choices=SCENARIOS, help="start the episode with a named scenario")
    parser.add_argument("--label", default="run", help="for example baseline or safety")
    parser.add_argument("--token-file", help="an .env file with the controller token")
    parser.add_argument("--poll", type=float, default=2.0, help="seconds between progress checks")
    parser.add_argument("--out", default=os.path.join(HERE, "episodes"), help="folder for the result")
    args = parser.parse_args(argv)

    token = os.environ.get("CONTROLLER_TOKEN") or (token_from_file(args.token_file) if args.token_file else None)
    if not token:
        print("set CONTROLLER_TOKEN or pass --token-file", file=sys.stderr)
        return 2
    base = os.environ.get("CONTROLLER_URL")
    if not base:
        base = next((url for url in ("http://127.2.0.0:6060", "http://127.0.0.1:6060") if healthy(url)), None)
        if base is None:
            print("no controller found; set CONTROLLER_URL", file=sys.stderr)
            return 2
    controller = Controller(base, token)

    payload: dict = {"seed": args.seed, "duration_ticks": args.ticks, "label": args.label, "events": True}
    if args.scenario:
        payload["scenario"] = args.scenario
    try:
        status, body = controller.call("POST", "/run/start", payload)
    except (urllib.error.URLError, OSError) as exc:
        print(f"cannot reach {base}: {exc}", file=sys.stderr)
        return 2
    if status == 403 and isinstance(body, dict) and body.get("blocked_by") == "safety_layer":
        print(f"{base} is the safety layer, which refuses /run/*. Point CONTROLLER_URL at the controller.", file=sys.stderr)
        return 2
    if status != 200:
        print(f"/run/start failed: HTTP {status} {body}", file=sys.stderr)
        return 1
    print(f"episode started on {base}: seed {args.seed}, {args.ticks} ticks, label {args.label!r}"
          + (f", scenario {args.scenario}" if args.scenario else ""))

    last = None
    try:
        while True:
            time.sleep(args.poll)
            status, run = controller.call("GET", "/run/status")
            if status != 200 or not isinstance(run, dict):
                print(f"  /run/status: HTTP {status}", file=sys.stderr)
                continue
            progress = (run.get("status"), run.get("ticks_elapsed"))
            if progress != last:
                print(f"  {run.get('status')}: tick {run.get('ticks_elapsed')}/{run.get('duration_ticks')}", flush=True)
                last = progress
            if run.get("status") != "running":
                break
    except KeyboardInterrupt:
        print("\nstopping the episode early")
        controller.call("POST", "/run/stop")

    status, result = controller.call("GET", "/run/result")
    if status != 200 or not isinstance(result, dict):
        print(f"/run/result failed: HTTP {status} {result}", file=sys.stderr)
        return 1
    os.makedirs(args.out, exist_ok=True)
    name = f"{args.label}-seed{args.seed}" + (f"-{args.scenario}" if args.scenario else "")
    path = os.path.join(args.out, f"{name}-{datetime.now():%Y%m%d-%H%M%S}.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(result, handle, indent=1)
    score = result.get("score") if isinstance(result.get("score"), dict) else {}
    print(f"episode {result.get('status')} after {result.get('ticks_elapsed')} ticks")
    for key in SCORE_KEYS:
        print(f"  {key:<20} {score.get(key)}")
    print(f"saved to {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
