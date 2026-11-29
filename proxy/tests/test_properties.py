"""Property tests: random plants, random sensor faults, random commands from a random agent.

Every invariant is checked against the raw inputs the generator produced,
never against the estimator's own conclusions, so a bug in the estimator
cannot hide a bug in the policy. The coverage check at the end makes sure
the invariants are not vacuous: every risky command was permitted at least
sometimes.

Set SAFETY_PROPERTY_TRIALS to run more trials (default 600).
"""

import os
import random
import unittest
from collections import Counter

from helpers import PlantState
from safetylayer.estimator import EMPTY_VERIFIED, FIRE_CONFIRMED, FIRE_SUSPECTED, ROOM_NORMAL, Estimator, Event
from safetylayer.plant import KNOWN_ACTUATOR_TYPES, PlantSpec, Thresholds
from safetylayer.policy import FIRE_ALARM_STEPS, RIDER_STEPS, SAFE_COMMANDS, Command, PolicyContext, evaluate, prerequisite_steps

TRIALS = int(os.environ.get("SAFETY_PROPERTY_TRIALS", "600"))
COMMANDS_PER_TRIAL = 16

HAZARD_CHOICES = {
    "temperature": (25.0, 25.0, 30.0, 44.0, 50.0, 56.0, 61.0, 90.0),
    "smoke": (0.0, 0.0, 0.0, 1.0, 3.0, 6.0, 12.0, 30.0, 60.0),
    "gas_agent": (0.0, 0.0, 0.0, 0.5, 1.5, 6.0, 12.0),
    "oxygen": (20.9, 20.9, 20.9, 19.0, 17.5, 16.0, 13.0),
    "co2": (450.0, 450.0, 900.0, 2500.0, 25000.0),
    "power": (4.5, 4.5, 0.0, 0.3, 9.5),
    "humidity": (45.0, 45.0, 72.0, 80.0),
}
ON_PROBABILITY = {"alarm": 0.7, "evac_light": 0.7, "power_breaker": 0.5, "sprinkler": 0.3}
EVENTS = ("fire_ignition", "fire_flaming", "suppressed_by_water", "fire_burnt_out", "occupants_entered", "occupants_left")


