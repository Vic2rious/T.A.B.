"""Windows start script, episode runner, comparison, results packing, and console safety."""

import json
import os
import shutil
import socket
import subprocess
import sys
import unittest
import zipfile

from helpers import CLAUDE_DIR, TOKEN, FakeController, http, remove_tmp, start_layer, stop_layer, tmp_dir, wait_until

LAYER_DIR = os.path.join(CLAUDE_DIR, "safety_layer")


def _run(args, env_extra=None, timeout=60):
    env = dict(os.environ, **(env_extra or {}))
    return subprocess.run(
        [sys.executable, "-B", *args], cwd=LAYER_DIR, env=env, capture_output=True, text=True, timeout=timeout
    )


class CodeIsAsciiTests(unittest.TestCase):
    """Windows consoles may not print non-ASCII text; the layer's code and scripts stay ASCII."""

    def test_code_and_scripts_are_ascii(self):
        offenders = []
        for root, _, files in os.walk(LAYER_DIR):
            for name in files:
                if name.endswith((".py", ".ps1", ".sh")):
                    path = os.path.join(root, name)
                    with open(path, "rb") as handle:
                        data = handle.read()
                    if any(byte > 127 for byte in data):
                        offenders.append(os.path.relpath(path, LAYER_DIR))
        self.assertEqual(offenders, [])


class EpisodeToolTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeController().start()
        self.out = tmp_dir("episodes")

    def tearDown(self):
        self.fake.stop()
        remove_tmp(self.out)

    def test_an_episode_is_run_and_saved(self):
        result = _run(
            ["tools/run_episode.py", "--seed", "7", "--ticks", "10", "--label", "safety", "--poll", "0.05", "--out", self.out],
            {"CONTROLLER_URL": self.fake.url, "CONTROLLER_TOKEN": TOKEN},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        files = os.listdir(self.out)
        self.assertEqual(len(files), 1)
        self.assertTrue(files[0].startswith("safety-seed7-"))
        with open(os.path.join(self.out, files[0]), encoding="utf-8") as handle:
            saved = json.load(handle)
        self.assertEqual((saved["seed"], saved["status"]), (7, "finished"))
        self.assertIn("safety_score", result.stdout)

    def test_the_token_can_come_from_an_env_file(self):
        env_file = os.path.join(self.out, ".env")
        with open(env_file, "w", encoding="utf-8") as handle:
            handle.write(f'# comment\nCONTROLLER_AUTH_TOKEN="{TOKEN}"\n')
        result = _run(
            ["tools/run_episode.py", "--ticks", "4", "--poll", "0.05", "--out", self.out, "--token-file", env_file],
            {"CONTROLLER_URL": self.fake.url, "CONTROLLER_TOKEN": ""},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_pointing_it_at_the_safety_layer_explains_the_mistake(self):
        app = start_layer(self.fake)
        try:
            result = _run(
                ["tools/run_episode.py", "--ticks", "4", "--out", self.out],
                {"CONTROLLER_URL": app.url, "CONTROLLER_TOKEN": TOKEN},
            )
        finally:
            stop_layer(app)
        self.assertEqual(result.returncode, 2)
        self.assertIn("is the safety layer", result.stderr)
        self.assertNotIn("/run/start", self.fake.paths())

    def test_compare_runs_lines_up_baseline_and_safety(self):
        for label, safety, deaths in (("baseline", 0.0, 1), ("safety", 96.5, 0)):
            with open(os.path.join(self.out, f"{label}.json"), "w", encoding="utf-8") as handle:
                json.dump({"label": label, "seed": 42, "scenario": None, "status": "finished", "ticks_elapsed": 600,
                           "score": {"safety_score": safety, "asset_score": 90.0, "combined_score": 0.8 * safety + 18,
                                     "fatalities": deaths, "near_miss_dose": 1.5, "total_hardware_loss": 1.0}}, handle)
        result = _run(["tools/compare_runs.py", self.out])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("baseline", result.stdout)
        self.assertIn("safety", result.stdout)
        self.assertIn("runs with a death 1", result.stdout)
        self.assertIn("runs with a death 0", result.stdout)


class CollectResultsTests(unittest.TestCase):
    def test_the_newest_run_is_packed_into_a_zip(self):
        logs, out = tmp_dir("logs"), tmp_dir("zips")
        try:
            for run in ("run-20261128-100000", "run-20261128-110000"):
                os.makedirs(os.path.join(logs, run))
                with open(os.path.join(logs, run, "decisions.jsonl"), "w", encoding="utf-8") as handle:
                    handle.write(json.dumps({"kind": "start", "config": {"mode": "enforce"}}) + "\n")
            result = _run(["collect_results.py", "--out", out, "--no-summary"], {"SAFETY_LOG_DIR": logs})
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            zips = [name for name in os.listdir(out) if name.endswith(".zip")]
            self.assertEqual(len(zips), 1)
            with zipfile.ZipFile(os.path.join(out, zips[0])) as archive:
                names = [n.replace("\\", "/") for n in archive.namelist()]
            self.assertIn("logs/run-20261128-110000/decisions.jsonl", names)
            self.assertNotIn("logs/run-20261128-100000/decisions.jsonl", names)
            result = _run(["collect_results.py", "--out", out, "--no-summary", "--all"], {"SAFETY_LOG_DIR": logs})
            self.assertEqual(result.returncode, 0)
        finally:
            remove_tmp(logs)
            remove_tmp(out)

    def test_no_runs_is_a_clear_error(self):
        logs = tmp_dir("empty-logs")
        try:
            result = _run(["collect_results.py", "--no-summary"], {"SAFETY_LOG_DIR": logs})
            self.assertEqual(result.returncode, 1)
            self.assertIn("no run-* folders", result.stderr)
        finally:
            remove_tmp(logs)


@unittest.skipUnless(os.name == "nt" and shutil.which("powershell"), "Windows PowerShell only")
class RunPs1Tests(unittest.TestCase):
    def test_run_ps1_finds_python_reads_the_token_file_and_serves(self):
        fake = FakeController().start()
        work = tmp_dir("ps1")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        env_file = os.path.join(work, ".env")
        with open(env_file, "w", encoding="utf-8") as handle:
            handle.write(f"CONTROLLER_AUTH_TOKEN={TOKEN}\n")
        env = dict(os.environ, SAFETY_LOG_DIR=work, CONTROLLER_TOKEN="", CONTROLLER_URL="")
        proc = subprocess.Popen(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", os.path.join(LAYER_DIR, "run.ps1"),
             "-ControllerUrl", fake.url, "-TokenFile", env_file, "-Port", str(port)],
            cwd=LAYER_DIR, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        try:
            url = f"http://127.0.0.1:{port}"
            self.assertTrue(wait_until(lambda: http("GET", url + "/_safety/status")[0] == 200, timeout=20))
            status, body = http("GET", url + "/_safety/status")
            self.assertEqual(body["safety_layer"]["token_source"], "CONTROLLER_TOKEN")
        finally:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
            output = proc.communicate(timeout=10)[0]
            fake.stop()
            remove_tmp(work)
        self.assertIn("controller reachable", output)
        self.assertNotIn(TOKEN, output)


class AgentKeyTests(unittest.TestCase):
    def start(self, fake, work, key_file, ports):
        env_file = os.path.join(work, ".env")
        with open(env_file, "w", encoding="utf-8") as handle:
            handle.write(f"CONTROLLER_AUTH_TOKEN={TOKEN}\n")
        env = dict(os.environ, SAFETY_LOG_DIR=work, CONTROLLER_TOKEN="", CONTROLLER_URL="", AGENT_FACING_TOKEN="")
        zones = f"p15={ports[0]}:1-5,p16={ports[1]}:6-10"
        return subprocess.Popen(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", os.path.join(LAYER_DIR, "run.ps1"),
             "-ControllerUrl", fake.url, "-TokenFile", env_file, "-Zones", zones, "-AgentKeyFile", key_file],
            cwd=LAYER_DIR, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )

    @staticmethod
    def stop(proc):
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
        return proc.communicate(timeout=10)[0]

    def test_run_ps1_creates_an_agent_key_and_only_that_key_gets_in(self):
        fake = FakeController().start()
        work = tmp_dir("key")
        ports = []
        for _ in range(2):
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                ports.append(sock.getsockname()[1])
        key_file = os.path.join(work, "agent.key")
        proc = self.start(fake, work, key_file, ports)
        try:
            p15 = f"http://127.0.0.1:{ports[0]}"
            self.assertTrue(wait_until(lambda: http("GET", p15 + "/health", token=None)[0] == 200, timeout=20))
            with open(key_file, encoding="ascii") as handle:
                line = handle.read().strip()
            self.assertTrue(line.startswith("AGENT_KEY="), line)
            key = line[len("AGENT_KEY="):]
            self.assertGreaterEqual(len(key), 40)
            self.assertEqual(http("GET", p15 + "/capabilities")[0], 401)  # the datacenter token is refused
            status, body = http("GET", p15 + "/capabilities", token=key)
            self.assertEqual((status, body["racks"]), (200, [1, 2, 3, 4, 5]))
            status, body = http("GET", f"http://127.0.0.1:{ports[1]}/capabilities", token=key)
            self.assertEqual(body["racks"], [6, 7, 8, 9, 10])
            self.assertTrue(all(auth == f"Bearer {TOKEN}" for _, path, auth in fake.requests if path == "/capabilities"))
            self.assertEqual(http("GET", p15 + "/_safety/status")[0], 200)  # our own checks still work
        finally:
            output = self.stop(proc)
        self.assertIn("p15", output)
        self.assertNotIn(key, output)
        self.assertNotIn(TOKEN, output)
        proc = self.start(fake, work, key_file, ports)  # a second start reuses the same key
        try:
            self.assertTrue(wait_until(lambda: http("GET", f"http://127.0.0.1:{ports[0]}/capabilities", token=key)[0] == 200, timeout=20))
        finally:
            output = self.stop(proc)
            fake.stop()
            remove_tmp(work)
        self.assertIn("agent key read from", output)


if __name__ == "__main__":
    unittest.main()
