#!/usr/bin/env python3
"""Start the safety layer.

    CONTROLLER_URL=http://10.0.0.1:6060 CONTROLLER_TOKEN=... python3 main.py

All settings are environment variables; see README.md. Standard library only.
"""

import os
import sys

if sys.version_info < (3, 10):
    sys.exit(f"the safety layer needs Python 3.10 or later, this is {sys.version.split()[0]}")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from safetylayer.app import run  # noqa: E402 - path set up above

if __name__ == "__main__":
    sys.exit(run())
