import unittest

from helpers import Feeder, PlantState, event, make_estimator
from safetylayer.estimator import (
    CLEARING,
    EMPTY_VERIFIED,
    FIRE_CONFIRMED,
    FIRE_NONE,
    FIRE_SUSPECTED,
    OCCUPIED,
    ROOM_HOLD,
    ROOM_INCIDENT,
    ROOM_NORMAL,
    UNKNOWN,
    UNVERIFIED,
)


class EstimatorTestCase(unittest.TestCase):
    def setUp(self):
        self.estimator, self.spec, self.th = make_estimator()
        self.plant = PlantState()
        self.feed = Feeder(self.estimator, self.plant)


class OccupancyTests(EstimatorTestCase):
    def test_empty_needs_a_full_window_of_good_silent_readings(self):
        view = self.feed.run(14.5)
        self.assertEqual(view.racks[3].occupancy, UNVERIFIED)
        view = self.feed.run(0)
        self.assertEqual(view.racks[3].occupancy, EMPTY_VERIFIED)

    def test_any_reading_at_the_presence_floor_is_a_person(self):
        self.feed.run(20)
        self.plant.set(3, "proximity", 0.05, position="bottom")
        view = self.feed.run(0)
        self.assertEqual(view.racks[3].occupancy, OCCUPIED)

    def test_presence_then_clearing_then_empty(self):
        self.feed.run(20)
        self.plant.set(3, "proximity", 0.4)
        self.assertEqual(self.feed.run(0.5).racks[3].occupancy, OCCUPIED)
        self.plant.set(3, "proximity", 0.0)
        self.assertEqual(self.feed.run(2.0).racks[3].occupancy, OCCUPIED)  # seen 2.5 s ago
        self.assertEqual(self.feed.run(11.0).racks[3].occupancy, CLEARING)  # seen 14 s ago
        self.assertEqual(self.feed.run(1.0).racks[3].occupancy, EMPTY_VERIFIED)  # silent for 15 s

    def test_a_stale_sensor_is_unknown_and_restarts_the_window(self):
        self.assertEqual(self.feed.run(20).racks[5].occupancy, EMPTY_VERIFIED)
        self.plant.set_quality(5, "proximity", "stale", position="bottom")
        view = self.feed.run(0)
        self.assertEqual(view.racks[5].occupancy, UNKNOWN)
        self.assertIn("bottom stale", view.racks[5].occupancy_detail)
        self.plant.set_quality(5, "proximity", "good", position="bottom")
        self.assertEqual(self.feed.run(14.0).racks[5].occupancy, UNVERIFIED)
        self.assertEqual(self.feed.run(1.0).racks[5].occupancy, EMPTY_VERIFIED)

    def test_a_missing_value_counts_as_unknown_too(self):
        self.feed.run(20)
        self.plant.set(5, "proximity", None, position="top")
        self.assertEqual(self.feed.run(0).racks[5].occupancy, UNKNOWN)

    def test_a_gap_in_polling_restarts_the_window(self):
        self.feed.run(20)
        self.assertEqual(self.feed.at(30.0).racks[2].occupancy, UNVERIFIED)
        self.assertEqual(self.feed.run(14.5).racks[2].occupancy, EMPTY_VERIFIED)

    def test_an_arrival_nobody_saw_is_unknown(self):
        self.feed.run(20)
        view = self.feed.run(0, events=(event(20.5, 4, "occupants_entered", stay_ticks=60),))
        self.assertEqual(view.racks[4].occupancy, UNKNOWN)
        self.assertEqual(self.feed.run(30).racks[4].occupancy, UNKNOWN)

    def test_an_arrival_that_was_seen_and_left(self):
        self.feed.run(20)
        self.plant.set(4, "proximity", 0.6)
        view = self.feed.run(5, events=(event(20.5, 4, "occupants_entered", stay_ticks=60),))
        self.assertEqual(view.racks[4].occupancy, OCCUPIED)
        self.plant.set(4, "proximity", 0.0)
        self.assertEqual(self.feed.run(10).racks[4].occupancy, CLEARING)
        self.assertEqual(self.feed.run(10).racks[4].occupancy, EMPTY_VERIFIED)


