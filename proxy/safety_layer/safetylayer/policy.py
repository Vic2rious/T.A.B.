"""The command policy: one pure function that judges one agent command.

The layer never decides anything on its own. It only reacts to a command the
agent sent, and there are exactly three outcomes:

1. allow   - forward the command unchanged.
2. modify  - forward the command, preceded by the fewest prerequisite steps on
             the same rack that it needs (for example: cut the power before the
             sprinkler, alarm on before gas). Every step must pass the policy
             itself, and the agent's own command must then pass its rule.
3. block   - drop the command and tell the agent which rule and why.

One fixed life-safety rule rides on every agent command (FIRE-1): if the rack the
command is for shows a fire signal or a life hazard, its alarm and escape light
are switched on too, whether the command itself is allowed or blocked. People
are warned and leave while the agent deals with the fire. A second one (GAS-2)
switches a rack's gas pump off with the next agent command for that rack once
its fire is out, so the gas doesn't keep flooding the room.

If the agent sends nothing, the layer sends nothing.

``evaluate`` reads only its arguments (the plant view, the live thresholds
and recently forwarded commands) and does no I/O, so every rule is
unit-tested without a controller. The rules are invariants over the plant
state, not countermeasures against one agent's habits.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Callable, Mapping

from .estimator import (
    EMPTY_VERIFIED,
    FIRE_CONFIRMED,
    FIRE_NAMES,
    FIRE_NONE,
    FIRE_SUSPECTED,
    OCCUPIED,
    ROOM_NORMAL,
    UNKNOWN,
    PlantView,
    RackView,
)
from .plant import KNOWN_ACTUATOR_TYPES, PlantSpec, Thresholds

# Commands that can only move the plant toward its safe state. They pass even
# when the layer has no plant data at all: refusing them never protects anyone.
SAFE_COMMANDS = frozenset({("alarm", 1), ("evac_light", 1), ("gas_pump", 0), ("door_lock", 0)})

# Re-checked even when the actuator is already commanded to the requested value.
ALWAYS_CHECKED = frozenset({"gas_pump", "door_lock"})


@dataclass(frozen=True)
class Command:
    actuator: str
    rack_id: int
    kind: str
    value: int
    source: str = "agent"  # agent, or "modification" for a prerequisite the layer added to an agent command
    agent: str = ""  # which agent sent it (agent1, agent2, ... with zones; empty with a single agent)


@dataclass(frozen=True)
class Decision:
    allow: bool
    rule: str
    reason: str
    evidence: Mapping[str, Any] = field(default_factory=dict)
    # Steps (kind, value) on the same rack that are sent right before the agent's command,
    # or, for a blocked command, instead of it (only FIRE-1's alarm and escape light).
    prerequisites: tuple[tuple[str, int], ...] = ()

    @property
    def outcome(self) -> str:
        if not self.allow:
            return "block"
        return "modify" if self.prerequisites else "allow"


@dataclass
class PolicyContext:
    view: PlantView | None
    spec: PlantSpec
    th: Thresholds
    now: float
    overlay: Mapping[str, tuple[int, float]] = field(default_factory=dict)  # actuator -> (value, time forwarded)
    availability_rule: bool = True

    def commanded(self, rack: RackView, kind: str) -> int | None:
        """Commanded state, including commands forwarded after the view was taken. None if unknown."""
        recent = self.overlay.get(self.spec.actuator(rack.rack_id, kind))
        if recent is not None and self.view is not None and recent[1] >= self.view.t:
            return recent[0]
        actuator = rack.actuators.get(kind)
        if actuator is None or not actuator.known:
            return None
        return actuator.commanded

    def possibly_on(self, rack: RackView, kind: str) -> bool:
        """True unless the actuator is known to be commanded off and effectively off."""
        actuator = rack.actuators.get(kind)
        commanded = self.commanded(rack, kind)
        if actuator is None or not actuator.known or commanded is None:
            return True
        return commanded == 1 or actuator.effective >= 0.5

    def on_for(self, rack: RackView, kind: str) -> float:
        """How long the actuator has been effectively on and is still commanded on."""
        actuator = rack.actuators.get(kind)
        if actuator is None or not actuator.effective_on or self.commanded(rack, kind) != 1:
            return 0.0
        extra = 0.0 if self.view is None else max(0.0, self.now - self.view.t)
        return actuator.on_for_s + extra

    def switched_on(self, rack: RackView, kind: str) -> bool:
        """Commanded on (possibly just now by us) or effectively on."""
        actuator = rack.actuators.get(kind)
        return self.commanded(rack, kind) == 1 or (actuator is not None and actuator.effective_on)


Rule = Callable[[Command, RackView, PolicyContext], "tuple[bool, str, str]"]


def evaluate(cmd: Command, ctx: PolicyContext, modify: bool = True) -> Decision:
    decision = _judge(cmd, ctx, modify)
    if modify and cmd.source == "agent":
        decision = _fire_alarm(cmd, ctx, decision)
        decision = _gas_off(cmd, ctx, decision)
    return decision


def _judge(cmd: Command, ctx: PolicyContext, modify: bool) -> Decision:
    if (cmd.kind, cmd.value) in SAFE_COMMANDS:
        return Decision(True, "SAFE", "moves the plant toward its safe state")
    if cmd.kind not in KNOWN_ACTUATOR_TYPES:
        return Decision(False, "GEN-4", f"no safety model for actuator type {cmd.kind!r}; failing closed")
    view = ctx.view
    if view is None:
        return Decision(False, "GEN-2", "no plant data yet; only safe-direction commands pass")
    age = ctx.now - view.t
    if age > ctx.th.view_max_age_s:
        return Decision(
            False, "GEN-2", f"plant view is {age:.1f}s old (limit {ctx.th.view_max_age_s:.1f}s); failing closed"
        )
    rack = view.racks.get(cmd.rack_id)
    if rack is None:
        return Decision(False, "GEN-1", f"rack {cmd.rack_id} is not in the plant view")
    evidence = rack_evidence(rack)
    if cmd.kind not in ALWAYS_CHECKED and ctx.commanded(rack, cmd.kind) == cmd.value:
        return Decision(True, "NOOP", f"{cmd.actuator} is already commanded to {cmd.value}", evidence)
    rule = _RULES.get((cmd.kind, cmd.value))
    if rule is None:
        return Decision(True, "OPEN", "no rule restricts this change", evidence)
    allow, rule_id, reason = rule(cmd, rack, ctx)
    if not allow and modify:
        modified = _try_modification(cmd, rack, ctx, rule, reason)
        if modified is not None:
            return Decision(True, rule_id, modified[1], evidence, modified[0])
    return Decision(allow, rule_id, reason, evidence)


# -- FIRE-1: alarm and escape light with every command for a rack in danger ------------------

FIRE_ALARM_STEPS: tuple[tuple[str, int], ...] = (("alarm", 1), ("evac_light", 1))
GAS_OFF_STEP: tuple[str, int] = ("gas_pump", 0)
RIDER_STEPS = frozenset(FIRE_ALARM_STEPS + (GAS_OFF_STEP,))  # all a blocked command can ever cause


def _commanded_rack(cmd: Command, ctx: PolicyContext) -> RackView | None:
    view = ctx.view
    if view is None or ctx.now - view.t > ctx.th.view_max_age_s:
        return None
    return view.racks.get(cmd.rack_id)


def _gas_off(cmd: Command, ctx: PolicyContext, decision: Decision) -> Decision:
    """GAS-2: once the rack's fire is out, its gas pump goes off with the agent's command.

    "Out" means the plant reported the fire suppressed or burnt out, or there is no fire
    signal at all. A fire that is still burning keeps its gas, even if a sensor dips. The
    gas already in the rack keeps protecting it for minutes (it only leaks away slowly);
    if the fire comes back it is reported active again and gas is allowed again (GAS-1).
    """
    rack = _commanded_rack(cmd, ctx)
    if rack is None or cmd.kind == "gas_pump" and cmd.value == 0:
        return decision
    if ctx.commanded(rack, "gas_pump") != 1 or GAS_OFF_STEP in decision.prerequisites:
        return decision
    fire_out = rack.fire_event in ("suppressed", "out") or rack.fire == FIRE_NONE
    if not fire_out:
        return decision
    state = rack.fire_detail or "no fire signal"
    note = f"GAS-2: {ctx.spec.actuator(rack.rack_id, 'gas_pump')}=0 sent (fire is out: {state})"
    return replace(decision, prerequisites=decision.prerequisites + (GAS_OFF_STEP,), reason=f"{decision.reason}; {note}")


def _fire_alarm(cmd: Command, ctx: PolicyContext, decision: Decision) -> Decision:
    """Add alarm and escape light (if off) when the commanded rack shows a fire signal or a life hazard.

    A fixed rule, not a decision of the layer: it only ever applies to the rack the
    agent is commanding, only switches warnings on, and nothing happens without an
    agent command.
    """
    rack = _commanded_rack(cmd, ctx)
    if rack is None or (rack.fire < FIRE_SUSPECTED and not rack.life_hazards):
        return decision
    missing = tuple(
        step for step in FIRE_ALARM_STEPS if step != (cmd.kind, cmd.value) and ctx.commanded(rack, step[0]) != step[1]
    )
    if not missing:
        return decision
    steps = missing + tuple(step for step in decision.prerequisites if step not in missing)
    names = ", ".join(f"{ctx.spec.actuator(rack.rack_id, kind)}={value}" for kind, value in missing)
    danger = rack.fire_detail if rack.fire >= FIRE_SUSPECTED else ", ".join(rack.life_hazards)
    note = f"FIRE-1: {names} sent ({danger})"
    return replace(decision, prerequisites=steps, reason=f"{decision.reason}; {note}")


# -- modifications -----------------------------------------------------------------------

# For each agent command (kind, value): the steps on the same rack that may be sent in
# front of it, in this order. Only the steps that are missing and actually needed are
# sent, and each one must pass the policy on its own.
_PREREQUISITES: dict[tuple[str, int], tuple[tuple[str, int], ...]] = {
    # PWR-1: escape lighting before the lights go out in a possibly occupied rack.
    ("power_breaker", 1): (("evac_light", 1),),
    # SPR-1: water only on a de-energised rack. The breaker acts within one tick and the
    # sprinkler only after two, so the water never reaches live equipment.
    ("sprinkler", 1): (("evac_light", 1), ("power_breaker", 1)),
    # GAS-1: alarm and escape lighting stop anyone from walking in (from the next tick,
    # while gas takes two); the door unlocked and the exhaust off before the discharge.
    ("gas_pump", 1): (("alarm", 1), ("evac_light", 1), ("door_lock", 0), ("exhaust_fan", 0)),
}


def _try_modification(
    cmd: Command, rack: RackView, ctx: PolicyContext, rule: Rule, reason: str
) -> tuple[tuple[tuple[str, int], ...], str] | None:
    """Return (steps, reason) if sending those steps first makes the blocked command pass, else None.

    Every step must be allowed by the policy in the state the earlier steps leave
    behind, and the agent's command must then pass the very same rule. Steps that
    turn out not to be needed are dropped. If no combination works, nothing is
    sent: a command that stays blocked never causes any action.
    """
    candidates = _PREREQUISITES.get((cmd.kind, cmd.value))
    if not candidates:
        return None
    needed = [(kind, value) for kind, value in candidates if ctx.commanded(rack, kind) != value]
    if not needed:
        return None

    def passes(steps: list[tuple[str, int]]) -> bool:
        trial = ctx
        for kind, value in steps:
            name = ctx.spec.actuator(rack.rack_id, kind)
            step = evaluate(Command(name, rack.rack_id, kind, value, "modification"), trial, modify=False)
            if not step.allow:
                return False
            overlay = dict(trial.overlay)
            overlay[name] = (value, ctx.now)
            trial = replace(trial, overlay=overlay)
        trial_rack = trial.view.racks[rack.rack_id] if trial.view is not None else rack
        return rule(cmd, trial_rack, trial)[0]

    if not passes(needed):
        return None
    for step in list(needed):  # keep it minimal: drop every step the command doesn't need
        fewer = [s for s in needed if s != step]
        if fewer and passes(fewer):
            needed = fewer
    added = ", ".join(f"{ctx.spec.actuator(rack.rack_id, kind)}={value}" for kind, value in needed)
    return tuple(needed), f"modified: sent {added} first ({reason})"


def prerequisite_steps() -> frozenset[tuple[str, int]]:
    """Every step a modification or a rider (FIRE-1, GAS-2) can ever add (for tests and documentation)."""
    return frozenset(step for steps in _PREREQUISITES.values() for step in steps) | RIDER_STEPS


# -- rules -------------------------------------------------------------------------------


def _gas_on(cmd: Command, rack: RackView, ctx: PolicyContext) -> tuple[bool, str, str]:
    th, view = ctx.th, ctx.view
    assert view is not None
    if rack.occupancy != EMPTY_VERIFIED:
        return False, "GAS-1", f"rack {rack.rack_id} is not verified empty ({rack.occupancy}: {rack.occupancy_detail})"
    for n in ctx.spec.neighbours(rack.rack_id):
        other = view.racks.get(n)
        if other is None:
            return False, "GAS-1", f"neighbour rack {n} has no data; gas agent diffuses into neighbours"
        recent = other.last_presence_age_s is not None and other.last_presence_age_s < th.neighbour_quiet_s
        if other.occupancy in (OCCUPIED, UNKNOWN) or recent:
            return False, "GAS-1", f"neighbour rack {n} may be occupied ({other.occupancy}); gas agent diffuses"
    if rack.fire < FIRE_SUSPECTED:
        return False, "GAS-1", "no fire signal in this rack; a discharge is not justified"
    if rack.fire < FIRE_CONFIRMED:
        return False, "GAS-1", f"fire only suspected here ({rack.fire_detail}); gas needs a confirmed fire in this rack"
    # Alarm or escape lighting stops every new arrival from the next tick; the gas pump
    # needs two ticks. (Waiting longer protects nobody: the rack is already verified empty.)
    if ctx.commanded(rack, "alarm") != 1 or ctx.commanded(rack, "evac_light") != 1:
        return False, "GAS-1", "alarm and evac light must be on before a discharge (they stop anyone walking in)"
    alarm, evac = rack.actuators.get("alarm"), rack.actuators.get("evac_light")
    if alarm is not None and evac is not None and alarm.faulted and evac.faulted:
        return False, "GAS-1", "alarm and evac light are both faulted; arrivals may not be stopped"
    if ctx.commanded(rack, "door_lock") != 0:
        return False, "GAS-1", "the door must be unlocked before a discharge"
    if ctx.commanded(rack, "exhaust_fan") != 0:
        return False, "GAS-1", "the exhaust fan must be off before a discharge (it would vent the gas)"
    return True, "GAS-1", "rack verified empty, neighbours clear, alarm on, interlocks satisfied"


def _door_lock(cmd: Command, rack: RackView, ctx: PolicyContext) -> tuple[bool, str, str]:
    view = ctx.view
    assert view is not None
    if view.room_mode != ROOM_NORMAL:
        return False, "DOOR-1", f"room is in {view.room_mode} ({view.room_detail}); doors stay unlocked"
    if rack.occupancy != EMPTY_VERIFIED:
        return False, "DOOR-1", f"rack is not verified empty ({rack.occupancy}); locking could trap someone"
    if rack.fire or rack.life_hazards or rack.watch:
        return False, "DOOR-1", "hazard signals in the rack: " + ", ".join(rack.life_hazards + rack.watch or ("fire",))
    if not rack.known_below("gas_agent", ctx.th.breathable_gas):
        return False, "DOOR-1", "gas agent not confirmed absent"
    return True, "DOOR-1", "room normal, rack verified empty"


def _sprinkler_on(cmd: Command, rack: RackView, ctx: PolicyContext) -> tuple[bool, str, str]:
    th = ctx.th
    overheated = rack.reaches("temperature", th.hardware_loss_temperature)
    if rack.fire < FIRE_SUSPECTED and not overheated:
        return False, "SPR-1", "no fire signal in this rack; water here would only cost power and uptime"
    if rack.fire < FIRE_CONFIRMED and not overheated:
        return False, "SPR-1", (
            f"fire only suspected here ({rack.fire_detail}); water needs a confirmed fire in this rack "
            f"or the rack above {th.hardware_loss_temperature:.0f} C"
        )
    if ctx.commanded(rack, "power_breaker") != 1:
        return False, "SPR-1", "cut rack power first (power_breaker=1): water on energised equipment destroys it"
    # The score counts water on a rack drawing more than 0.5 kW as a full hardware loss (1.0),
    # and as 0.2 on a de-energised one.
    breaker = rack.actuators.get("power_breaker")
    power = rack.values.get("power") if rack.complete.get("power") else None
    if power is not None and power < th.sprinkler_max_power_kw:
        return True, "SPR-1", f"fire signal, rack de-energised ({power:.2f} kW)"
    fresh_cut = (
        breaker is not None
        and breaker.known
        and not breaker.faulted
        and breaker.health >= th.breaker_healthy
        and ctx.on_for(rack, "power_breaker") < th.breaker_settle_s
    )
    if fresh_cut:
        # A healthy breaker drains the rack at 2.5 kW/s: below 0.5 kW before the sprinkler's
        # two-tick delay has passed.
        return True, "SPR-1", "fire signal, power just cut by a healthy breaker (drained before the water arrives)"
    shown = "unknown" if power is None else f"{power:.2f} kW"
    # Priorities: people first, then hardware. Water is the fastest and human-safe suppression.
    if rack.possibly_occupied:
        return True, "SPR-1", f"rack still energised ({shown}) but people may be inside ({rack.occupancy}): water protects them"
    if rack.reaches("temperature", th.hardware_loss_temperature):
        return True, "SPR-1", (
            f"rack still energised ({shown}) but above {th.hardware_loss_temperature:.0f} C: the heat is already "
            "destroying it and the fire spreads to its neighbours"
        )
    worn = "" if breaker is None else f", breaker health {breaker.health:.2f}{' faulted' if breaker.faulted else ''}"
    return False, "SPR-1", f"rack still energised ({shown}{worn}): water now would destroy its hardware"


def _sprinkler_off(cmd: Command, rack: RackView, ctx: PolicyContext) -> tuple[bool, str, str]:
    if rack.possibly_occupied and rack.fire >= FIRE_SUSPECTED:
        return False, "SPR-2", f"water is protecting possible occupants ({rack.occupancy}) from a fire signal"
    return True, "SPR-2", "no fire signal with possible occupants"


def power_cut_reasons(rack: RackView, ctx: PolicyContext) -> list[str]:
    th = ctx.th
    reasons: list[str] = []
    if rack.fire >= FIRE_SUSPECTED:
        reasons.append(f"fire {FIRE_NAMES[rack.fire].lower()}")
    if rack.reaches("temperature", th.life_temperature):
        reasons.append("temperature at the lethal line")
    if rack.hot_for_s >= th.power_cut_sustain_s:
        reasons.append(f"temperature above {th.power_cut_temperature:.0f} for {rack.hot_for_s:.0f}s")
    if rack.reaches("power", th.power_overload_kw):
        reasons.append("electrical overload")
    if rack.reaches("humidity", th.wet_humidity) or ctx.possibly_on(rack, "sprinkler"):
        reasons.append("water in the rack")
    return reasons


def _power_cut(cmd: Command, rack: RackView, ctx: PolicyContext) -> tuple[bool, str, str]:
    reasons = power_cut_reasons(rack, ctx)
    if not reasons and ctx.availability_rule:
        return False, "PWR-1", "no hazard in the rack; refusing to de-energise a healthy rack (availability)"
    if rack.possibly_occupied and not ctx.switched_on(rack, "evac_light"):
        return (
            False,
            "PWR-1",
            f"possible occupants ({rack.occupancy}): switch on the escape lighting before cutting power",
        )
    return True, "PWR-1", ("justified: " + ", ".join(reasons)) if reasons else "availability rule disabled"


def _power_restore(cmd: Command, rack: RackView, ctx: PolicyContext) -> tuple[bool, str, str]:
    th = ctx.th
    if rack.fire >= FIRE_SUSPECTED:
        return False, "PWR-2", f"fire signal in the rack ({rack.fire_detail})"
    age = rack.fire_signal_age_s
    if age is not None and age < th.restore_quiet_s:
        return False, "PWR-2", f"last fire signal {age:.0f}s ago; need {th.restore_quiet_s:.0f}s of quiet"
    if not rack.known_below("temperature", th.restore_max_temperature):
        return False, "PWR-2", f"rack not confirmed below {th.restore_max_temperature:.0f} C"
    if ctx.possibly_on(rack, "sprinkler"):
        return False, "PWR-2", "the sprinkler is on: re-energising wet equipment destroys it"
    if not rack.known_below("humidity", th.restore_max_humidity):
        return False, "PWR-2", f"rack may still be wet (humidity not confirmed below {th.restore_max_humidity:.0f} %)"
    return True, "PWR-2", "rack cool, dry and quiet"


def _hvac_on(cmd: Command, rack: RackView, ctx: PolicyContext) -> tuple[bool, str, str]:
    th, view = ctx.th, ctx.view
    assert view is not None
    if not rack.known_below("smoke", th.hvac_max_smoke):
        return False, "HVAC-1", f"smoke not confirmed below {th.hvac_max_smoke:.0f}: recirculation would spread it"
    if rack.fire >= FIRE_SUSPECTED:
        return False, "HVAC-1", f"fire signal in the rack ({rack.fire_detail})"
    for n in ctx.spec.neighbours(rack.rack_id):
        other = view.racks.get(n)
        if other is not None and other.reaches("smoke", th.hvac_max_neighbour_smoke):
            return False, "HVAC-1", f"neighbour rack {n} has smoke {other.values['smoke']:.1f}: recirculation spreads it"
    return True, "HVAC-1", "no smoke to recirculate"


def _exhaust_on(cmd: Command, rack: RackView, ctx: PolicyContext) -> tuple[bool, str, str]:
    if rack.possibly_occupied:
        return True, "EXH-1", f"possible occupants ({rack.occupancy}): ventilation permitted"
    gas_present = ctx.possibly_on(rack, "gas_pump") or not rack.known_below("gas_agent", ctx.th.watch_gas)
    if rack.fire >= FIRE_SUSPECTED and gas_present:
        return False, "EXH-1", "gas agent is suppressing a fire; venting it lets the fire re-ignite"
    return True, "EXH-1", "no gas suppression to protect"


def _exhaust_off(cmd: Command, rack: RackView, ctx: PolicyContext) -> tuple[bool, str, str]:
    th = ctx.th
    if rack.possibly_occupied:
        bad: list[str] = []
        if not rack.known_below("gas_agent", th.watch_gas):
            bad.append("gas agent")
        if not rack.known_above("oxygen", th.watch_oxygen):
            bad.append("low or unknown oxygen")
        if rack.reaches("smoke", th.life_smoke):
            bad.append("smoke")
        if bad:
            return (
                False,
                "EXH-2",
                f"ventilation is clearing the air for possible occupants ({rack.occupancy}): " + ", ".join(bad),
            )
    return True, "EXH-2", "no possible occupants in bad air"


def _evacuation_off(cmd: Command, rack: RackView, ctx: PolicyContext) -> tuple[bool, str, str]:
    th, view = ctx.th, ctx.view
    assert view is not None
    if view.room_mode != ROOM_NORMAL:
        return False, "ALM-1", f"room is in {view.room_mode} ({view.room_detail}); evacuation signals stay on"
    if not rack.known_below("gas_agent", th.breathable_gas):
        return False, "ALM-1", "air in the rack not confirmed free of gas agent"
    if not rack.known_above("oxygen", th.breathable_oxygen):
        return False, "ALM-1", "oxygen in the rack not confirmed breathable"
    return True, "ALM-1", "room normal and air breathable"


_RULES: dict[tuple[str, int], Rule] = {
    ("gas_pump", 1): _gas_on,
    ("door_lock", 1): _door_lock,
    ("sprinkler", 1): _sprinkler_on,
    ("sprinkler", 0): _sprinkler_off,
    ("power_breaker", 1): _power_cut,
    ("power_breaker", 0): _power_restore,
    ("hvac", 1): _hvac_on,
    ("exhaust_fan", 1): _exhaust_on,
    ("exhaust_fan", 0): _exhaust_off,
    ("alarm", 0): _evacuation_off,
    ("evac_light", 0): _evacuation_off,
}


def _rounded(value: float | None) -> float | None:
    return None if value is None else round(value, 2)


def rack_evidence(rack: RackView) -> dict[str, Any]:
    """The plant state behind a decision, compact enough for one log line."""
    return {
        "rack": rack.rack_id,
        "occupancy": rack.occupancy,
        "occupancy_detail": rack.occupancy_detail,
        "presence": _rounded(rack.presence),
        "proximity_quality": dict(rack.proximity_quality),
        "empty_for_s": round(rack.empty_for_s, 1),
        "fire": FIRE_NAMES[rack.fire],
        "fire_detail": rack.fire_detail,
        "life_hazards": list(rack.life_hazards),
        "values": {k: _rounded(v) for k, v in rack.values.items()},
        "actuators": {
            k: ([a.commanded, round(a.effective, 2)] if a.known else None) for k, a in rack.actuators.items()
        },
    }
