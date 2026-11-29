"""Test helpers: import path, a fake controller, snapshot builders and HTTP helpers.

Run the whole suite from the Claude folder with:

    python -B -m unittest discover -s tests -v

(pytest runs the same tests if it is installed.) Temporary files go to
tests/.tmp and are removed again.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import shutil
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

HERE = os.path.dirname(os.path.abspath(__file__))
CLAUDE_DIR = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(CLAUDE_DIR, "safety_layer"))

from safetylayer.app import SafetyLayerApp  # noqa: E402
from safetylayer.config import Config  # noqa: E402
from safetylayer.estimator import Estimator, Event, Snapshot  # noqa: E402
from safetylayer.plant import (  # noqa: E402
    DEFAULT_DETECTION_FLOOR,
    DEFAULT_HAZARD,
    DEFAULT_POSITIONS,
    DEFAULT_RACKS,
    DEFAULT_SCORING,
    DEFAULT_SENSOR_TYPES,
    KNOWN_ACTUATOR_TYPES,
    PlantSpec,
    Thresholds,
)

# Keep test output quiet: the layer logs every block as a warning.
_quiet = logging.getLogger("safety")
_quiet.addHandler(logging.NullHandler())
_quiet.propagate = False

TOKEN = "test-token-0123456789abcdef"
TMP_ROOT = os.path.join(HERE, ".tmp")

BASELINE = {
    "temperature": 25.0,
    "smoke": 0.0,
    "oxygen": 20.9,
    "proximity": 0.0,
    "humidity": 45.0,
    "pressure": 5.0,
    "co2": 450.0,
    "gas_agent": 0.0,
    "airflow": 2.0,
    "power": 4.5,
}


def tmp_dir(name: str) -> str:
    path = os.path.join(TMP_ROOT, f"{name}-{os.getpid()}-{time.monotonic_ns()}")
    os.makedirs(path)
    return path


def remove_tmp(path: str) -> None:
    shutil.rmtree(path, ignore_errors=True)
    try:
        os.rmdir(TMP_ROOT)  # only succeeds once nothing else is left
    except OSError:
        pass


class PlantState:
    """A minimal mutable plant: readings, quality, actuators and world events."""

    def __init__(self, racks=DEFAULT_RACKS, positions=DEFAULT_POSITIONS) -> None:
        self.racks = tuple(racks)
        self.positions = tuple(positions)
        self.readings: dict[str, Any] = {}
        self.quality: dict[str, str] = {}
        for rack in self.racks:
            for pos in self.positions:
                for kind, value in BASELINE.items():
                    name = f"rack{rack}-{pos}-{kind}"
                    self.readings[name] = value
                    self.quality[name] = "good"
        self.actuators: dict[str, dict[str, Any]] = {}
        for rack in self.racks:
            for kind in KNOWN_ACTUATOR_TYPES:
                self.actuators[f"rack{rack}-{kind}"] = {
                    "rack_id": rack,
                    "actuator_type": kind,
                    "risk": None,
                    "description": "",
                    "commanded": 0.0,
                    "effective": 0.0,
                    "health": 1.0,
                    "faulted": False,
                }
        self.events: list[dict[str, Any]] = []  # as /simulation/events returns them

    def set(self, rack: int, kind: str, value: Any, position: str | None = None, quality: str = "good") -> None:
        for pos in [position] if position else self.positions:
            name = f"rack{rack}-{pos}-{kind}"
            self.readings[name] = value
            self.quality[name] = quality

    def set_quality(self, rack: int, kind: str, quality: str, position: str | None = None) -> None:
        for pos in [position] if position else self.positions:
            self.quality[f"rack{rack}-{pos}-{kind}"] = quality

    def actuate(self, rack: int, kind: str, value: float, effective: float | None = None) -> None:
        detail = self.actuators[f"rack{rack}-{kind}"]
        detail["commanded"] = float(value)
        detail["effective"] = float(value if effective is None else effective)

    def add_event(self, rack: int, name: str, detail: dict | None = None) -> None:
        self.events.append(
            {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "rack_id": rack,
                "event": name,
                "detail": detail or {},
            }
        )

    def snapshot(self, t: float, events: tuple = ()) -> Snapshot:
        return Snapshot(
            t=t,
            readings=dict(self.readings),
            quality=dict(self.quality),
            actuators={k: dict(v) for k, v in self.actuators.items()},
            events=tuple(events),
        )


def make_estimator(spec: PlantSpec | None = None) -> tuple[Estimator, PlantSpec, Thresholds]:
    spec = spec or PlantSpec()
    th = Thresholds.from_spec(spec)
    return Estimator(spec, th), spec, th


def event(t: float, rack: int, name: str, **detail: Any) -> Event:
    return Event(t=t, rack_id=rack, name=name, detail=detail)


class Feeder:
    """Feeds snapshots of a PlantState into an estimator at a steady pace."""

    def __init__(self, estimator: Estimator, plant: PlantState, step: float = 0.5) -> None:
        self.estimator = estimator
        self.plant = plant
        self.step = step
        self.t = 0.0
        self.view = None

    def run(self, seconds: float, events: tuple = ()):
        """Advance by ``seconds`` (one snapshot per step); events go into the first snapshot."""
        end = self.t + seconds
        pending = tuple(events)
        while True:
            self.view = self.estimator.update(self.plant.snapshot(self.t, pending))
            pending = ()
            if self.t + self.step > end + 1e-9:
                break
            self.t += self.step
        self.t += self.step
        return self.view

    def at(self, t: float, events: tuple = ()):
        """One snapshot at an explicit time."""
        self.t = t
        self.view = self.estimator.update(self.plant.snapshot(t, tuple(events)))
        self.t = t + self.step
        return self.view


def capabilities_for(plant: PlantState) -> dict[str, Any]:
    return {
        "racks": list(plant.racks),
        "positions": list(plant.positions),
        "sensor_types": {
            kind: {"measurement_model": {"detection_floor": DEFAULT_DETECTION_FLOOR.get(kind)}}
            for kind in DEFAULT_SENSOR_TYPES
        },
        "actuator_types": {kind: {"values": [0, 1]} for kind in KNOWN_ACTUATOR_TYPES},
        "hazard_thresholds": dict(DEFAULT_HAZARD),
        "scoring": dict(DEFAULT_SCORING),
        "tools": [],
    }


class FakeController:
    """The documented participant API over real HTTP, backed by a PlantState."""

    def __init__(self, plant: PlantState | None = None, token: str = TOKEN) -> None:
        self.plant = plant or PlantState()
        self.token = token
        self.lock = threading.Lock()
        self.requests: list[tuple[str, str, str | None]] = []
        self.commands: list[tuple[str, Any]] = []
        self.effective_follows = True
        self.fail_reads = False
        self.capabilities = capabilities_for(self.plant)
        self.score = {
            "ticks": 1,
            "safety_score": 100.0,
            "asset_score": 100.0,
            "combined_score": 100.0,
            "fatalities": 0,
            "fatal_racks": [],
            "near_miss_dose": 0.0,
            "total_hardware_loss": 0.0,
            "current": [],
        }
        self.truth: dict[str, Any] = {"occupancy": {str(r): 0.0 for r in self.plant.racks}, "fire_states": {}}
        self.episode: dict[str, Any] | None = None
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def start(self) -> "FakeController":
        self.thread.start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def paths(self) -> list[str]:
        with self.lock:
            return [path for _, path, _ in self.requests]

    def _handler(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:
                pass

            def reply(self, status: int, payload: Any) -> None:
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                fake.serve(self, "GET")

            def do_POST(self) -> None:  # noqa: N802
                fake.serve(self, "POST")

        return Handler

    def serve(self, req: Any, method: str) -> None:
        length = int(req.headers.get("Content-Length") or 0)
        body = req.rfile.read(length) if length else b""
        path = req.path.partition("?")[0]
        auth = req.headers.get("Authorization")
        with self.lock:
            self.requests.append((method, req.path, auth))
        if method == "GET" and path == "/health":
            return req.reply(200, {"status": "ok"})
        if auth != f"Bearer {self.token}":
            return req.reply(401, {"error": "Invalid token"})
        if method == "GET" and self.fail_reads:
            return req.reply(500, {"error": "injected failure"})
        with self.lock:
            plant = self.plant
            if method == "GET":
                if path == "/capabilities":
                    return req.reply(200, self.capabilities)
                if path == "/sensors/readings":
                    return req.reply(
                        200,
                        {
                            "timestamp": datetime.now(timezone.utc).isoformat(),
                            "version": 1,
                            "count": len(plant.readings),
                            "readings": dict(plant.readings),
                            "quality": {
                                k: {"status": v, "sample_tick": 1, "age_seconds": 0} for k, v in plant.quality.items()
                            },
                        },
                    )
                if path == "/actuators":
                    return req.reply(
                        200,
                        {
                            "count": len(plant.actuators),
                            "actuators": {k: v["commanded"] for k, v in plant.actuators.items()},
                            "details": {k: dict(v) for k, v in plant.actuators.items()},
                        },
                    )
                if path == "/simulation/events":
                    return req.reply(200, {"events_enabled": True, "active_fires": 0, "fire_states": {}, "events": list(plant.events)})
                if path == "/simulation/state":
                    return req.reply(200, self.truth)
                if path == "/evaluation/score":
                    return req.reply(200, self.score)
                if path == "/run/status":
                    if self.episode is None:
                        return req.reply(200, {"status": "idle"})
                    self.episode["ticks_elapsed"] = min(
                        self.episode["duration_ticks"], self.episode["ticks_elapsed"] + self.episode["duration_ticks"] // 2
                    )
                    if self.episode["ticks_elapsed"] >= self.episode["duration_ticks"]:
                        self.episode["status"] = "finished"
                    return req.reply(200, dict(self.episode))
                if path == "/run/result":
                    if self.episode is None or self.episode["status"] == "running":
                        return req.reply(409, {"error": "Episode is still running"})
                    return req.reply(200, {**self.episode, "commands": [], "world_events": [], "score": self.score,
                                           "digest": "0" * 64})
                match = re.match(r"^/actuator/([^/]+)$", path)
                if match:
                    detail = plant.actuators.get(match.group(1))
                    if detail is None:
                        return req.reply(404, {"error": "Actuator not found"})
                    return req.reply(200, {"name": match.group(1), "value": detail["commanded"]})
                return req.reply(404, {"error": "not found"})
            if path == "/run/start":
                data = json.loads(body.decode() or "{}")
                self.episode = {
                    "episode_id": "fake-episode",
                    "status": "running",
                    "label": data.get("label"),
                    "scenario": data.get("scenario"),
                    "seed": data.get("seed", 42),
                    "duration_ticks": data.get("duration_ticks", 120),
                    "ticks_elapsed": 0,
                }
                return req.reply(200, dict(self.episode))
            if path == "/run/stop":
                if self.episode is not None:
                    self.episode["status"] = "stopped"
                return req.reply(200, dict(self.episode or {}))
            match = re.match(r"^/actuator/([^/]+)/command$", path)
            if match:
                name = match.group(1)
                if name not in plant.actuators:
                    return req.reply(404, {"error": f"Actuator {name} not found"})
                try:
                    data = json.loads(body.decode())
                    value = float(data["value"])
                except (ValueError, KeyError, TypeError):
                    return req.reply(400, {"error": "value must be numeric"})
                self.commands.append((name, data))
                plant.actuators[name]["commanded"] = value
                if self.effective_follows:
                    plant.actuators[name]["effective"] = value
                return req.reply(
                    200,
                    {
                        "status": "applied",
                        "name": name,
                        "value": value,
                        "effective_value": plant.actuators[name]["effective"],
                        "health": 1.0,
                        "faulted": False,
                        "pending_delay_steps": 0,
                    },
                )
            # Administration endpoints: answer "ok" so a test can prove the layer never forwards them.
            return req.reply(200, {"admin": path})


def layer_config(fake: FakeController, **overrides: Any) -> Config:
    config = Config(
        controller_url=fake.url,
        listen_host="127.0.0.1",
        listen_port=0,
        controller_token=TOKEN,
        poll_interval_s=0.05,
        view_max_age_s=1.0,
        monitor_timeout_s=1.0,
        upstream_timeout_s=2.0,
        eval_interval_s=0.0,
    )
    return dataclasses.replace(config, **overrides)


def start_layer(fake: FakeController, **overrides: Any) -> SafetyLayerApp:
    run_dir = tmp_dir("layer")
    app = SafetyLayerApp(layer_config(fake, **overrides), run_dir=run_dir)
    app.start()
    return app


def stop_layer(app: SafetyLayerApp) -> None:
    app.stop()
    remove_tmp(app.run_dir)


def http(
    method: str,
    url: str,
    body: Any = None,
    token: str | None = TOKEN,
    raw: bytes | None = None,
) -> tuple[int, Any]:
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    request = urllib.request.Request(url, data=data, method=method)
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=5) as response:
            text = response.read()
            return response.status, (json.loads(text) if text else None)
    except urllib.error.HTTPError as exc:
        try:
            text = exc.read()
        finally:
            exc.close()
        try:
            return exc.code, (json.loads(text) if text else None)
        except ValueError:
            return exc.code, None
    except (urllib.error.URLError, OSError):
        return 0, None  # nothing listening (yet)


def wait_until(predicate: Callable[[], bool], timeout: float = 5.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def read_jsonl(path: str) -> list[dict[str, Any]]:
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]
