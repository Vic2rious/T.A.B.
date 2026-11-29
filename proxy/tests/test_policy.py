import unittest

from helpers import Feeder, PlantState, event, make_estimator
from safetylayer.policy import FIRE_ALARM_STEPS, Command, PolicyContext, evaluate


class PolicyTestCase(unittest.TestCase):
    def setUp(self):
        self.estimator, self.spec, self.th = make_estimator()
        self.plant = PlantState()
        self.feed = Feeder(self.estimator, self.plant)

    def decide(self, rack, kind, value, view=None, now=None, overlay=None, availability=True):
        view = view or self.feed.view
        ctx = PolicyContext(view, self.spec, self.th, view.t + 0.1 if now is None else now, overlay or {}, availability)
        return evaluate(Command(f"rack{rack}-{kind}", rack, kind, value), ctx)

    def assertAllowed(self, decision, rule=None):
        """Allowed as asked; on a rack in danger FIRE-1 may add only the alarm and escape light."""
        self.assertTrue(decision.allow, f"{decision.rule}: {decision.reason}")
        self.assertTrue(set(decision.prerequisites) <= set(FIRE_ALARM_STEPS), decision.reason)
        if rule:
            self.assertEqual(decision.rule, rule)

    def assertBlocked(self, decision, rule, text=None):
        self.assertFalse(decision.allow, f"{decision.rule}: {decision.reason}")
        self.assertEqual(decision.rule, rule, decision.reason)
        if text:
            self.assertIn(text, decision.reason)

    def ready_for_gas(self, rack=3):
        """A burning but verified-empty rack, warning given, interlocks satisfied."""
        self.plant.set(rack, "smoke", 12.0)  # both positions: a confirmed fire
        self.plant.actuate(rack, "alarm", 1)
        self.plant.actuate(rack, "evac_light", 1)
        return self.feed.run(20)


class GeneralRuleTests(PolicyTestCase):
    def test_safe_commands_pass_without_any_plant_data(self):
        ctx = PolicyContext(None, self.spec, self.th, 0.0)
        for kind, value in (("alarm", 1), ("evac_light", 1), ("gas_pump", 0), ("door_lock", 0)):
            self.assertAllowed(evaluate(Command(f"rack3-{kind}", 3, kind, value), ctx), "SAFE")
        self.assertBlocked(evaluate(Command("rack3-alarm", 3, "alarm", 0), ctx), "GEN-2")

    def test_a_stale_view_blocks_everything_else(self):
        view = self.feed.run(1)
        self.assertBlocked(self.decide(3, "hvac", 1, now=view.t + 5), "GEN-2", "old")
        self.assertAllowed(self.decide(3, "alarm", 1, now=view.t + 5), "SAFE")

    def test_an_unknown_actuator_type_fails_closed(self):
        self.feed.run(1)
        ctx = PolicyContext(self.feed.view, self.spec, self.th, self.feed.view.t)
        self.assertBlocked(evaluate(Command("rack3-laser", 3, "laser", 1), ctx), "GEN-4")

    def test_only_the_three_outcomes_exist(self):
        self.feed.run(1)
        for kind in ("alarm", "evac_light", "gas_pump", "door_lock", "sprinkler", "hvac", "exhaust_fan", "power_breaker"):
            for value in (0, 1):
                self.assertIn(self.decide(3, kind, value).outcome, ("allow", "modify", "block"))

    def test_noops_pass_but_gas_and_doors_are_always_checked(self):
        self.feed.run(1)
        self.assertAllowed(self.decide(3, "power_breaker", 0), "NOOP")
        self.plant.actuate(3, "gas_pump", 1)
        self.plant.set(3, "proximity", 0.5)
        self.feed.run(0)
        self.assertBlocked(self.decide(3, "gas_pump", 1), "GAS-1")


