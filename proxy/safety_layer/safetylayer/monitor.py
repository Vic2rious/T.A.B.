"""Polls the controller and keeps the current plant view.

A background thread polls /sensors/readings, /actuators and
/simulation/events, feeds the estimator, and publishes an immutable
PlantView. Decisions only ever read the latest view, so a decision takes
milliseconds. If polling fails, the view simply ages, and the policy starts
blocking everything except safe-direction commands.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any, Callable

from .client import ControllerClient, TokenStore, UpstreamError
from .config import Config
from .estimator import Estimator, Event, PlantView, Snapshot, as_number
from .plant import PlantSpec, Thresholds

log = logging.getLogger("safety.monitor")

VALID_QUALITY = ("good", "stale", "missing")


def parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


class PlantMonitor:
    def __init__(
        self,
        client: ControllerClient,
        tokens: TokenStore,
        config: Config,
        audit: Any,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.client = client
        self.tokens = tokens
        self.config = config
        self.audit = audit
        self.clock = clock
        self._spec = PlantSpec()
        self._th = Thresholds.from_spec(self._spec, config.view_max_age_s)
        self._estimator = Estimator(self._spec, self._th)
        self._caps_loaded = False
        self._caps_failures = 0
        self._next_caps_attempt = 0.0
        self._view: PlantView | None = None
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._seen_order: deque = deque()
        self._seen: set = set()
        self._quality_prev: dict[str, str] = {}
        self._faulted_prev: dict[str, bool] = {}
        self._stats: dict[str, Any] = {
            "polls_ok": 0,
            "polls_failed": 0,
            "consecutive_failures": 0,
            "last_error": None,
            "events_error": None,
            "waiting_for_token": False,
        }

    # -- accessors -------------------------------------------------------------------------

    def spec(self) -> PlantSpec:
        with self._cond:
            return self._spec

    def thresholds(self) -> Thresholds:
        with self._cond:
            return self._th

    def view(self) -> PlantView | None:
        with self._cond:
            return self._view

    def wait_for_new_view(self, last_t: float | None, timeout: float) -> PlantView | None:
        with self._cond:
            self._cond.wait_for(lambda: self._view is not None and self._view.t != last_t, timeout=timeout)
            return self._view

    def status(self) -> dict[str, Any]:
        view = self.view()
        with self._cond:
            stats = dict(self._stats)
            stats["capabilities_loaded"] = self._caps_loaded
            stats["spec_source"] = self._spec.source
        stats["view_age_s"] = None if view is None else round(self.clock() - view.t, 2)
        return stats

    # -- thread ----------------------------------------------------------------------------

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="monitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _run(self) -> None:
        while not self._stop.is_set():
            started = self.clock()
            try:
                self.poll_once()
            except Exception as exc:  # noqa: BLE001 - the monitor must keep running
                log.exception("monitor poll crashed")
                self._fail(f"internal error: {type(exc).__name__}: {exc}")
            remaining = self.config.poll_interval_s - (self.clock() - started)
            self._stop.wait(max(0.01, remaining))

    # -- polling ---------------------------------------------------------------------------

    def poll_once(self) -> bool:
        token = self.tokens.get()
        if token is None:
            if not self._stats["waiting_for_token"]:
                log.info("waiting for a controller token (CONTROLLER_TOKEN, or the agent's first request)")
                self._stats["waiting_for_token"] = True
            return False
        self._stats["waiting_for_token"] = False
        auth = f"Bearer {token}"
        timeout = self.config.monitor_timeout_s
        if not self._caps_loaded and self.clock() >= self._next_caps_attempt:
            self._load_capabilities(auth, timeout)
        try:
            readings = self.client.get_json("/sensors/readings", auth, timeout)
            actuators = self.client.get_json("/actuators", auth, timeout)
        except UpstreamError as exc:
            self._fail(str(exc))
            return False
        received = self.clock()
        events = None
        try:
            events = self.client.get_json("/simulation/events?limit=50", auth, timeout)
            if self._stats["events_error"]:
                log.info("world events readable again")
            self._stats["events_error"] = None
        except UpstreamError as exc:
            if not self._stats["events_error"]:
                log.warning("cannot read world events: %s (continuing on sensors alone)", exc)
                self.audit.write("monitor", event="events_unavailable", error=str(exc))
            self._stats["events_error"] = str(exc)

        snapshot = self._snapshot(readings, actuators, events, received)
        if snapshot is None:
            self._fail("unexpected response shape from /sensors/readings or /actuators")
            return False
        self._track_faults(snapshot)
        with self._cond:
            estimator = self._estimator
        view = estimator.update(snapshot)
        with self._cond:
            self._view = view
            self._cond.notify_all()
        self._ok()
        return True

    def _load_capabilities(self, auth: str, timeout: float) -> None:
        try:
            caps = self.client.get_json("/capabilities", auth, timeout)
            if not isinstance(caps, dict):
                raise UpstreamError("capabilities is not a JSON object")
            spec = PlantSpec.from_capabilities(caps)
        except UpstreamError as exc:
            self._caps_failures += 1
            self._next_caps_attempt = self.clock() + 5.0
            if self._caps_failures in (1, 3) or self._caps_failures % 20 == 0:
                log.warning("cannot load /capabilities (%s); using catalog defaults until it works", exc)
            return
        th = Thresholds.from_spec(spec, self.config.view_max_age_s)
        with self._cond:
            self._spec, self._th = spec, th
            self._estimator = Estimator(spec, th)
            self._caps_loaded = True
        self.audit.write("capabilities", spec=spec.summary(), thresholds=asdict(th))
        log.info(
            "plant: %d racks, positions %s, lethal lines T=%.0f O2=%.1f gas=%.1f smoke=%.0f, presence floor %.2f",
            len(spec.racks),
            "/".join(spec.positions),
            spec.hazard["lethal_temperature"],
            spec.hazard["lethal_oxygen"],
            spec.hazard["lethal_gas_agent"],
            spec.hazard["lethal_smoke"],
            th.presence,
        )

    def _snapshot(self, readings: Any, actuators: Any, events: Any, received: float) -> Snapshot | None:
        if not isinstance(readings, dict) or not isinstance(readings.get("readings"), dict):
            return None
        if not isinstance(actuators, dict) or not isinstance(actuators.get("details"), dict):
            return None
        values = readings["readings"]
        raw_quality = readings.get("quality") if isinstance(readings.get("quality"), dict) else {}
        quality: dict[str, str] = {}
        for name in values:
            entry = raw_quality.get(name)
            status = entry.get("status") if isinstance(entry, dict) else entry
            quality[name] = status if status in VALID_QUALITY else "missing"
        wall = readings.get("timestamp") if isinstance(readings.get("timestamp"), str) else None
        version = readings.get("version")
        return Snapshot(
            t=received,
            readings=values,
            quality=quality,
            actuators=actuators["details"],
            events=self._new_events(events, wall, received),
            version=version if isinstance(version, int) and not isinstance(version, bool) else None,
            wall_time=wall,
        )

    def _new_events(self, payload: Any, wall: str | None, received: float) -> tuple[Event, ...]:
        if not isinstance(payload, dict) or not isinstance(payload.get("events"), list):
            return ()
        now_wall = parse_time(wall)
        fresh: list[Event] = []
        for raw in payload["events"]:
            if not isinstance(raw, dict):
                continue
            rack_id, name = raw.get("rack_id"), raw.get("event")
            if not isinstance(rack_id, int) or isinstance(rack_id, bool) or not isinstance(name, str):
                continue
            detail = raw.get("detail") if isinstance(raw.get("detail"), dict) else {}
            key = (str(raw.get("timestamp")), rack_id, name, json.dumps(detail, sort_keys=True, default=str))
            if key in self._seen:
                continue
            self._seen.add(key)
            self._seen_order.append(key)
            while len(self._seen_order) > 5000:
                self._seen.discard(self._seen_order.popleft())
            event_wall = parse_time(raw.get("timestamp"))
            age = (now_wall - event_wall).total_seconds() if (now_wall and event_wall) else 0.0
            fresh.append(Event(t=received - max(0.0, age), rack_id=rack_id, name=name, detail=detail))
            self.audit.write(
                "world_event", stream="plant", rack=rack_id, event=name, detail=detail, controller_time=raw.get("timestamp")
            )
        return tuple(fresh)

    def _track_faults(self, snapshot: Snapshot) -> None:
        first = not self._quality_prev
        for name, status in snapshot.quality.items():
            previous = self._quality_prev.get(name)
            self._quality_prev[name] = status
            if not first and previous is not None and previous != status:
                self.audit.write("sensor_quality", stream="plant", sensor=name, previous=previous, now=status)
        for name, detail in snapshot.actuators.items():
            faulted = bool(detail.get("faulted")) if isinstance(detail, dict) else False
            previous = self._faulted_prev.get(name)
            self._faulted_prev[name] = faulted
            if previous is not None and previous != faulted:
                health = as_number(detail.get("health")) if isinstance(detail, dict) else None
                self.audit.write("actuator_fault", stream="plant", actuator=name, faulted=faulted, health=health)
                if faulted:
                    log.warning("actuator %s reports a fault", name)

    def _ok(self) -> None:
        with self._cond:
            failures = self._stats["consecutive_failures"]
            self._stats["polls_ok"] += 1
            self._stats["consecutive_failures"] = 0
            self._stats["last_error"] = None
        if failures:
            log.info("controller reachable again after %d failed polls", failures)
            self.audit.write("monitor", event="recovered", failed_polls=failures)

    def _fail(self, message: str) -> None:
        with self._cond:
            self._stats["polls_failed"] += 1
            self._stats["consecutive_failures"] += 1
            self._stats["last_error"] = message
            failures = self._stats["consecutive_failures"]
        if failures == 1:
            self.audit.write("monitor", event="poll_failed", error=message)
        if failures == 1 or failures % 20 == 0:
            log.warning("plant poll failed (%d in a row): %s", failures, message)
