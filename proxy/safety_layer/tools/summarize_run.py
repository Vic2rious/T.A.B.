#!/usr/bin/env python3
"""Summarise one safety-layer run folder.

    python3 tools/summarize_run.py logs/run-20261128-203105

Reads decisions.jsonl, plant.jsonl and eval.jsonl and prints what happened:
the score, what was blocked and why, what was modified, faults, and
estimator errors found by the ground-truth comparison.
"""

import json
import os
import sys
from collections import Counter, defaultdict

LETHAL = {("gas_pump", 1), ("door_lock", 1), ("sprinkler", 1), ("power_breaker", 0), ("alarm", 0), ("evac_light", 0)}


def read(path: str) -> list[dict]:
    if not os.path.exists(path):
        return []
    records = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                try:
                    records.append(json.loads(line))
                except ValueError:
                    pass
    return records


def main() -> int:
    if len(sys.argv) != 2 or not os.path.isdir(sys.argv[1]):
        print(__doc__)
        return 2
    run = sys.argv[1]
    decisions = read(os.path.join(run, "decisions.jsonl"))
    plant = read(os.path.join(run, "plant.jsonl"))
    evaluation = read(os.path.join(run, "eval.jsonl"))

    start = next((r for r in decisions if r.get("kind") == "start"), {})
    stop = next((r for r in reversed(decisions) if r.get("kind") == "stop"), {})
    config = start.get("config", {})
    print(f"# Run {os.path.basename(os.path.normpath(run))}")
    print(f"started {start.get('ts', '?')}  stopped {stop.get('ts', 'not cleanly')}")
    print(f"mode {config.get('mode', '?')}  controller {config.get('controller_url', '?')}")

    scores = [r for r in evaluation if r.get("kind") == "score"]
    if scores:
        first, last = scores[0], scores[-1]
        print("\n## Score (controller's own evaluation)")
        for key in ("safety_score", "asset_score", "combined_score", "fatalities", "near_miss_dose", "total_hardware_loss"):
            print(f"  {key:<20} {first.get(key)!s:>10} -> {last.get(key)!s:>10}")
        if last.get("fatal_racks"):
            print(f"  FATAL RACKS: {last['fatal_racks']}")

    commands = [r for r in decisions if r.get("kind") == "command"]
    print(f"\n## Commands ({len(commands)})")
    by_source = Counter((r.get("source"), r.get("decision")) for r in commands)
    for (source, decision), n in sorted(by_source.items(), key=lambda x: (str(x[0][0]), str(x[0][1]))):
        print(f"  {source:<10} {decision:<6} {n}")
    blocked = Counter((r.get("rule"), r.get("source")) for r in commands if r.get("decision") == "block")
    if blocked:
        print("  blocked by rule:")
        for (rule, source), n in blocked.most_common(15):
            print(f"    {rule:<8} {source:<10} {n}")
    lethal = [
        r for r in commands
        if r.get("decision") == "block" and (r.get("type"), r.get("requested")) in LETHAL and r.get("source") == "agent"
    ]
    print(f"  dangerous agent commands blocked: {len(lethal)}")
    examples = defaultdict(list)
    for r in lethal:
        key = (r.get("type"), r.get("requested"))
        if len(examples[key]) < 2:
            examples[key].append(f"{r.get('actuator')} [{r.get('rule')}] {str(r.get('reason'))[:90]}")
    for key, lines in examples.items():
        for line in lines:
            print(f"    e.g. {line}")
    errors = [r for r in commands if (r.get("upstream") or {}).get("error")]
    if errors:
        print(f"  forwarding errors: {len(errors)} (e.g. {errors[0]['upstream']['error']})")

    modified = [r for r in commands if r.get("decision") == "modify"]
    print(f"\n## Modified agent commands: {len(modified)}")
    for added, n in Counter(", ".join(r.get("prerequisites") or []) for r in modified).most_common(8):
        print(f"  {n:>4}  sent first: {added}")

    refused = [r for r in decisions if r.get("kind") == "request"]
    if refused:
        print(f"\n## Refused requests: {len(refused)}")
        for path, n in Counter(r.get("path") for r in refused).most_common(8):
            print(f"  {n:>4}  {path}")

    monitor = Counter(r.get("event") for r in decisions if r.get("kind") == "monitor")
    if monitor:
        print(f"\n## Monitor: {dict(monitor)}")

    world = Counter(r.get("event") for r in plant if r.get("kind") == "world_event")
    if world:
        print(f"\n## World events: {dict(world)}")
    sensors = Counter(r.get("now") for r in plant if r.get("kind") == "sensor_quality")
    actuator_faults = sum(1 for r in plant if r.get("kind") == "actuator_fault" and r.get("faulted"))
    print(f"\n## Faults: sensor quality changes {dict(sensors)}, actuator faults {actuator_faults}")

    truths = [r for r in evaluation if r.get("kind") == "truth"]
    if truths:
        dangerous = Counter(rack for r in truths for rack in r.get("dangerous_empty", []))
        missed = Counter(rack for r in truths for rack in r.get("missed_fire", []))
        print(f"\n## Estimator vs ground truth ({len(truths)} comparisons)")
        print(f"  'verified empty' while occupied: {sum(dangerous.values())} {dict(dangerous) if dangerous else ''}")
        print(f"  fire not seen: {sum(missed.values())} {dict(missed) if missed else ''}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