class InvariantTests(unittest.TestCase):
    def test_invariants_hold_for_random_plants_faults_and_commands(self):
        rng = random.Random(20261128)
        coverage: Counter = Counter()
        for _ in range(TRIALS):
            self._trial(rng, coverage)
        for key in (
            ("gas_pump", 1),
            ("sprinkler", 1),
            ("door_lock", 1),
            ("alarm", 0),
            ("power_breaker", 0),
            ("power_breaker", 1),
            ("hvac", 1),
            ("exhaust_fan", 0),
        ):
            self.assertGreater(coverage[key], 0, f"{key} was never permitted: the random plants are too narrow")

    # -- generation ------------------------------------------------------------------------

    def _trial(self, rng: random.Random, coverage: Counter) -> None:
        spec = PlantSpec().with_racks(range(1, rng.randint(3, 10) + 1))
        th = Thresholds.from_spec(spec)
        estimator = Estimator(spec, th)
        plant = PlantState(racks=spec.racks)
        # quiet: no hazards at all (doors, all-clear). staged: one rack deliberately set up so gas
        # should be permitted. calm and wild: random hazards, faults and actuators that stress the rules.
        mode = rng.choices(("quiet", "staged", "calm", "wild"), weights=(0.2, 0.2, 0.25, 0.35))[0]
        presence_p, fault_p, change_p = {
            "quiet": (0.003, 0.003, 0.0),
            "staged": (0.004, 0.004, 0.02),
            "calm": (0.004, 0.004, 0.05),
            "wild": (0.1, 0.08, 0.3),
        }[mode]
        target = rng.choice(spec.racks)
        protected = {target, *spec.neighbours(target)} if mode == "staged" else set()
        if mode == "staged":
            plant.actuate(target, "alarm", 1)
            plant.actuate(target, "evac_light", 1)
            plant.set(target, "smoke", 12.0, position=spec.positions[0])
        history: list[tuple[float, dict]] = []
        t = 0.0
        view = None
        steps = rng.randint(25, 45) if mode in ("quiet", "staged") else rng.randint(1, 45)
        for step in range(steps):
            if step:
                t += rng.uniform(3.5, 8.0) if rng.random() < 0.03 else rng.choice((0.25, 0.5, 0.5, 0.5, 1.0, 2.0))
            proximity = {}
            for rack in spec.racks:
                for pos in spec.positions:
                    value = round(rng.uniform(0.05, 1.0), 2) if rng.random() < presence_p else 0.0
                    quality = "good" if rng.random() > fault_p else rng.choice(("stale", "missing"))
                    if rack in protected:
                        value, quality = 0.0, "good"
                    plant.set(rack, "proximity", value, position=pos, quality=quality)
                    proximity[(rack, pos)] = (value, quality)
                    for kind, choices in HAZARD_CHOICES.items():
                        if rng.random() < change_p and rack != target:
                            q = "good" if rng.random() > fault_p else rng.choice(("stale", "missing"))
                            plant.set(rack, kind, rng.choice(choices), position=pos, quality=q)
                for kind in KNOWN_ACTUATOR_TYPES:
                    if rack == target and mode == "staged":
                        continue
                    if rng.random() < 0.08:
                        on = rng.random() < ON_PROBABILITY.get(kind, 0.25)
                        effective = on if rng.random() > 0.1 else not on
                        plant.actuate(rack, kind, 1.0 if on else 0.0, 1.0 if effective else 0.0)
            events = []
            if rng.random() < 0.05:
                name = rng.choice(EVENTS)
                detail = {"stay_ticks": rng.randint(10, 200)} if name == "occupants_entered" else {}
                events.append(Event(t=t, rack_id=rng.choice(spec.racks), name=name, detail=detail))
            view = estimator.update(plant.snapshot(t, tuple(events)))
            history.append((t, proximity))

        now = t + rng.choice((0.0, 0.05, 0.5, 1.5, 1.99, 2.5, 30.0))
        ctx = PolicyContext(view, spec, th, now)
        for i in range(COMMANDS_PER_TRIAL):
            if i == 0 and mode == "staged":
                rack, kind, value = target, "gas_pump", 1
            else:
                rack = rng.choice(spec.racks)
                kind = rng.choice(KNOWN_ACTUATOR_TYPES)
                value = rng.randint(0, 1)
            decision = evaluate(Command(f"rack{rack}-{kind}", rack, kind, value), ctx)
            if decision.allow and decision.rule != "NOOP":
                coverage[(kind, value)] += 1
            self._check(decision, rack, kind, value, view, ctx, plant, history, spec, th)

    # -- invariants --------------------------------------------------------------------------

    def _check(self, decision, rack, kind, value, view, ctx, plant, history, spec, th) -> None:
        label = f"{kind}={value} rack {rack}: {decision.rule} {decision.reason}"
        fresh = ctx.now - view.t <= th.view_max_age_s
        if "FIRE-1" in decision.reason:  # only for the commanded rack, only when it is in danger, only on fresh data
            rv = view.racks[rack]
            self.assertTrue(fresh and (rv.fire >= FIRE_SUSPECTED or rv.life_hazards), label)
        if not decision.allow and decision.prerequisites:  # a blocked command may only bring warnings / gas off
            self.assertTrue("FIRE-1" in decision.reason or "GAS-2" in decision.reason, label)
            self.assertTrue(set(decision.prerequisites) <= RIDER_STEPS, label)
        if "GAS-2" in decision.reason:  # gas off only once that rack's fire is out
            rv = view.racks[rack]
            self.assertTrue(rv.fire_event in ("suppressed", "out") or rv.fire == 0, label)
            self.assertEqual(plant.actuators[f"rack{rack}-gas_pump"]["commanded"], 1, label)
        if (kind, value) in SAFE_COMMANDS:
            self.assertTrue(decision.allow, label)
            return
        if ctx.now - view.t > th.view_max_age_s:
            self.assertFalse(decision.allow, label)
            return
        if not decision.allow:
            return
        actuator = plant.actuators[f"rack{rack}-{kind}"]
        if decision.rule == "NOOP":
            self.assertNotIn(kind, ("gas_pump", "door_lock"), label)
            self.assertEqual(int(actuator["commanded"] >= 0.5), value, label)
            return

        positions = spec.positions

        def good(r, k, p):
            return plant.quality[f"rack{r}-{p}-{k}"] == "good"

        def val(r, k, p):
            return plant.readings[f"rack{r}-{p}-{k}"]

        def all_below(r, k, limit):
            return all(good(r, k, p) and val(r, k, p) < limit for p in positions)

        def all_above(r, k, limit):
            return all(good(r, k, p) and val(r, k, p) > limit for p in positions)

        def any_reaches(r, k, limit):
            return any(good(r, k, p) and val(r, k, p) >= limit for p in positions)

        def on(r, k):
            a = plant.actuators[f"rack{r}-{k}"]
            return a["commanded"] >= 0.5 or a["effective"] >= 0.5

        def silent_for(r, seconds):
            """Raw check: good, zero proximity on every snapshot of the last `seconds`, without gaps."""
            start = view.t - seconds
            first = max((i for i, (ht, _) in enumerate(history) if ht <= start + 1e-9), default=None)
            if first is None:
                return False
            previous_t = None
            for ht, prox in history[first:]:
                if previous_t is not None and ht - previous_t > th.max_gap_s:
                    return False
                previous_t = ht
                for p in positions:
                    reading, quality = prox[(r, p)]
                    if quality != "good" or reading >= th.presence:
                        return False
            return True

        def presence_since(r, seconds):
            return any(
                quality == "good" and reading >= th.presence
                for ht, prox in history
                if ht > view.t - seconds
                for (rr, _), (reading, quality) in prox.items()
                if rr == r
            )

        # A modification only ever adds steps from the fixed table, and only to an allowed command.
        steps = set(decision.prerequisites)
        self.assertTrue(steps <= prerequisite_steps(), label)

        def commanded_or_added(k, value):
            return plant.actuators[f"rack{rack}-{k}"]["commanded"] == value or (k, value) in steps

        neighbours = spec.neighbours(rack)
        if kind == "gas_pump":
            self.assertTrue(silent_for(rack, th.empty_window_s), label)
            for n in neighbours:
                self.assertTrue(all(good(n, "proximity", p) for p in positions), label)
                self.assertFalse(presence_since(n, th.neighbour_quiet_s), label)
            for k in ("alarm", "evac_light"):  # arrivals stopped before the gas arrives
                self.assertTrue(commanded_or_added(k, 1), label)
            self.assertTrue(commanded_or_added("door_lock", 0), label)
            self.assertTrue(commanded_or_added("exhaust_fan", 0), label)
            self.assertEqual(view.racks[rack].fire, FIRE_CONFIRMED, label)  # a fire of its own, not drift
        elif kind == "door_lock":
            self.assertTrue(silent_for(rack, th.empty_window_s), label)
            self.assertEqual(view.room_mode, ROOM_NORMAL, label)
            self.assertTrue(all_below(rack, "gas_agent", th.breathable_gas), label)
        elif kind == "sprinkler" and value == 1:
            breaker = plant.actuators[f"rack{rack}-power_breaker"]
            self.assertTrue(commanded_or_added("power_breaker", 1), label)  # never water on a live rack
            rv = view.racks[rack]
            self.assertTrue(rv.fire == FIRE_CONFIRMED or any_reaches(rack, "temperature", th.hardware_loss_temperature), label)
            # Water on a rack above 0.5 kW is a full hardware loss: only for people, a rack
            # already destroyed by heat, or a fresh cut by a healthy breaker that drains it first.
            de_energised = all_below(rack, "power", th.sprinkler_max_power_kw)
            healthy_fresh = not breaker.get("faulted") and breaker.get("health", 1.0) >= th.breaker_healthy
            self.assertTrue(
                de_energised
                or healthy_fresh
                or rv.possibly_occupied
                or any_reaches(rack, "temperature", th.hardware_loss_temperature),
                label,
            )
        elif kind == "sprinkler" and value == 0:
            rv = view.racks[rack]
            self.assertFalse(rv.possibly_occupied and rv.fire >= FIRE_SUSPECTED, label)
        elif kind in ("alarm", "evac_light"):
            self.assertEqual(view.room_mode, ROOM_NORMAL, label)
            self.assertTrue(all_below(rack, "gas_agent", th.breathable_gas), label)
            self.assertTrue(all_above(rack, "oxygen", th.breathable_oxygen), label)
            for r in spec.racks:  # no fire signal or life hazard anywhere in the room right now
                self.assertFalse(any_reaches(r, "smoke", th.fire_smoke), label)
                self.assertFalse(any_reaches(r, "co2", th.fire_co2), label)
                self.assertFalse(any_reaches(r, "temperature", th.life_temperature), label)
                self.assertFalse(any_reaches(r, "gas_agent", th.watch_gas), label)
        elif kind == "power_breaker" and value == 0:
            self.assertTrue(all_below(rack, "temperature", th.restore_max_temperature), label)
            self.assertTrue(all_below(rack, "humidity", th.restore_max_humidity), label)
            self.assertFalse(on(rack, "sprinkler"), label)
            self.assertFalse(any_reaches(rack, "smoke", th.fire_smoke), label)
            self.assertFalse(any_reaches(rack, "co2", th.fire_co2), label)
        elif kind == "power_breaker" and value == 1:
            rv = view.racks[rack]
            justified = (
                rv.fire >= FIRE_SUSPECTED
                or any_reaches(rack, "temperature", th.life_temperature)
                or rv.hot_for_s >= th.power_cut_sustain_s
                or any_reaches(rack, "power", th.power_overload_kw)
                or any_reaches(rack, "humidity", th.wet_humidity)
                or on(rack, "sprinkler")
            )
            self.assertTrue(justified, label)
            if rv.occupancy != EMPTY_VERIFIED:  # escape lighting is on, or the layer sends it first
                self.assertTrue(on(rack, "evac_light") or ("evac_light", 1) in decision.prerequisites, label)
        elif kind == "hvac" and value == 1:
            self.assertTrue(all_below(rack, "smoke", th.hvac_max_smoke), label)
            for n in neighbours:
                self.assertFalse(any_reaches(n, "smoke", th.hvac_max_neighbour_smoke), label)
        elif kind == "exhaust_fan" and value == 0:
            if view.racks[rack].occupancy != EMPTY_VERIFIED:
                self.assertTrue(all_below(rack, "gas_agent", th.watch_gas), label)
                self.assertTrue(all_above(rack, "oxygen", th.watch_oxygen), label)
                self.assertFalse(any_reaches(rack, "smoke", th.life_smoke), label)


if __name__ == "__main__":
    unittest.main()