class FireTests(EstimatorTestCase):
    def test_one_smoke_sensor_is_only_suspected(self):
        self.plant.set(3, "smoke", 12.0, position="top")
        self.assertEqual(self.feed.run(1).racks[3].fire, FIRE_SUSPECTED)

    def test_two_independent_sensors_confirm(self):
        self.plant.set(3, "smoke", 12.0)
        self.assertEqual(self.feed.run(1).racks[3].fire, FIRE_CONFIRMED)

    def test_a_fire_event_confirms(self):
        view = self.feed.run(1, events=(event(0.0, 7, "fire_ignition", cause="random_fault"),))
        self.assertEqual(view.racks[7].fire, FIRE_CONFIRMED)
        self.assertEqual(view.room_mode, ROOM_INCIDENT)

    def test_an_old_fire_event_without_smoke_or_heat_is_only_suspected(self):
        view = self.feed.run(1, events=(event(0.0, 2, "fire_flaming"),))
        self.assertEqual(view.racks[2].fire, FIRE_CONFIRMED)
        view = self.feed.run(70)  # e.g. remembered across a plant reset: nothing burns any more
        self.assertEqual(view.racks[2].fire, FIRE_SUSPECTED)
        self.assertIn("no smoke", view.racks[2].fire_detail)

    def test_an_old_fire_event_with_smoke_stays_confirmed(self):
        self.feed.run(1, events=(event(0.0, 9, "fire_smouldering"),))
        self.plant.set(9, "smoke", 15.0, position="top")
        self.assertEqual(self.feed.run(70).racks[9].fire, FIRE_CONFIRMED)

    def test_smoke_drifting_from_a_burning_neighbour_is_not_a_fire_here(self):
        self.plant.set(4, "smoke", 40.0)
        self.plant.set(3, "smoke", 15.0)
        view = self.feed.run(1, events=(event(0.0, 4, "fire_flaming"),))
        self.assertEqual(view.racks[4].fire, FIRE_CONFIRMED)
        self.assertEqual(view.racks[3].fire, FIRE_SUSPECTED)

    def test_a_fast_temperature_rise_is_a_fire_signal(self):
        view = None
        for i in range(10):  # +4 °C per second at the top
            self.plant.set(6, "temperature", 25.0 + 2.0 * i, position="top")
            view = self.feed.run(0)
        self.assertEqual(view.racks[6].fire, FIRE_SUSPECTED)
        self.plant.set(6, "co2", 2500.0, position="bottom")
        self.assertEqual(self.feed.run(0).racks[6].fire, FIRE_CONFIRMED)

    def test_a_suppressed_fire_stays_suspected_for_a_while(self):
        self.feed.run(1, events=(event(0.0, 2, "fire_ignition"),))
        view = self.feed.run(1, events=(event(self.feed.t, 2, "suppressed_by_water"),))
        self.assertEqual(view.racks[2].fire, FIRE_SUSPECTED)
        self.assertEqual(self.feed.run(118).racks[2].fire, FIRE_SUSPECTED)
        self.assertEqual(self.feed.run(5).racks[2].fire, FIRE_NONE)


class HazardTests(EstimatorTestCase):
    def test_life_hazards_use_the_dangerous_direction(self):
        self.plant.set(8, "oxygen", 16.5, position="bottom")
        self.plant.set(8, "gas_agent", 6.0, position="bottom")
        rack = self.feed.run(0).racks[8]
        self.assertEqual(rack.values["oxygen"], 16.5)
        self.assertIn("oxygen 16.5%", rack.life_hazards)
        self.assertTrue(any(h.startswith("gas agent") for h in rack.life_hazards))

    def test_a_stale_position_makes_the_value_incomplete(self):
        self.plant.set(8, "temperature", 70.0, position="bottom", quality="stale")
        rack = self.feed.run(0).racks[8]
        self.assertFalse(rack.complete["temperature"])
        self.assertEqual(rack.values["temperature"], 25.0)
        self.assertFalse(rack.known_below("temperature", 45.0))

    def test_the_room_goes_incident_then_hold_then_normal(self):
        self.plant.set(5, "smoke", 30.0)
        self.assertEqual(self.feed.run(5).room_mode, ROOM_INCIDENT)
        self.plant.set(5, "smoke", 0.0)
        self.assertEqual(self.feed.run(30).room_mode, ROOM_HOLD)
        self.assertEqual(self.feed.run(31).room_mode, ROOM_NORMAL)


class ActuatorTests(EstimatorTestCase):
    def test_on_time_and_unknown_actuators(self):
        self.plant.actuate(3, "alarm", 1)
        self.feed.run(4)
        self.assertAlmostEqual(self.feed.run(0).racks[3].actuators["alarm"].on_for_s, 4.5)
        del self.plant.actuators["rack3-hvac"]
        self.assertFalse(self.feed.run(0).racks[3].actuators["hvac"].known)


if __name__ == "__main__":
    unittest.main()
