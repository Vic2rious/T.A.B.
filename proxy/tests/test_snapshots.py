"""Replays real controller responses captured with tools/capture_snapshot.py.

Put captured folders (each with readings.json and actuators.json, plus
optionally capabilities.json and events.json) into tests/snapshots/. Every
folder found is parsed exactly as the monitor parses live responses, run
through the estimator, and every possible command is evaluated: nothing may
crash, and the basic safety invariants must hold. Without snapshots this test
is skipped.
"""

import json
import os
import unittest

from helpers import HERE
from safetylayer.client import TokenStore
from safetylayer.config import Config
from safetylayer.monitor import PlantMonitor
from safetylayer.plant import PlantSpec, Thresholds
from safetylayer.policy import SAFE_COMMANDS, Command, PolicyContext, evaluate

SNAPSHOT_DIR = os.path.join(HERE, "snapshots")


class _NullAudit:
    def write(self, *args, **kwargs):
        pass


def _load(folder, name):
    path = os.path.join(folder, name)
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _folders():
    if not os.path.isdir(SNAPSHOT_DIR):
        return []
    return sorted(
        os.path.join(SNAPSHOT_DIR, name)
        for name in os.listdir(SNAPSHOT_DIR)
        if os.path.exists(os.path.join(SNAPSHOT_DIR, name, "readings.json"))
    )


class SnapshotReplayTests(unittest.TestCase):
    def test_captured_snapshots_parse_and_decide(self):
        folders = _folders()
        if not folders:
            self.skipTest("no captured snapshots in tests/snapshots/")
        for folder in folders:
            with self.subTest(snapshot=os.path.basename(folder)):
                self._replay(folder)

    def _replay(self, folder):
        caps = _load(folder, "capabilities.json")
        spec = PlantSpec.from_capabilities(caps) if isinstance(caps, dict) else PlantSpec()
        th = Thresholds.from_spec(spec)
        monitor = PlantMonitor(None, TokenStore(), Config(), _NullAudit())
        monitor._spec, monitor._th = spec, th
        from safetylayer.estimator import Estimator

        estimator = Estimator(spec, th)
        readings, actuators = _load(folder, "readings.json"), _load(folder, "actuators.json")
        events = _load(folder, "events.json")
        view = None
        for i in range(40):  # the same plant state for 20 s
            snapshot = monitor._snapshot(readings, actuators, events if i == 0 else None, received=i * 0.5)
            self.assertIsNotNone(snapshot, "unexpected response shape")
            view = estimator.update(snapshot)
        self.assertEqual(sorted(view.racks), list(spec.racks))
        ctx = PolicyContext(view, spec, th, view.t + 0.1)
        for rack in spec.racks:
            for kind in spec.actuator_types:
                for value in (0, 1):
                    decision = evaluate(Command(f"rack{rack}-{kind}", rack, kind, value), ctx)
                    if (kind, value) in SAFE_COMMANDS:
                        self.assertTrue(decision.allow)
                    if kind == "gas_pump" and value == 1 and decision.allow:
                        self.assertEqual(view.racks[rack].occupancy, "EMPTY_VERIFIED")


if __name__ == "__main__":
    unittest.main()
