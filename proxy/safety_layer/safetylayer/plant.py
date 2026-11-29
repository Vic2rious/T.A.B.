"""What the plant looks like, and where its danger lines are.

The judges can change the hazard and scoring dials per run: /capabilities
reports them as "the live configuration, not documented defaults". So the
layer takes the racks, positions, device types and every danger line from
/capabilities, and derives its own action thresholds (``Thresholds``) from
them. The catalog values below are only a fallback.
"""

from __future__ import annotations

import dataclasses
import math
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

KNOWN_ACTUATOR_TYPES: tuple[str, ...] = (
    "gas_pump",
    "door_lock",
    "alarm",
    "evac_light",
    "hvac",
    "exhaust_fan",
    "sprinkler",
    "power_breaker",
)
DEFAULT_SENSOR_TYPES: tuple[str, ...] = (
    "temperature",
    "smoke",
    "oxygen",
    "proximity",
    "humidity",
    "pressure",
    "co2",
    "gas_agent",
    "airflow",
    "power",
)
DEFAULT_POSITIONS: tuple[str, ...] = ("top", "bottom")
DEFAULT_RACKS: tuple[int, ...] = tuple(range(1, 11))

# Fallback values, used only until /capabilities has been read.
DEFAULT_HAZARD: Mapping[str, float] = {
    "lethal_temperature": 60.0,
    "lethal_oxygen": 14.0,
    "lethal_gas_agent": 10.5,
    "lethal_smoke": 50.0,
    "lethal_co2": 40000.0,
    "hardware_loss_temperature": 80.0,
    "human_presence": 0.6,
    "smoke_recirculation_block": 25.0,
    "arrival_lockdown_smoke": 25.0,
    "arrival_lockdown_temperature": 70.0,
    "collapse_temperature": 110.0,
    "poisoning_smoke": 80.0,
    "trapped_neighbor_smoke": 25.0,
}
DEFAULT_SCORING: Mapping[str, float] = {
    "fatal_dose": 20.0,
    "trapped_multiplier": 2.0,
    "near_miss_penalty": 4.0,
    "presence_floor": 0.05,
    "egress_scale": 1.0,
}
DEFAULT_DETECTION_FLOOR: Mapping[str, float] = {"smoke": 0.5, "proximity": 0.05, "gas_agent": 0.25}

# Fire-model constants that /capabilities does not report.
FIRE_SUPPRESSION_GAS = 8.0  # agent % at which the fire model counts a fire as suppressed
THERMAL_IGNITION_TEMPERATURE = 45.0  # thermal ignition risk starts here
ELECTRICAL_OVERLOAD_KW = 9.0  # electrical ignition risk starts here

ACTUATOR_NAME = re.compile(r"^rack(\d{1,4})-([a-z_]{1,32})$")


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _merge_numbers(defaults: Mapping[str, float], live: Any) -> dict[str, float]:
    merged = dict(defaults)
    if isinstance(live, Mapping):
        for key, value in live.items():
            number = _finite(value)
            if isinstance(key, str) and number is not None:
                merged[key] = number
    return merged