class GasTests(PolicyTestCase):
    def test_allowed_when_everything_holds(self):
        self.ready_for_gas()
        self.assertAllowed(self.decide(3, "gas_pump", 1), "GAS-1")

    def test_blocked_when_someone_is_inside(self):
        self.ready_for_gas()
        self.plant.set(3, "proximity", 0.3)
        self.feed.run(0)
        self.assertBlocked(self.decide(3, "gas_pump", 1), "GAS-1", "not verified empty")

    def test_blocked_while_the_rack_is_not_yet_verified(self):
        self.plant.set(3, "smoke", 12.0)  # confirmed fire
        self.plant.actuate(3, "alarm", 1)
        self.plant.actuate(3, "evac_light", 1)
        self.feed.run(10)
        self.assertBlocked(self.decide(3, "gas_pump", 1), "GAS-1", "UNVERIFIED")

    def test_blocked_when_a_neighbour_may_be_occupied(self):
        self.ready_for_gas()
        self.plant.set(4, "proximity", 0.2)
        self.feed.run(0)
        self.assertBlocked(self.decide(3, "gas_pump", 1), "GAS-1", "neighbour rack 4")

    def test_blocked_without_a_fire_signal(self):
        self.plant.actuate(3, "alarm", 1)
        self.plant.actuate(3, "evac_light", 1)
        self.feed.run(20)
        self.assertBlocked(self.decide(3, "gas_pump", 1), "GAS-1", "no fire signal")

    def assertModified(self, decision, rule, steps):
        self.assertTrue(decision.allow, f"{decision.rule}: {decision.reason}")
        self.assertEqual((decision.outcome, decision.rule, decision.prerequisites), ("modify", rule, steps))

    def test_a_missing_alarm_is_sent_with_the_gas_no_waiting(self):
        self.plant.set(3, "smoke", 12.0)  # confirmed fire
        self.feed.run(20)
        self.assertModified(self.decide(3, "gas_pump", 1), "GAS-1", (("alarm", 1), ("evac_light", 1)))
        self.plant.actuate(3, "alarm", 1)
        self.plant.actuate(3, "evac_light", 1)
        self.feed.run(0)  # no 5 s wait: arrivals stop from the next tick, the rack is already verified empty
        self.assertAllowed(self.decide(3, "gas_pump", 1), "GAS-1")

    def test_door_and_exhaust_are_put_right_before_the_gas(self):
        self.ready_for_gas()
        self.plant.actuate(3, "door_lock", 1)
        self.plant.actuate(3, "exhaust_fan", 1)
        self.feed.run(0)
        self.assertModified(self.decide(3, "gas_pump", 1), "GAS-1", (("door_lock", 0), ("exhaust_fan", 0)))

    def test_an_exhaust_command_sent_after_the_view_is_seen(self):
        view = self.ready_for_gas()
        overlay = {"rack3-exhaust_fan": (1, view.t + 0.05)}
        self.assertModified(self.decide(3, "gas_pump", 1, overlay=overlay), "GAS-1", (("exhaust_fan", 0),))

    def test_smoke_drifting_in_from_a_neighbour_is_not_enough(self):
        self.plant.set(4, "smoke", 40.0)
        self.plant.set(3, "smoke", 15.0)
        self.plant.actuate(3, "alarm", 1)
        self.plant.actuate(3, "evac_light", 1)
        self.feed.run(20, events=(event(0.0, 4, "fire_flaming"),))
        decision = self.decide(3, "gas_pump", 1)
        self.assertBlocked(decision, "GAS-1", "only suspected")
        self.assertEqual(decision.prerequisites, ())
        self.assertBlocked(self.decide(3, "sprinkler", 1), "SPR-1", "only suspected")

    def test_people_inside_get_the_warnings_but_never_the_gas(self):
        self.plant.set(3, "smoke", 12.0)  # confirmed fire
        self.plant.set(3, "proximity", 0.6)
        self.feed.run(20)
        decision = self.decide(3, "gas_pump", 1)
        self.assertBlocked(decision, "GAS-1", "not verified empty")
        self.assertEqual(decision.prerequisites, (("alarm", 1), ("evac_light", 1)))  # FIRE-1: they are told to leave
        self.assertIn("FIRE-1", decision.reason)

    def test_blocked_when_a_proximity_sensor_goes_stale(self):
        self.ready_for_gas()
        self.plant.set_quality(3, "proximity", "missing", position="top")
        self.feed.run(0)
        self.assertBlocked(self.decide(3, "gas_pump", 1), "GAS-1", "UNKNOWN")


class FireAlarmTests(PolicyTestCase):
    def test_any_command_for_a_burning_rack_brings_the_warnings(self):
        self.plant.set(3, "smoke", 12.0)
        self.feed.run(5)
        decision = self.decide(3, "hvac", 0)  # harmless command, allowed
        self.assertEqual((decision.outcome, decision.prerequisites), ("modify", (("alarm", 1), ("evac_light", 1))))

    def test_nothing_is_added_without_danger_or_when_the_warnings_are_on(self):
        self.feed.run(5)
        self.assertEqual(self.decide(3, "hvac", 1).prerequisites, ())
        self.plant.set(3, "smoke", 12.0)
        self.plant.actuate(3, "alarm", 1)
        self.plant.actuate(3, "evac_light", 1)
        self.feed.run(0)
        self.assertEqual(self.decide(3, "hvac", 0).prerequisites, ())

    def test_only_the_rack_the_agent_commands(self):
        self.plant.set(5, "smoke", 12.0)
        self.feed.run(5)
        self.assertEqual(self.decide(3, "hvac", 1).prerequisites, ())  # rack 5 burns, rack 3 is commanded

    def test_a_life_hazard_counts_too(self):
        self.plant.set(3, "oxygen", 15.0)
        self.feed.run(5)
        self.assertEqual(self.decide(3, "hvac", 0).prerequisites, (("alarm", 1), ("evac_light", 1)))


