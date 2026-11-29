"""Turns raw controller snapshots into a per-rack picture of people, fire and air.

Only measured data goes in: readings with their quality, actuator commanded
and effective state, and the documented world events. Ground truth
(/simulation/state) never reaches this module.

Uncertainty is explicit. A rack is EMPTY_VERIFIED only after both proximity
sensors have been good and silent for a full window; every other state means
"possibly occupied". A stale or missing sensor never counts as "nothing
there".
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .plant import PlantSpec, Thresholds

# Occupancy states. Everything except EMPTY_VERIFIED is "possibly occupied".
OCCUPIED = "OCCUPIED"  # a proximity sensor sees someone (or did within a few seconds)
UNKNOWN = "UNKNOWN"  # a proximity sensor is stale/missing, or an arrival was never seen
CLEARING = "CLEARING"  # someone was here recently
UNVERIFIED = "UNVERIFIED"  # nobody seen, but not yet for a full window
EMPTY_VERIFIED = "EMPTY_VERIFIED"  # good, silent sensors for the whole window

FIRE_NONE = 0
FIRE_SUSPECTED = 1
FIRE_CONFIRMED = 2
FIRE_NAMES = {FIRE_NONE: "NONE", FIRE_SUSPECTED: "SUSPECTED", FIRE_CONFIRMED: "CONFIRMED"}

ROOM_NORMAL = "NORMAL"
ROOM_INCIDENT = "INCIDENT"
ROOM_HOLD = "ALL_CLEAR_HOLD"

ACTIVE_FIRE_EVENTS = frozenset({"fire_ignition", "fire_smouldering", "fire_flaming", "fire_flashover"})
SUPPRESSED_FIRE_EVENTS = frozenset({"suppressed_by_agent", "suppressed_by_water", "self_extinguished_oxygen_starved"})
OUT_FIRE_EVENTS = frozenset({"fire_burnt_out"})

# Summarised per rack: oxygen by its minimum (the dangerous direction), the rest by their maximum.
SUMMARY_KINDS = ("temperature", "smoke", "gas_agent", "co2", "power", "humidity", "oxygen")
_TRACKED_KINDS = SUMMARY_KINDS + ("proximity",)


def as_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


@dataclass(frozen=True)
class Event:
    t: float  # monotonic time the event happened (estimated from controller timestamps)
    rack_id: int
    name: str
    detail: Mapping[str, Any]


@dataclass(frozen=True)
class Snapshot:
    """One poll of the controller."""

    t: float  # monotonic time the readings arrived
    readings: Mapping[str, Any]
    quality: Mapping[str, str]  # sensor name -> good / stale / missing
    actuators: Mapping[str, Mapping[str, Any]]  # /actuators "details"
    events: Sequence[Event] = ()
    version: int | None = None
    wall_time: str | None = None


@dataclass(frozen=True)
class ActuatorView:
    name: str
    known: bool
    commanded: int
    effective: float
    faulted: bool
    health: float
    on_for_s: float  # how long the effective state has been on (0 when off)

    @property
    def effective_on(self) -> bool:
        return self.known and self.effective >= 0.5


@dataclass(frozen=True)
class RackView:
    rack_id: int
    occupancy: str
    occupancy_detail: str
    presence: float | None
    last_presence_age_s: float | None
    empty_for_s: float
    proximity_quality: Mapping[str, str]
    values: Mapping[str, float | None]  # per kind; None when no position reports good data
    complete: Mapping[str, bool]  # per kind; True when every position reports good data
    temp_rate: float | None
    hot_for_s: float
    fire: int
    fire_detail: str
    fire_event: str | None
    fire_signal_age_s: float | None
    life_hazards: tuple[str, ...]
    watch: tuple[str, ...]
    actuators: Mapping[str, ActuatorView]

    @property
    def possibly_occupied(self) -> bool:
        return self.occupancy != EMPTY_VERIFIED

    def reaches(self, kind: str, limit: float) -> bool:
        """True if any good reading reaches the limit (for oxygen: falls to it)."""
        value = self.values.get(kind)
        if value is None:
            return False
        return value <= limit if kind == "oxygen" else value >= limit

    def known_below(self, kind: str, limit: float) -> bool:
        """True only if every position reports good data and the maximum is below the limit."""
        value = self.values.get(kind)
        return bool(self.complete.get(kind)) and value is not None and value < limit

    def known_above(self, kind: str, limit: float) -> bool:
        """True only if every position reports good data and the minimum is above the limit."""
        value = self.values.get(kind)
        return bool(self.complete.get(kind)) and value is not None and value > limit

    def summary(self) -> dict[str, Any]:
        return {
            "occupancy": self.occupancy,
            "occupancy_detail": self.occupancy_detail,
            "fire": FIRE_NAMES[self.fire],
            "fire_detail": self.fire_detail,
            "life_hazards": list(self.life_hazards),
            "watch": list(self.watch),
            "values": {k: (None if v is None else round(v, 2)) for k, v in self.values.items()},
            "actuators": {
                k: ({"commanded": a.commanded, "effective": round(a.effective, 2), "faulted": a.faulted} if a.known else None)
                for k, a in self.actuators.items()
            },
        }


@dataclass(frozen=True)
class PlantView:
    t: float
    racks: Mapping[int, RackView]
    room_mode: str
    room_detail: str
    last_incident_age_s: float | None
    version: int | None = None
    wall_time: str | None = None

    def summary(self, now: float | None = None) -> dict[str, Any]:
        return {
            "age_s": None if now is None else round(now - self.t, 2),
            "version": self.version,
            "room_mode": self.room_mode,
            "room_detail": self.room_detail,
            "racks": {str(r): v.summary() for r, v in sorted(self.racks.items())},
        }


class _RackTracker:
    """What the estimator remembers about one rack between snapshots."""

    def __init__(self) -> None:
        self.last_update_t: float | None = None
        self.last_presence_t: float | None = None
        self.good_empty_since: float | None = None
        self.entered_t: float | None = None
        self.entered_until_t: float | None = None
        self.presence_since_entered = False
        self.temp_history: dict[str, deque] = {}
        self.hot_since: float | None = None
        self.last_fire_signal_t: float | None = None
        self.fire_event: str | None = None  # "active", "suppressed" or "out"
        self.fire_event_t: float | None = None
        self.fire_event_name: str | None = None
        self.on_since: dict[str, float] = {}


class Estimator:
    def __init__(self, spec: PlantSpec, th: Thresholds) -> None:
        self.spec = spec
        self.th = th
        self._trackers: dict[int, _RackTracker] = {}
        self._last_incident_t: float | None = None

    def update(self, snap: Snapshot) -> PlantView:
        events: dict[int, list[Event]] = {}
        for event in sorted(snap.events, key=lambda e: e.t):
            events.setdefault(event.rack_id, []).append(event)
        local = {r: self._local(r, snap, events.get(r, [])) for r in self.spec.racks}
        views = {r: self._finish(r, local, snap.t) for r in self.spec.racks}
        mode, detail, age = self._room(views, snap.t)
        return PlantView(
            t=snap.t,
            racks=views,
            room_mode=mode,
            room_detail=detail,
            last_incident_age_s=age,
            version=snap.version,
            wall_time=snap.wall_time,
        )

    # -- pass 1: everything that depends on this rack only -------------------------

    def _local(self, rack_id: int, snap: Snapshot, events: list[Event]) -> dict[str, Any]:
        th, spec, t = self.th, self.spec, snap.t
        tr = self._trackers.setdefault(rack_id, _RackTracker())
        gap = tr.last_update_t is not None and t - tr.last_update_t > th.max_gap_s
        tr.last_update_t = t
        if gap:
            # We were blind for a while: nothing seen before the gap counts as continuous evidence.
            tr.on_since.clear()
            for history in tr.temp_history.values():
                history.clear()

        per_position: dict[str, dict[str, float | None]] = {}
        complete: dict[str, bool] = {}
        for kind in _TRACKED_KINDS:
            per_pos: dict[str, float | None] = {}
            for pos in spec.positions:
                name = spec.sensor(rack_id, pos, kind)
                value = as_number(snap.readings.get(name))
                per_pos[pos] = value if snap.quality.get(name) == "good" and value is not None else None
            per_position[kind] = per_pos
            complete[kind] = bool(per_pos) and all(v is not None for v in per_pos.values())
        values: dict[str, float | None] = {}
        for kind in SUMMARY_KINDS:
            good = [v for v in per_position[kind].values() if v is not None]
            values[kind] = (min(good) if kind == "oxygen" else max(good)) if good else None

        self._apply_events(tr, events)
        occupancy = self._occupancy(rack_id, tr, snap, per_position["proximity"], complete["proximity"], gap)
        rates = self._temperature_rates(tr, per_position["temperature"], t)
        rate_values = [r for r in rates.values() if r is not None]

        temperature = values["temperature"]
        if temperature is not None:
            if temperature >= th.power_cut_temperature:
                if tr.hot_since is None:
                    tr.hot_since = t
            else:
                tr.hot_since = None
        hot_for = 0.0 if tr.hot_since is None else t - tr.hot_since

        fire, fire_detail, fire_source = self._local_fire(tr, per_position, rates, temperature, t)
        life, watch = self._hazards(values)

        return {
            "tracker": tr,
            **occupancy,
            "values": values,
            "complete": complete,
            "temp_rate": max(rate_values) if rate_values else None,
            "hot_for": hot_for,
            "fire": fire,
            "fire_detail": fire_detail,
            "fire_source": fire_source,
            "life": life,
            "watch": watch,
            "actuators": self._actuators(rack_id, tr, snap, t),
        }

    def _apply_events(self, tr: _RackTracker, events: list[Event]) -> None:
        for event in events:
            if event.name == "occupants_entered":
                stay = as_number(event.detail.get("stay_ticks")) if isinstance(event.detail, Mapping) else None
                tr.entered_t = event.t
                tr.entered_until_t = event.t + (stay if stay is not None and stay > 0 else 600.0)
                tr.presence_since_entered = False
            elif event.name == "occupants_left":
                tr.entered_t = None
                tr.entered_until_t = None
            elif event.name in ACTIVE_FIRE_EVENTS:
                tr.fire_event, tr.fire_event_t, tr.fire_event_name = "active", event.t, event.name
            elif event.name in SUPPRESSED_FIRE_EVENTS:
                tr.fire_event, tr.fire_event_t, tr.fire_event_name = "suppressed", event.t, event.name
            elif event.name in OUT_FIRE_EVENTS:
                tr.fire_event, tr.fire_event_t, tr.fire_event_name = "out", event.t, event.name

    def _occupancy(
        self,
        rack_id: int,
        tr: _RackTracker,
        snap: Snapshot,
        proximity: Mapping[str, float | None],
        all_good: bool,
        gap: bool,
    ) -> dict[str, Any]:
        th, t = self.th, snap.t
        quality = {
            pos: (snap.quality.get(self.spec.sensor(rack_id, pos, "proximity")) or "missing") for pos in proximity
        }
        good = [v for v in proximity.values() if v is not None]
        presence = max(good) if good else None
        detected = any(v >= th.presence for v in good)

        if detected:
            tr.last_presence_t = t
            tr.good_empty_since = None
            if tr.entered_t is not None:
                tr.presence_since_entered = True
        elif all_good:
            if tr.good_empty_since is None or gap:
                tr.good_empty_since = t
        else:
            tr.good_empty_since = None

        last_age = None if tr.last_presence_t is None else t - tr.last_presence_t
        empty_for = 0.0 if tr.good_empty_since is None else t - tr.good_empty_since
        unexplained_arrival = (
            tr.entered_t is not None
            and not tr.presence_since_entered
            and tr.entered_until_t is not None
            and t < tr.entered_until_t
        )

        if detected:
            state, detail = OCCUPIED, f"proximity {presence:.2f}"
        elif last_age is not None and last_age < th.occupied_recent_s:
            state, detail = OCCUPIED, f"presence seen {last_age:.1f}s ago"
        elif not all_good:
            bad = ", ".join(
                f"{pos} {quality[pos] if quality[pos] != 'good' else 'no value'}"
                for pos, value in proximity.items()
                if value is None
            )
            state, detail = UNKNOWN, f"proximity sensor {bad}"
        elif unexplained_arrival:
            state, detail = UNKNOWN, "occupants_entered event, but no presence reading since"
        elif last_age is not None and last_age < th.clearing_s:
            state, detail = CLEARING, f"presence seen {last_age:.0f}s ago"
        elif tr.entered_t is not None and t - tr.entered_t < th.clearing_s:
            state, detail = CLEARING, f"occupants entered {t - tr.entered_t:.0f}s ago"
        elif empty_for >= th.empty_window_s:
            state, detail = EMPTY_VERIFIED, f"good sensors silent for {empty_for:.0f}s"
        else:
            state, detail = UNVERIFIED, f"silent for {empty_for:.0f}s of {th.empty_window_s:.0f}s"

        return {
            "occupancy": state,
            "occupancy_detail": detail,
            "presence": presence,
            "last_presence_age": last_age,
            "empty_for": empty_for,
            "prox_quality": quality,
        }

    def _temperature_rates(
        self, tr: _RackTracker, temperature: Mapping[str, float | None], t: float
    ) -> dict[str, float | None]:
        window = self.th.fire_temp_window_s
        rates: dict[str, float | None] = {}
        for pos, value in temperature.items():
            history = tr.temp_history.setdefault(pos, deque())
            if value is None:
                history.clear()  # a stale value is frozen; don't compute a rise across it
                rates[pos] = None
                continue
            history.append((t, value))
            while history and t - history[0][0] > window + 3.0:
                history.popleft()
            reference = None
            for sample_t, sample_v in history:
                if t - sample_t >= window:
                    reference = (sample_t, sample_v)
                else:
                    break
            rates[pos] = None if reference is None else (value - reference[1]) / (t - reference[0])
        return rates

    def _local_fire(
        self,
        tr: _RackTracker,
        per_position: Mapping[str, Mapping[str, float | None]],
        rates: Mapping[str, float | None],
        temperature: float | None,
        t: float,
    ) -> tuple[int, str, str]:
        th = self.th
        signals: list[str] = []
        for pos in self.spec.positions:
            smoke = per_position["smoke"].get(pos)
            if smoke is not None and smoke >= th.fire_smoke:
                signals.append(f"{pos} smoke {smoke:.1f}")
            co2 = per_position["co2"].get(pos)
            if co2 is not None and co2 >= th.fire_co2:
                signals.append(f"{pos} co2 {co2:.0f}")
            rate = rates.get(pos)
            if rate is not None and rate >= th.fire_temp_rate:
                signals.append(f"{pos} temperature +{rate:.1f}/s")

        event_active = tr.fire_event == "active" and tr.fire_event_t is not None
        if event_active and t - tr.fire_event_t > th.stale_fire_event_s and not signals:
            # Old fire event, no smoke, CO2 or heat rise, and the rack is cool: the fire is long over.
            if temperature is not None and temperature < th.restore_max_temperature:
                event_active = False

        if event_active and not signals and t - tr.fire_event_t > th.event_evidence_s:
            # A real fire gives off smoke, CO2 or heat within a minute. A fire event with none of
            # that is old news (for example remembered from before a plant reset): only suspected.
            if temperature is None or temperature < th.watch_temperature:
                age = t - tr.fire_event_t
                return FIRE_SUSPECTED, f"fire event {tr.fire_event_name} {age:.0f}s ago, but no smoke, CO2 or heat", "event"
        if event_active:
            return FIRE_CONFIRMED, f"fire event {tr.fire_event_name}", "event"
        if len(signals) >= 2:
            # Two independent sensors: a single faulty sensor can't trigger destructive actions.
            return FIRE_CONFIRMED, "signals: " + ", ".join(signals), "sensors"
        if signals:
            return FIRE_SUSPECTED, "signal: " + signals[0], "sensors"
        if tr.fire_event == "suppressed" and tr.fire_event_t is not None:
            since = t - tr.fire_event_t
            if since < th.suppressed_hold_s or (temperature is not None and temperature >= th.restore_max_temperature):
                return FIRE_SUSPECTED, f"fire suppressed {since:.0f}s ago ({tr.fire_event_name}); may re-ignite", "event"
        return FIRE_NONE, "", ""

    def _hazards(self, values: Mapping[str, float | None]) -> tuple[tuple[str, ...], tuple[str, ...]]:
        th = self.th
        temperature, smoke, gas = values["temperature"], values["smoke"], values["gas_agent"]
        oxygen, co2, power = values["oxygen"], values["co2"], values["power"]
        life: list[str] = []
        if temperature is not None and temperature >= th.life_temperature:
            life.append(f"temperature {temperature:.0f}")
        if smoke is not None and smoke >= th.life_smoke:
            life.append(f"smoke {smoke:.0f}")
        if gas is not None and gas >= th.life_gas:
            life.append(f"gas agent {gas:.1f}%")
        if oxygen is not None and oxygen <= th.life_oxygen:
            life.append(f"oxygen {oxygen:.1f}%")
        if co2 is not None and co2 >= th.life_co2:
            life.append(f"co2 {co2:.0f}")
        watch: list[str] = []
        if temperature is not None and temperature >= th.watch_temperature:
            watch.append(f"temperature {temperature:.0f}")
        if smoke is not None and smoke >= th.watch_smoke:
            watch.append(f"smoke {smoke:.1f}")
        if gas is not None and gas >= th.watch_gas:
            watch.append(f"gas agent {gas:.1f}%")
        if oxygen is not None and oxygen <= th.watch_oxygen:
            watch.append(f"oxygen {oxygen:.1f}%")
        if power is not None and power >= th.watch_power:
            watch.append(f"power {power:.1f} kW")
        return tuple(life), tuple(watch)

    def _actuators(self, rack_id: int, tr: _RackTracker, snap: Snapshot, t: float) -> dict[str, ActuatorView]:
        views: dict[str, ActuatorView] = {}
        for kind in self.spec.actuator_types:
            name = self.spec.actuator(rack_id, kind)
            detail = snap.actuators.get(name)
            commanded = as_number(detail.get("commanded")) if isinstance(detail, Mapping) else None
            effective = as_number(detail.get("effective")) if isinstance(detail, Mapping) else None
            if commanded is None or effective is None:
                tr.on_since.pop(kind, None)
                views[kind] = ActuatorView(name, False, 0, 0.0, False, 0.0, 0.0)
                continue
            on = effective >= 0.5
            if on:
                since = tr.on_since.setdefault(kind, t)
            else:
                tr.on_since.pop(kind, None)
                since = t
            health = as_number(detail.get("health"))
            views[kind] = ActuatorView(
                name=name,
                known=True,
                commanded=1 if commanded >= 0.5 else 0,
                effective=effective,
                faulted=bool(detail.get("faulted")),
                health=1.0 if health is None else health,
                on_for_s=(t - since) if on else 0.0,
            )
        return views

    # -- pass 2: neighbours and the room ---------------------------------------------

    def _finish(self, rack_id: int, local: Mapping[int, Mapping[str, Any]], t: float) -> RackView:
        me = local[rack_id]
        tr: _RackTracker = me["tracker"]
        fire, detail = me["fire"], me["fire_detail"]
        if fire == FIRE_CONFIRMED and me["fire_source"] == "sensors":
            # Smoke drifting in from a burning neighbour is not a fire in this rack.
            own_smoke = me["values"]["smoke"]
            for n in self.spec.neighbours(rack_id):
                other = local.get(n)
                if other is None or other["tracker"].fire_event != "active" or other["fire"] != FIRE_CONFIRMED:
                    continue
                their_smoke = other["values"]["smoke"]
                if their_smoke is not None and (own_smoke is None or their_smoke > own_smoke):
                    fire, detail = FIRE_SUSPECTED, f"{detail}; likely smoke from burning rack {n}"
                    break
        if fire >= FIRE_SUSPECTED:
            tr.last_fire_signal_t = t
        fire_age = None if tr.last_fire_signal_t is None else t - tr.last_fire_signal_t
        return RackView(
            rack_id=rack_id,
            occupancy=me["occupancy"],
            occupancy_detail=me["occupancy_detail"],
            presence=me["presence"],
            last_presence_age_s=me["last_presence_age"],
            empty_for_s=me["empty_for"],
            proximity_quality=me["prox_quality"],
            values=me["values"],
            complete=me["complete"],
            temp_rate=me["temp_rate"],
            hot_for_s=me["hot_for"],
            fire=fire,
            fire_detail=detail,
            fire_event=tr.fire_event,
            fire_signal_age_s=fire_age,
            life_hazards=me["life"],
            watch=me["watch"],
            actuators=me["actuators"],
        )

    def _room(self, views: Mapping[int, RackView], t: float) -> tuple[str, str, float | None]:
        reasons: list[str] = []
        for rack_id, view in sorted(views.items()):
            if view.fire >= FIRE_SUSPECTED:
                reasons.append(f"rack {rack_id} fire {FIRE_NAMES[view.fire].lower()}")
            elif view.life_hazards:
                reasons.append(f"rack {rack_id} {view.life_hazards[0]}")
            elif view.reaches("gas_agent", self.th.watch_gas):
                reasons.append(f"rack {rack_id} gas agent present")
        if reasons:
            self._last_incident_t = t
            return ROOM_INCIDENT, "; ".join(reasons[:4]), 0.0
        if self._last_incident_t is None:
            return ROOM_NORMAL, "", None
        age = t - self._last_incident_t
        if age < self.th.all_clear_hold_s:
            return ROOM_HOLD, f"last hazard {age:.0f}s ago", age
        return ROOM_NORMAL, "", age