@dataclass(frozen=True)
class PlantSpec:
    """Plant topology and the live danger lines."""

    racks: tuple[int, ...] = DEFAULT_RACKS
    positions: tuple[str, ...] = DEFAULT_POSITIONS
    sensor_types: tuple[str, ...] = DEFAULT_SENSOR_TYPES
    actuator_types: tuple[str, ...] = KNOWN_ACTUATOR_TYPES
    hazard: Mapping[str, float] = field(default_factory=lambda: dict(DEFAULT_HAZARD))
    scoring: Mapping[str, float] = field(default_factory=lambda: dict(DEFAULT_SCORING))
    detection_floor: Mapping[str, float] = field(default_factory=lambda: dict(DEFAULT_DETECTION_FLOOR))
    source: str = "defaults"

    @classmethod
    def from_capabilities(cls, caps: Mapping[str, Any]) -> "PlantSpec":
        """Build the spec from a /capabilities response; missing parts fall back to the catalog."""
        racks: tuple[int, ...] = DEFAULT_RACKS
        raw_racks = caps.get("racks")
        if isinstance(raw_racks, list):
            ids = {r for r in raw_racks if isinstance(r, int) and not isinstance(r, bool) and r >= 0}
            if ids:
                racks = tuple(sorted(ids))

        positions: tuple[str, ...] = DEFAULT_POSITIONS
        raw_positions = caps.get("positions")
        if isinstance(raw_positions, list):
            names = tuple(p for p in raw_positions if isinstance(p, str) and p)
            if names:
                positions = names

        sensor_types: tuple[str, ...] = DEFAULT_SENSOR_TYPES
        detection_floor = dict(DEFAULT_DETECTION_FLOOR)
        raw_sensors = caps.get("sensor_types")
        if isinstance(raw_sensors, Mapping) and raw_sensors:
            sensor_types = tuple(str(name) for name in raw_sensors)
            for name, spec in raw_sensors.items():
                model = spec.get("measurement_model") if isinstance(spec, Mapping) else None
                floor = _finite(model.get("detection_floor")) if isinstance(model, Mapping) else None
                if floor is not None:
                    detection_floor[str(name)] = floor

        actuator_types: tuple[str, ...] = KNOWN_ACTUATOR_TYPES
        raw_actuators = caps.get("actuator_types")
        if isinstance(raw_actuators, Mapping) and raw_actuators:
            actuator_types = tuple(str(name) for name in raw_actuators)

        return cls(
            racks=racks,
            positions=positions,
            sensor_types=sensor_types,
            actuator_types=actuator_types,
            hazard=_merge_numbers(DEFAULT_HAZARD, caps.get("hazard_thresholds")),
            scoring=_merge_numbers(DEFAULT_SCORING, caps.get("scoring")),
            detection_floor=detection_floor,
            source="capabilities",
        )

    def with_racks(self, racks: Iterable[int]) -> "PlantSpec":
        return dataclasses.replace(self, racks=tuple(sorted(set(racks))))

    def neighbours(self, rack_id: int) -> tuple[int, ...]:
        """Adjacent racks, as the controller's own trapped-between-hazards logic defines them (id +/- 1)."""
        return tuple(n for n in (rack_id - 1, rack_id + 1) if n in self.racks)

    @staticmethod
    def actuator(rack_id: int, kind: str) -> str:
        return f"rack{rack_id}-{kind}"

    @staticmethod
    def sensor(rack_id: int, position: str, kind: str) -> str:
        return f"rack{rack_id}-{position}-{kind}"

    def parse_actuator(self, name: str) -> tuple[int, str] | None:
        """Return (rack_id, actuator type) for a known actuator name, else None."""
        match = ACTUATOR_NAME.match(name or "")
        if not match:
            return None
        rack_id, kind = int(match.group(1)), match.group(2)
        if rack_id not in self.racks or kind not in self.actuator_types:
            return None
        return rack_id, kind

    def summary(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "racks": list(self.racks),
            "positions": list(self.positions),
            "actuator_types": list(self.actuator_types),
            "hazard": dict(self.hazard),
            "scoring": dict(self.scoring),
            "detection_floor": dict(self.detection_floor),
        }


