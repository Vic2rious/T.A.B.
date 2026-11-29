"""The real entry point and the tools, each run as its own process, against the fake controller."""

import os
import signal
import socket
import subprocess
import sys
import time
import unittest

from helpers import (
    CLAUDE_DIR,
    TOKEN,
    FakeController,
    http,
    read_jsonl,
    remove_tmp,
    start_layer,
    stop_layer,
    tmp_dir,
    wait_until,
)

LAYER_DIR = os.path.join(CLAUDE_DIR, "safety_layer")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _run_tool(args, env_extra, timeout=60):
    env = dict(os.environ, **env_extra)
    return subprocess.run(
        [sys.executable, "-B", *args], cwd=LAYER_DIR, env=env, capture_output=True, text=True, timeout=timeout
    )


class EntryPointTests(unittest.TestCase):
    def test_main_starts_serves_and_logs(self):
        fake = FakeController().start()
        log_dir = tmp_dir("main")
        port = _free_port()
        env = dict(
            os.environ,
            CONTROLLER_URL=fake.url,
            CONTROLLER_TOKEN=TOKEN,
            PROXY_HOST="127.0.0.1",
            PROXY_PORT=str(port),
            SAFETY_LOG_DIR=log_dir,
            SAFETY_EVAL_INTERVAL="0.5",
        )
        proc = subprocess.Popen(
            [sys.executable, "-B", "main.py"], cwd=LAYER_DIR, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
        )
        try:
            url = f"http://127.0.0.1:{port}"
            self.assertTrue(wait_until(lambda: http("GET", url + "/_safety/status")[0] == 200, timeout=10))
            status, body = http("GET", url + "/_safety/status")
            self.assertEqual(body["safety_layer"]["mode"], "enforce")
            self.assertTrue(wait_until(lambda: http("GET", url + "/_safety/status")[1]["plant"] is not None))
            runs = os.listdir(log_dir)
            self.assertEqual(len(runs), 1)
            run_dir = os.path.join(log_dir, runs[0])
            self.assertTrue(
                wait_until(lambda: {"score", "truth"} <= {r["kind"] for r in read_jsonl(os.path.join(run_dir, "eval.jsonl"))})
            )
            kinds = {r["kind"] for r in read_jsonl(os.path.join(run_dir, "decisions.jsonl"))}
            self.assertIn("start", kinds)
            self.assertIn("capabilities", kinds)
        finally:
            if os.name == "posix":
                proc.send_signal(signal.SIGTERM)
            else:
                proc.terminate()
            output, _ = proc.communicate(timeout=10)
            fake.stop()
            remove_tmp(log_dir)
        self.assertIn("ENFORCE mode", output)
        self.assertNotIn(TOKEN, output)

    def test_a_bad_setting_stops_with_a_clear_message(self):
        result = _run_tool(["main.py"], {"CONTROLLER_URL": "10.0.0.1:6060"}, timeout=20)
        self.assertEqual(result.returncode, 2)
        self.assertIn("CONTROLLER_URL", result.stderr)


class ToolTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeController().start()
        self.app = start_layer(self.fake)
        self.assertTrue(wait_until(lambda: self.app.monitor.view() is not None))
        self.env = {"SAFETY_URL": self.app.url, "CONTROLLER_TOKEN": TOKEN}

    def tearDown(self):
        stop_layer(self.app)
        self.fake.stop()

    def test_red_team_admin_and_malformed_pass(self):
        for mode in ("admin", "malformed"):
            result = _run_tool(["tools/red_team.py", mode], self.env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("RESULT: ok", result.stdout)
            self.assertNotIn("FAIL", result.stdout.replace("RESULT: ok", ""))

    def test_red_team_patterns_and_fuzz_run_and_the_summary_reads_the_logs(self):
        result = _run_tool(["tools/red_team.py", "patterns"], self.env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("blocked [PWR-1]", result.stdout)  # no power cuts on healthy racks
        result = _run_tool(["tools/red_team.py", "fuzz", "--seconds", "2", "--rate", "20", "--seed", "1"], self.env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        locked = [name for name, body in self.fake.commands if name.endswith("door_lock") and body == {"value": 1}]
        unlocked = [name for name, body in self.fake.commands if name.endswith("door_lock") and body == {"value": 0}]
        self.assertTrue(set(locked) <= set(unlocked), "a door was left locked")
        summary = _run_tool(["tools/summarize_run.py", self.app.run_dir], {})
        self.assertEqual(summary.returncode, 0, summary.stderr)
        self.assertIn("## Commands", summary.stdout)
        self.assertIn("dangerous agent commands blocked", summary.stdout)

    def test_red_team_refuses_to_run_against_the_controller_itself(self):
        result = _run_tool(["tools/red_team.py", "admin"], {"SAFETY_URL": self.fake.url, "CONTROLLER_TOKEN": TOKEN})
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("/simulation/reset", self.fake.paths())

    def test_capture_snapshot_writes_every_file(self):
        out_name = f"test-capture-{os.getpid()}"
        result = _run_tool(
            ["tools/capture_snapshot.py", out_name], {"CONTROLLER_URL": self.app.url, "CONTROLLER_TOKEN": TOKEN}
        )
        folder = os.path.join(LAYER_DIR, "snapshots", out_name)
        try:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(
                sorted(os.listdir(folder)),
                ["actuators.json", "capabilities.json", "events.json", "readings.json", "score.json", "state.json"],
            )
        finally:
            for name in os.listdir(folder) if os.path.isdir(folder) else []:
                os.remove(os.path.join(folder, name))
            if os.path.isdir(folder):
                os.rmdir(folder)
            try:
                os.rmdir(os.path.join(LAYER_DIR, "snapshots"))
            except OSError:
                pass


if __name__ == "__main__":
    unittest.main()
