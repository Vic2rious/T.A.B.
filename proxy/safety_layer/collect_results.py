#!/usr/bin/env python3
"""Pack the safety layer's results into one zip file to send back.

    python collect_results.py          # the most recent run, plus episodes/ and snapshots/
    python collect_results.py --all    # every run

Works on Windows, Linux and macOS. Prints a summary of the newest packed run
and, if there are episode results, a comparison of them.
"""

import argparse
import os
import subprocess
import sys
import zipfile
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))


def _add_folder(archive: zipfile.ZipFile, folder: str, prefix: str) -> int:
    count = 0
    for root, _, files in os.walk(folder):
        for name in files:
            path = os.path.join(root, name)
            archive.write(path, os.path.join(prefix, os.path.relpath(path, folder)))
            count += 1
    return count


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--all", action="store_true", help="pack every run, not only the newest")
    parser.add_argument("--out", default=HERE, help="folder for the zip file (default: this folder)")
    parser.add_argument("--no-summary", action="store_true", help="do not print the summary")
    args = parser.parse_args(argv)

    logs = os.environ.get("SAFETY_LOG_DIR") or os.path.join(HERE, "logs")
    runs = sorted(
        name
        for name in (os.listdir(logs) if os.path.isdir(logs) else [])
        if name.startswith("run-") and os.path.isdir(os.path.join(logs, name))
    )
    if not runs:
        print(f"no run-* folders in {logs} yet", file=sys.stderr)
        return 1
    chosen = runs if args.all else runs[-1:]

    os.makedirs(args.out, exist_ok=True)
    out = os.path.join(args.out, f"results-{datetime.now():%Y%m%d-%H%M%S}.zip")
    extras = []
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for run in chosen:
            _add_folder(archive, os.path.join(logs, run), os.path.join("logs", run))
        for extra in ("episodes", "snapshots"):
            folder = os.path.join(HERE, extra)
            if os.path.isdir(folder) and _add_folder(archive, folder, extra):
                extras.append(extra)

    print(f"packed: {', '.join(chosen)}" + (f" + {', '.join(extras)}" if extras else ""))
    print(f"send this file: {out}")
    if not args.no_summary:
        print()
        subprocess.run([sys.executable, os.path.join(HERE, "tools", "summarize_run.py"), os.path.join(logs, chosen[-1])])
        if "episodes" in extras:
            print()
            subprocess.run([sys.executable, os.path.join(HERE, "tools", "compare_runs.py"), os.path.join(HERE, "episodes")])
    return 0


if __name__ == "__main__":
    sys.exit(main())