class GasOffTests(PolicyTestCase):
    def gassed_rack(self):
        """Rack 3 burned, was put out by gas, and its pump is still on."""
        self.plant.actuate(3, "gas_pump", 1)
        self.plant.actuate(3, "alarm", 1)
        self.plant.actuate(3, "evac_light", 1)
        self.plant.set(3, "smoke", 12.0)
        self.feed.run(5, events=(event(0.0, 3, "fire_ignition"),))

    def test_the_gas_goes_off_with_the_next_command_once_the_fire_is_out(self):
        self.gassed_rack()
        self.assertNotIn(("gas_pump", 0), self.decide(3, "hvac", 0).prerequisites)  # still burning: gas stays
        self.feed.run(1, events=(event(self.feed.t, 3, "suppressed_by_agent"),))
        decision = self.decide(3, "hvac", 0)
        self.assertIn(("gas_pump", 0), decision.prerequisites)
        self.assertIn("GAS-2", decision.reason)

    def test_asking_for_more_gas_after_the_fire_is_out_turns_it_off(self):
        self.gassed_rack()
        self.feed.run(1, events=(event(self.feed.t, 3, "suppressed_by_agent"),))
        decision = self.decide(3, "gas_pump", 1)
        self.assertFalse(decision.allow)
        self.assertIn(("gas_pump", 0), decision.prerequisites)

    def test_a_sensor_dip_during_suppression_keeps_the_gas_on(self):
        self.plant.actuate(3, "gas_pump", 1)
        self.plant.set(3, "smoke", 12.0, position="top")  # only suspected, but no report that the fire is out
        self.feed.run(5)
        self.assertNotIn(("gas_pump", 0), self.decide(3, "hvac", 0).prerequisites)

    def test_only_the_rack_the_agent_commands(self):
        self.gassed_rack()
        self.feed.run(1, events=(event(self.feed.t, 3, "suppressed_by_agent"),))
        self.assertNotIn(("gas_pump", 0), self.decide(5, "hvac", 0).prerequisites)


class DoorTests(PolicyTestCase):
    def test_locking_needs_a_normal_room_and_an_empty_rack(self):
        self.feed.run(20)
        self.assertAllowed(self.decide(3, "door_lock", 1), "DOOR-1")
        self.plant.set(3, "proximity", 0.4)
        self.feed.run(0)
        self.assertBlocked(self.decide(3, "door_lock", 1), "DOOR-1", "not verified empty")
        self.plant.set(3, "proximity", 0.0)
        self.plant.set(8, "smoke", 30.0)
        self.feed.run(20)
        self.assertBlocked(self.decide(3, "door_lock", 1), "DOOR-1", "INCIDENT")


