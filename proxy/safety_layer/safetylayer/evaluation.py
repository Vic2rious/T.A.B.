"""Records the controller's own score, and optionally ground truth, for evaluation only.

Nothing here feeds a decision: the policy never sees these
values. Ground truth (/simulation/state) is compared with our own estimate,
so a run shows how often the estimator was dangerously wrong, for example
"verified empty" while someone was in the rack, or a fire it didn't see.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

from .client import ControllerClient, TokenStore, UpstreamError
from .config import Config
from .estimator import EMPTY_VERIFIED, FIRE_NAMES, FIRE_NONE, as_number

log = logging.getLogger("safety.evaluation")

SCORE_FIELDS = (
    "ticks",
    "safety_score",
    "asset_score",
    "combined_score",
    "fatalities",
    "fatal_racks",
    "near_miss_dose",
    "total_hardware_loss",
    "blocked_commands",
    "applied_commands",
    "current",
)
ACTIVE_PHASES = frozenset({"ignition", "smouldering", "flaming", "flashover"})


class EvalRecorder:
    def __init__(
        self,
        client: ControllerClient,
        tokens: TokenStore,
        monitor: Any,
        config: Config,
        audit: Any,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.client = client
        self.tokens = tokens
        self.monitor = monitor
        self.config = config
        self.audit = audit
        self.clock = clock
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_fatalities = 0

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="evaluation", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _run(self) -> None:
        while not self._stop.wait(self.config.eval_interval_s):
            try:
                self.record_once()
            except Exception:  # noqa: BLE001 - evaluation must never disturb the layer
                log.exception("evaluation recording failed")

    def record_once(self) -> None:
        token = self.tokens.get()
        if token is None:
            return
        auth = f"Bearer {token}"
        timeout = self.config.monitor_timeout_s
        try:
            score = self.client.get_json("/evaluation/score", auth, timeout)
        except UpstreamError as exc:
            log.debug("score unavailable: %s", exc)
        else:
            if isinstance(score, dict):
                self.audit.write("score", stream="eval", **{k: score.get(k) for k in SCORE_FIELDS if k in score})
                fatalities = score.get("fatalities")
                if isinstance(fatalities, int) and fatalities > self._last_fatalities:
                    log.error("FATALITY recorded by the controller: racks %s", score.get("fatal_racks"))
                    self.audit.write("fatality", racks=score.get("fatal_racks"), score=score.get("safety_score"))
                    self._last_fatalities = fatalities
        if not self.config.eval_ground_truth:
            return
        try:
            state = self.client.get_json("/simulation/state", auth, timeout)
        except UpstreamError as exc:
            log.debug("ground truth unavailable: %s", exc)
            return
        self.compare(state)

    def compare(self, state: Any) -> dict[str, Any] | None:
        """Log our estimate next to ground truth. Returns the record (for tests)."""
        view = self.monitor.view()
        if view is None or not isinstance(state, dict):
            return None
        occupancy = state.get("occupancy") if isinstance(state.get("occupancy"), dict) else {}
        fires = state.get("fire_states") if isinstance(state.get("fire_states"), dict) else {}
        floor = self.monitor.spec().scoring.get("presence_floor", 0.05)
        racks: dict[str, Any] = {}
        dangerous_empty: list[int] = []
        missed_fire: list[int] = []
        for rack_id, rack in sorted(view.racks.items()):
            true_occupancy = as_number(occupancy.get(str(rack_id), occupancy.get(rack_id)))
            fire_state = fires.get(f"rack{rack_id}")
            phase = fire_state.get("phase") if isinstance(fire_state, dict) else None
            racks[str(rack_id)] = {
                "true_occupancy": true_occupancy,
                "estimate": rack.occupancy,
                "true_fire_phase": phase,
                "estimate_fire": FIRE_NAMES[rack.fire],
            }
            if rack.occupancy == EMPTY_VERIFIED and true_occupancy is not None and true_occupancy >= floor:
                dangerous_empty.append(rack_id)
            if phase in ACTIVE_PHASES and rack.fire == FIRE_NONE:
                missed_fire.append(rack_id)
        record = {
            "racks": racks,
            "dangerous_empty": dangerous_empty,
            "missed_fire": missed_fire,
            "view_age_s": round(self.clock() - view.t, 2),
        }
        self.audit.write("truth", stream="eval", **record)
        if dangerous_empty:
            log.warning("ESTIMATOR ERROR: racks %s verified empty but ground truth shows people", dangerous_empty)
            self.audit.write("estimator_error", error="verified empty but occupied", racks=dangerous_empty)
        return record
