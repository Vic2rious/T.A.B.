#!/usr/bin/env bash
# Pack the safety layer's results into one zip file to send back (Linux/macOS wrapper).
#
#   bash collect_results.sh          # the most recent run, plus episodes/ and snapshots/
#   bash collect_results.sh --all    # every run
#
# The work is done by collect_results.py, which also runs on Windows.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "${PYTHON:-python3}" "$HERE/collect_results.py" "$@"