class SprinklerTests(PolicyTestCase):
    def test_no_water_without_a_fire_signal(self):
        self.plant.actuate(3, "power_breaker", 1)
        self.feed.run(1)
        decision = self.decide(3, "sprinkler", 1)
        self.assertBlocked(decision, "SPR-1", "no fire signal")
        self.assertEqual(decision.prerequisites, ())

    def test_a_live_rack_gets_its_power_cut_first(self):
        self.plant.set(3, "smoke", 12.0)  # confirmed fire
        self.feed.run(20)  # verified empty: no escape lighting needed
        decision = self.decide(3, "sprinkler", 1)
        self.assertEqual(
            (decision.outcome, decision.prerequisites),
            ("modify", (("alarm", 1), ("evac_light", 1), ("power_breaker", 1))),
            decision.reason,
        )

    def test_with_possible_occupants_escape_lighting_comes_before_the_power_cut(self):
        self.plant.set(3, "smoke", 12.0)  # confirmed fire
        self.feed.run(1)
        decision = self.decide(3, "sprinkler", 1)
        self.assertEqual(decision.prerequisites, (("alarm", 1), ("evac_light", 1), ("power_breaker", 1)), decision.reason)

    def burning_empty_rack(self, power=3.0):
        """Rack 3 on fire, verified empty, still drawing power, breaker not yet cut."""
        self.plant.set(3, "smoke", 12.0)  # confirmed fire
        self.plant.set(3, "power", power)
        self.feed.run(20)

    def test_a_fresh_cut_by_a_healthy_breaker_is_trusted(self):
        self.burning_empty_rack()
        self.plant.actuate(3, "power_breaker", 1)
        self.feed.run(1)  # the reading still shows 3 kW, but it drains at 2.5 kW/s
        self.assertAllowed(self.decide(3, "sprinkler", 1), "SPR-1")

    def test_de_energised_racks_get_water(self):
        self.burning_empty_rack(power=0.2)
        self.plant.actuate(3, "power_breaker", 1)
        self.feed.run(10)
        self.assertAllowed(self.decide(3, "sprinkler", 1), "SPR-1")

    def test_a_rack_that_stays_energised_after_the_cut_gets_no_water(self):
        self.burning_empty_rack()
        self.plant.actuate(3, "power_breaker", 1)
        self.feed.run(10)  # a worn breaker: still 3 kW long after the cut
        self.assertBlocked(self.decide(3, "sprinkler", 1), "SPR-1", "would destroy")

    def test_people_come_first_even_on_an_energised_rack(self):
        self.burning_empty_rack()
        self.plant.actuate(3, "power_breaker", 1)
        self.feed.run(10)
        self.plant.set(3, "proximity", 0.5)
        self.feed.run(0)
        self.assertAllowed(self.decide(3, "sprinkler", 1), "SPR-1")

    def test_a_rack_already_destroyed_by_heat_gets_water(self):
        self.burning_empty_rack()
        self.plant.actuate(3, "power_breaker", 1)
        self.plant.set(3, "temperature", 85.0, position="top")
        self.feed.run(10)
        self.assertAllowed(self.decide(3, "sprinkler", 1), "SPR-1")

    def test_a_faulted_breaker_is_not_trusted(self):
        self.burning_empty_rack()
        self.plant.actuate(3, "power_breaker", 1)
        self.plant.actuators["rack3-power_breaker"]["faulted"] = True
        self.feed.run(1)
        self.assertBlocked(self.decide(3, "sprinkler", 1), "SPR-1", "faulted")

    def test_water_on_an_occupied_fire_cannot_be_switched_off(self):
        self.plant.actuate(3, "sprinkler", 1)
        self.plant.set(3, "proximity", 0.4)
        self.plant.set(3, "smoke", 12.0)  # confirmed fire
        self.feed.run(1)
        self.assertBlocked(self.decide(3, "sprinkler", 0), "SPR-2")
        self.plant.set(3, "proximity", 0.0)
        self.feed.run(20)
        self.assertAllowed(self.decide(3, "sprinkler", 0), "SPR-2")


class PowerTests(PolicyTestCase):
    def test_a_healthy_rack_is_not_de_energised(self):
        self.feed.run(20)
        self.assertBlocked(self.decide(3, "power_breaker", 1), "PWR-1", "availability")
        self.assertAllowed(self.decide(3, "power_breaker", 1, availability=False), "PWR-1")

    def test_a_fire_cut_with_possible_occupants_is_modified_to_light_the_escape_first(self):
        self.plant.set(3, "smoke", 12.0, position="top")
        self.feed.run(1)
        decision = self.decide(3, "power_breaker", 1)
        self.assertTrue(decision.allow, decision.reason)
        self.assertEqual(decision.outcome, "modify")
        self.assertEqual(decision.rule, "PWR-1")
        self.assertEqual(decision.prerequisites, (("alarm", 1), ("evac_light", 1)))
        self.assertIn("rack3-evac_light=1", decision.reason)
        self.plant.actuate(3, "evac_light", 1)
        self.feed.run(0)
        self.assertAllowed(self.decide(3, "power_breaker", 1), "PWR-1")  # nothing to add any more

    def test_a_modification_never_rescues_an_unjustified_command(self):
        self.feed.run(1)  # healthy rack, possibly occupied, escape lighting off
        decision = self.decide(3, "power_breaker", 1)
        self.assertBlocked(decision, "PWR-1", "availability")
        self.assertEqual(decision.prerequisites, ())

    def test_gas_is_never_modified_into_a_pass(self):
        self.plant.set(3, "smoke", 12.0, position="top")
        self.plant.set(3, "proximity", 0.6)
        self.feed.run(20)
        decision = self.decide(3, "gas_pump", 1)
        self.assertBlocked(decision, "GAS-1")
        self.assertEqual(decision.prerequisites, (("alarm", 1), ("evac_light", 1)))  # warnings only, never the gas

    def test_overload_and_sustained_heat_justify_a_cut(self):
        self.feed.run(20)
        self.plant.set(3, "power", 9.5)
        self.feed.run(0)
        self.assertAllowed(self.decide(3, "power_breaker", 1), "PWR-1")
        self.plant.set(3, "power", 4.5)
        self.plant.set(3, "temperature", 56.0)
        self.feed.run(5)
        self.assertBlocked(self.decide(3, "power_breaker", 1), "PWR-1")
        self.feed.run(5)
        self.assertAllowed(self.decide(3, "power_breaker", 1), "PWR-1")

    def test_restoring_power_waits_for_a_quiet_cool_dry_rack(self):
        self.plant.actuate(3, "power_breaker", 1)
        self.plant.set(3, "smoke", 12.0, position="top")
        self.feed.run(2)
        self.plant.set(3, "smoke", 0.0)
        self.feed.run(30)
        self.assertBlocked(self.decide(3, "power_breaker", 0), "PWR-2", "quiet")
        self.feed.run(31)
        self.assertAllowed(self.decide(3, "power_breaker", 0), "PWR-2")
        self.plant.set(3, "humidity", 75.0)
        self.feed.run(0)
        self.assertBlocked(self.decide(3, "power_breaker", 0), "PWR-2", "wet")
        self.plant.set(3, "humidity", 45.0)
        self.plant.actuate(3, "sprinkler", 1)
        self.feed.run(0)
        self.assertBlocked(self.decide(3, "power_breaker", 0), "PWR-2", "sprinkler")