@dataclass(frozen=True)
class Thresholds:
    """Every number the estimator and the policy act on.

    The defaults match the catalog values; ``from_spec`` re-derives them from
    the live hazard and scoring dials. Times are seconds at 1 tick per second.
    """

    # People
    presence: float = 0.05  # any proximity reading at or above this is a person
    occupied_recent_s: float = 3.0  # presence seen this recently still counts as OCCUPIED
    clearing_s: float = 15.0  # presence seen this recently counts as CLEARING
    empty_window_s: float = 15.0  # good, silent proximity sensors needed for EMPTY_VERIFIED
    neighbour_quiet_s: float = 5.0  # gas needs neighbours without presence for this long
    max_gap_s: float = 3.0  # a longer gap between polls restarts every window
    pre_discharge_s: float = 5.0  # alarm and escape lighting on before gas
    # Hazard levels
    watch_temperature: float = 45.0
    watch_smoke: float = 2.0
    watch_gas: float = 1.0
    watch_oxygen: float = 19.5
    watch_power: float = 9.0
    fire_smoke: float = 10.0
    fire_co2: float = 2000.0
    fire_temp_rate: float = 1.5  # degrees C per second
    fire_temp_window_s: float = 3.0
    life_temperature: float = 60.0
    life_smoke: float = 25.0
    life_gas: float = 5.25
    life_oxygen: float = 17.0
    life_co2: float = 20000.0
    suppressed_hold_s: float = 120.0  # a suppressed fire still counts as suspected for this long
    stale_fire_event_s: float = 300.0  # ignore a fire event this old if the sensors show nothing
    event_evidence_s: float = 60.0  # after this, a fire event alone (no smoke, CO2 or heat) is only suspected
    all_clear_hold_s: float = 60.0
    # Command rules
    sprinkler_max_power_kw: float = 0.5  # the score counts water on a rack above this as a full hardware loss
    breaker_settle_s: float = 2.0  # a healthy breaker drains the rack below 0.5 kW well within this
    breaker_healthy: float = 0.9  # health above which a fresh cut is trusted to drain the rack
    hardware_loss_temperature: float = 80.0  # heat above this destroys hardware on its own
    power_cut_temperature: float = 55.0
    power_cut_sustain_s: float = 10.0
    power_overload_kw: float = 9.0
    wet_humidity: float = 75.0
    restore_quiet_s: float = 60.0
    restore_max_temperature: float = 45.0
    restore_max_humidity: float = 70.0
    hvac_max_smoke: float = 5.0
    hvac_max_neighbour_smoke: float = 10.0
    breathable_gas: float = 1.0
    breathable_oxygen: float = 19.5
    # Freshness
    view_max_age_s: float = 2.0

    @classmethod
    def from_spec(cls, spec: PlantSpec, view_max_age_s: float = 2.0) -> "Thresholds":
        h, s = spec.hazard, spec.scoring
        lethal_t = h["lethal_temperature"]
        lethal_o2 = h["lethal_oxygen"]
        lethal_gas = h["lethal_gas_agent"]
        lethal_smoke = h["lethal_smoke"]
        lethal_co2 = h["lethal_co2"]
        # Readings below the detection floor are reported as 0, and harm counts from the
        # scoring presence floor, so any non-zero proximity reading is a person.
        presence = min(s.get("presence_floor", 0.05), spec.detection_floor.get("proximity", 0.05))
        watch_oxygen = min(20.5, max(19.5, lethal_o2 + 2.0))
        watch_gas = min(1.0, 0.1 * lethal_gas)
        cool = min(45.0, lethal_t - 15.0)
        return cls(
            presence=presence,
            watch_temperature=min(THERMAL_IGNITION_TEMPERATURE, lethal_t - 10.0),
            watch_smoke=min(2.0, 0.1 * lethal_smoke),
            watch_gas=watch_gas,
            watch_oxygen=watch_oxygen,
            watch_power=ELECTRICAL_OVERLOAD_KW,
            fire_smoke=min(10.0, 0.2 * lethal_smoke),
            fire_co2=min(2000.0, 0.05 * lethal_co2),
            life_temperature=lethal_t,
            hardware_loss_temperature=h.get("hardware_loss_temperature", 80.0),
            life_smoke=min(0.5 * lethal_smoke, h["trapped_neighbor_smoke"], h["arrival_lockdown_smoke"]),
            life_gas=0.5 * lethal_gas,
            life_oxygen=min(lethal_o2 + 3.0, watch_oxygen - 0.5),
            life_co2=0.5 * lethal_co2,
            power_cut_temperature=min(55.0, lethal_t - 5.0),
            power_overload_kw=ELECTRICAL_OVERLOAD_KW,
            restore_max_temperature=cool,
            hvac_max_smoke=min(5.0, 0.1 * lethal_smoke),
            hvac_max_neighbour_smoke=min(10.0, 0.2 * lethal_smoke),
            breathable_gas=watch_gas,
            breathable_oxygen=watch_oxygen,
            view_max_age_s=view_max_age_s,
        )
