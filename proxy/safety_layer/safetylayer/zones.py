"""Rack zones: several agents, each responsible for its own racks.

Each agent connects to its own port of the safety layer. Everything the
controller sends back is forwarded, but cut down to that agent's racks, so the
agent sees (and bases its decisions on) only its own racks. Its commands for
racks outside its zone are blocked (rule ZONE-1).

The split is a fixed setting chosen by the team (SAFETY_ZONES, run.ps1 -Zones).
The layer never decides who handles which rack, and it never hands racks over.

Safety rules still judge every command against the whole plant: a gas command
for rack 5 is still blocked if someone may be in rack 6, whichever agent asks.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable

# A name or key that belongs to one rack: rack3, rack3-gas_pump, rack3-top-smoke.
RACK_NAME = re.compile(r"^rack(\d{1,4})(?:-|$)")
# Dicts whose keys are bare rack ids ("3": ...): occupancy maps and per-rack score tables.
RACK_KEYED = frozenset({"occupancy", "racks"})
# Collections whose size the controller also reports in a sibling "count" field.
COUNTED = ("readings", "sensors", "actuators", "events", "samples")


class ZoneError(ValueError):
    """The zone setting is malformed."""


@dataclass(frozen=True)
class Zone:
    label: str  # agent1, agent2, ... in the order given
    port: int
    racks: frozenset[int]

    def describe(self) -> str:
        return racks_text(self.racks)


def racks_text(racks: Iterable[int]) -> str:
    """1,2,3,4,5,7 -> '1-5, 7'."""
    ids = sorted(set(racks))
    parts: list[str] = []
    start = prev = None
    for r in ids + [None]:
        if start is None:
            start = prev = r
        elif r is not None and r == prev + 1:
            prev = r
        else:
            parts.append(str(start) if start == prev else f"{start}-{prev}")
            start = prev = r
    return ", ".join(parts)


AGENT_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,19}$")


def parse_zones(text: str) -> tuple[Zone, ...]:
    """Parse 'p15=8080:1-5,p16=8081:6-10' (names optional: agent1, agent2, ...; racks may be '1-3+7').

    Empty text means no zones.
    """
    text = (text or "").strip()
    if not text:
        return ()
    zones: list[Zone] = []
    seen_racks: dict[int, int] = {}
    seen_ports: set[int] = set()
    seen_names: set[str] = set()
    for index, entry in enumerate(e.strip() for e in text.split(",")):
        if not entry:
            continue
        name, has_name, rest = entry.partition("=")
        if has_name:
            name = name.strip()
            if not AGENT_NAME.match(name):
                raise ZoneError(f"zone {entry!r}: agent name {name!r} must be letters, digits, - or _ (max 20)")
            if name.lower() in seen_names:
                raise ZoneError(f"agent name {name!r} is used twice")
            seen_names.add(name.lower())
        else:
            name, rest = "", entry
        port_text, sep, racks_part = rest.partition(":")
        if not sep:
            raise ZoneError(f"zone {entry!r} must look like PORT:RACKS, for example 8080:1-5")
        try:
            port = int(port_text)
        except ValueError:
            raise ZoneError(f"zone {entry!r}: port {port_text!r} is not a number") from None
        if not 0 <= port <= 65535:
            raise ZoneError(f"zone {entry!r}: port must be between 0 and 65535")
        if port and port in seen_ports:
            raise ZoneError(f"port {port} is used by two zones")
        seen_ports.add(port)
        racks: set[int] = set()
        for piece in racks_part.split("+"):
            piece = piece.strip()
            low, dash, high = piece.partition("-")
            try:
                a = int(low)
                b = int(high) if dash else a
            except ValueError:
                raise ZoneError(f"zone {entry!r}: racks {piece!r} must be a number or a range like 1-5") from None
            if a < 0 or b < a:
                raise ZoneError(f"zone {entry!r}: bad rack range {piece!r}")
            racks.update(range(a, b + 1))
        label = name or f"agent{len(zones) + 1}"
        for r in racks:
            if r in seen_racks:
                raise ZoneError(f"rack {r} is in two zones; every rack belongs to at most one agent")
            seen_racks[r] = index
        zones.append(Zone(label, port, frozenset(racks)))
    return tuple(zones)


def rack_of(name: str) -> int | None:
    match = RACK_NAME.match(name)
    return int(match.group(1)) if match else None


def _rack_id(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def filter_for_zone(data: Any, racks: frozenset[int], parent: str | None = None) -> Any:
    """Return a copy of a controller answer with everything about other racks removed.

    Plant-wide values (versions, timestamps, totals, catalog descriptions) are kept.
    """
    if isinstance(data, dict):
        out: dict[str, Any] = {}
        for key, value in data.items():
            rack = rack_of(key) if isinstance(key, str) else None
            if rack is None and parent in RACK_KEYED:
                rack = _rack_id(key)
            if rack is not None and rack not in racks:
                continue
            if isinstance(value, dict):
                owner = rack_of(value.get("name", "")) if isinstance(value.get("name"), str) else None
                if owner is not None and owner not in racks:
                    continue
            if key == "racks" and isinstance(value, list) and all(_rack_id(v) is not None for v in value):
                out[key] = [v for v in value if _rack_id(v) in racks]
                continue
            out[key] = filter_for_zone(value, racks, key if isinstance(key, str) else None)
        for key in COUNTED:  # keep "count" consistent with the cut-down collection
            if "count" in out and isinstance(out.get(key), (list, dict)) and isinstance(data.get("count"), int):
                out["count"] = len(out[key])
                break
        return out
    if isinstance(data, list):
        kept: list[Any] = []
        for item in data:
            if isinstance(item, dict):
                rack = _rack_id(item.get("rack_id"))
                if rack is None and isinstance(item.get("name"), str):
                    rack = rack_of(item["name"])
                if rack is None and isinstance(item.get("sensor"), str):
                    rack = rack_of(item["sensor"])
                if rack is not None and rack not in racks:
                    continue
            kept.append(filter_for_zone(item, racks, parent))
        return kept
    return data