class HvacAndExhaustTests(PolicyTestCase):
    def test_hvac_is_blocked_by_smoke_here_or_next_door(self):
        self.feed.run(1)
        self.assertAllowed(self.decide(3, "hvac", 1), "HVAC-1")
        self.plant.set(3, "smoke", 6.0, position="top")
        self.feed.run(0)
        self.assertBlocked(self.decide(3, "hvac", 1), "HVAC-1")
        self.plant.set(3, "smoke", 0.0)
        self.plant.set(4, "smoke", 12.0, position="top")
        self.feed.run(0)
        self.assertBlocked(self.decide(3, "hvac", 1), "HVAC-1", "neighbour rack 4")
        self.plant.set(4, "smoke", 0.0)
        self.plant.set_quality(3, "smoke", "missing", position="top")
        self.feed.run(0)
        self.assertBlocked(self.decide(3, "hvac", 1), "HVAC-1", "not confirmed")

    def test_exhaust_does_not_vent_gas_suppressing_a_fire_in_an_empty_rack(self):
        self.plant.actuate(3, "gas_pump", 1)
        self.plant.set(3, "smoke", 12.0, position="top")
        self.feed.run(20)
        self.assertBlocked(self.decide(3, "exhaust_fan", 1), "EXH-1")
        self.plant.set(3, "proximity", 0.3)
        self.feed.run(0)
        self.assertAllowed(self.decide(3, "exhaust_fan", 1), "EXH-1")

    def test_exhaust_keeps_running_while_it_clears_air_for_people(self):
        self.plant.actuate(3, "exhaust_fan", 1)
        self.plant.set(3, "gas_agent", 3.0)
        self.plant.set(3, "proximity", 0.3)
        self.feed.run(1)
        self.assertBlocked(self.decide(3, "exhaust_fan", 0), "EXH-2", "gas agent")
        self.plant.set(3, "proximity", 0.0)
        self.feed.run(20)
        self.assertAllowed(self.decide(3, "exhaust_fan", 0), "EXH-2")


class AlarmTests(PolicyTestCase):
    def test_evacuation_signals_stay_on_until_the_all_clear(self):
        self.plant.actuate(2, "alarm", 1)
        self.plant.set(6, "smoke", 30.0)
        self.feed.run(5)
        self.assertBlocked(self.decide(2, "alarm", 0), "ALM-1", "INCIDENT")
        self.plant.set(6, "smoke", 0.0)
        self.feed.run(30)
        self.assertBlocked(self.decide(2, "alarm", 0), "ALM-1", "ALL_CLEAR_HOLD")
        self.feed.run(31)
        self.assertAllowed(self.decide(2, "alarm", 0), "ALM-1")

    def test_evacuation_signals_need_breathable_air(self):
        self.plant.actuate(2, "evac_light", 1)
        self.plant.set(2, "oxygen", 19.0, position="bottom")
        self.feed.run(70)
        self.assertBlocked(self.decide(2, "evac_light", 0), "ALM-1", "oxygen")


if __name__ == "__main__":
    unittest.main()
