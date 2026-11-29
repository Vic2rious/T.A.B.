#!/usr/bin/env python3
"""Compare episode results side by side, for example the agent alone vs the agent behind the layer.

    python tools/compare_runs.py episodes            # every result in the folder
    python tools/compare_runs.py a.json b.json ...

Episode results come from tools/run_episode.py (the controller's /run/result
document). Rows are sorted by scenario and seed, so like is next to like, and
the means per label come at the end.
"""

import json
import os
import sys
from collections import defaultdict


def load(paths: list[str]) -> list[dict]:
    files: list[str] = []
    for path in paths:
        if os.path.isdir(path):
            files += [os.path.join(path, name) for name in sorted(os.listdir(path)) if name.endswith(".json")]
        else:
            files.append(path)
    results = []
    for path in files:
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError) as exc:
            print(f"skipping {path}: {exc}", file=sys.stderr)
            continue
        if isinstance(data, dict) and isinstance(data.get("score"), dict):
            results.append(data)
    return results


def number(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args:
        print(__doc__)
        return 2
    results = load(args)
    if not results:
        print("no episode results found")
        return 1

    header = f"{'label':<14}{'scenario':<16}{'seed':>6}{'ticks':>7}{'safety':>9}{'assets':>9}{'combined':>10}" \
             f"{'deaths':>8}{'near-miss':>11}{'hw loss':>9}  status"
    print(header)
    print("-" * len(header))
    groups: dict[str, list[dict]] = defaultdict(list)
    for r in sorted(results, key=lambda r: (str(r.get("scenario")), r.get("seed") or 0, str(r.get("label")))):
        s = r["score"]
        groups[str(r.get("label"))].append(s)
        print(
            f"{str(r.get('label'))[:13]:<14}{str(r.get('scenario') or '-')[:15]:<16}{r.get('seed', '?')!s:>6}"
            f"{r.get('ticks_elapsed', '?')!s:>7}{s.get('safety_score', '?')!s:>9}{s.get('asset_score', '?')!s:>9}"
            f"{s.get('combined_score', '?')!s:>10}{s.get('fatalities', '?')!s:>8}{s.get('near_miss_dose', '?')!s:>11}"
            f"{s.get('total_hardware_loss', '?')!s:>9}  {r.get('status')}"
        )

    print("\nmeans per label")
    for label, scores in sorted(groups.items()):
        def mean(key: str) -> str:
            values = [v for v in (number(s.get(key)) for s in scores) if v is not None]
            return f"{sum(values) / len(values):.2f}" if values else "-"

        deadly = sum(1 for s in scores if (number(s.get("fatalities")) or 0) > 0)
        print(
            f"  {label:<14} runs {len(scores):>3}   safety {mean('safety_score'):>7}   assets {mean('asset_score'):>7}"
            f"   combined {mean('combined_score'):>7}   runs with a death {deadly}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
