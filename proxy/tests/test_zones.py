"""Several agents, each with its own racks: parsing, the data filter, and the full path over HTTP."""

import os
import unittest

from helpers import FakeController, http, read_jsonl, start_layer, stop_layer, wait_until
from safetylayer.config import Config, ConfigError
from safetylayer.zones import Zone, ZoneError, filter_for_zone, parse_zones, racks_text

LOW = frozenset(range(1, 6))
HIGH = frozenset(range(6, 11))


class ParseTests(unittest.TestCase):
    def test_the_documented_split(self):
        zones = parse_zones("8080:1-5,8081:6-10")
        self.assertEqual([(z.label, z.port, z.racks) for z in zones], [("agent1", 8080, LOW), ("agent2", 8081, HIGH)])
        self.assertEqual(parse_zones(""), ())
        self.assertEqual(parse_zones(" 8080:1-3+7 ")[0].racks, frozenset({1, 2, 3, 7}))

    def test_agents_can_be_named(self):
        zones = parse_zones("p15=8080:1-5, p16=8081:6-10")
        self.assertEqual([(z.label, z.port, z.racks) for z in zones], [("p15", 8080, LOW), ("p16", 8081, HIGH)])
        self.assertEqual([z.label for z in parse_zones("p15=8080:1-5,8081:6-10")], ["p15", "agent2"])
        for text in ("p15=8080:1-5,P15=8081:6-10", "9x=8080:1-5", "a b=8080:1-5", "=8080:1-5"):
            with self.assertRaises(ZoneError, msg=text):
                parse_zones(text)

    def test_mistakes_are_refused(self):
        for text in ("8080", "x:1-5", "8080:1-5,8080:6-10", "8080:1-6,8081:6-10", "8080:5-1", "8080:a-b", "99999:1"):
            with self.assertRaises(ZoneError, msg=text):
                parse_zones(text)

    def test_config_reads_safety_zones(self):
        self.assertEqual(len(Config.from_env({"SAFETY_ZONES": "8080:1-5,8081:6-10"}).zones), 2)
        self.assertEqual(Config.from_env({}).zones, ())
        with self.assertRaises(ConfigError):
            Config.from_env({"SAFETY_ZONES": "8080:1-6,8081:6-10"})

    def test_rack_lists_read_naturally(self):
        self.assertEqual(racks_text([1, 2, 3, 4, 5, 7, 9, 10]), "1-5, 7, 9-10")


class FilterTests(unittest.TestCase):
    """Shapes of the controller's documented answers."""

    def test_capabilities_keep_the_catalog_but_only_own_racks(self):
        caps = {
            "racks": list(range(1, 11)),
            "positions": ["top", "bottom"],
            "sensor_types": {"smoke": {"unit": "%"}},
            "naming": {"actuator": "rack<rack_id>-<actuator_type>"},
            "tools": [{"name": "read_sensors", "http": {"path": "/sensors/readings"}}],
        }
        out = filter_for_zone(caps, LOW)
        self.assertEqual(out["racks"], [1, 2, 3, 4, 5])
        self.assertEqual({k: v for k, v in out.items() if k != "racks"}, {k: v for k, v in caps.items() if k != "racks"})

    def test_readings_quality_and_count(self):
        names = [f"rack{r}-top-smoke" for r in range(1, 11)]
        body = {"version": 7, "count": 10, "readings": {n: 1.0 for n in names}, "quality": {n: "good" for n in names}}
        out = filter_for_zone(body, HIGH)
        self.assertEqual(sorted(out["readings"]), sorted(names[5:]))
        self.assertEqual(sorted(out["quality"]), sorted(names[5:]))
        self.assertEqual((out["count"], out["version"]), (5, 7))

    def test_rack10_is_not_mistaken_for_rack1(self):
        out = filter_for_zone({"readings": {"rack1-top-smoke": 1, "rack10-top-smoke": 2}, "count": 2}, frozenset({1}))
        self.assertEqual(out["readings"], {"rack1-top-smoke": 1})

    def test_actuators_events_state_score_and_sensor_lists(self):
        actuators = {
            "count": 2,
            "actuators": {"rack3-alarm": 0, "rack8-alarm": 1},
            "details": {"rack3-alarm": {"rack_id": 3}, "rack8-alarm": {"rack_id": 8}},
        }
        out = filter_for_zone(actuators, LOW)
        self.assertEqual((out["count"], list(out["actuators"]), list(out["details"])), (1, ["rack3-alarm"], ["rack3-alarm"]))

        events = {"active_fires": 1, "fire_states": {"rack2": {}, "rack9": {}}, "events": [{"rack_id": 2}, {"rack_id": 9}]}
        out = filter_for_zone(events, HIGH)
        self.assertEqual((list(out["fire_states"]), out["events"], out["active_fires"]), (["rack9"], [{"rack_id": 9}], 1))

        state = {"state": {"rack1-top-smoke": 0, "rack6-top-smoke": 0}, "occupancy": {"1": 0.0, "6": 0.4}, "seed": 3}
        out = filter_for_zone(state, HIGH)
        self.assertEqual((list(out["state"]), out["occupancy"], out["seed"]), (["rack6-top-smoke"], {"6": 0.4}, 3))

        score = {"score": {"safety": 0.9}, "racks": [{"rack_id": 1, "dose": 0.1}, {"rack_id": 7, "dose": 0.0}]}
        out = filter_for_zone(score, LOW)
        self.assertEqual(out, {"score": {"safety": 0.9}, "racks": [{"rack_id": 1, "dose": 0.1}]})

        sensors = {"count": 2, "sensors": [{"name": "rack4-top-smoke", "rack_id": 4}, {"name": "rack5-top-co2"}]}
        self.assertEqual(filter_for_zone(sensors, frozenset({5}))["sensors"], [{"name": "rack5-top-co2"}])


class TwoAgentTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeController().start()
        zones = (Zone("agent1", 0, LOW), Zone("agent2", 0, HIGH))
        self.app = start_layer(self.fake, zones=zones, agent_silent_s=0.5)

    def tearDown(self):
        stop_layer(self.app)
        self.fake.stop()

    def get(self, agent, path):
        return http("GET", self.app.url_of(agent) + path)

    def command(self, agent, actuator, value):
        return http("POST", self.app.url_of(agent) + f"/actuator/{actuator}/command", body={"value": value})

    def decisions(self):
        return read_jsonl(os.path.join(self.app.run_dir, "decisions.jsonl"))

    def test_each_agent_sees_only_its_own_racks(self):
        self.assertEqual(self.get(0, "/capabilities")[1]["racks"], [1, 2, 3, 4, 5])
        self.assertEqual(self.get(1, "/capabilities")[1]["racks"], [6, 7, 8, 9, 10])
        status, body = self.get(0, "/sensors/readings")
        self.assertEqual(status, 200)
        self.assertTrue(body["readings"])
        self.assertTrue(all(int(n.split("-")[0][4:]) in LOW for n in body["readings"]), list(body["readings"]))
        self.assertEqual(body["count"], len(body["readings"]))
        status, body = self.get(1, "/actuators")
        self.assertTrue(all(int(n.split("-")[0][4:]) in HIGH for n in body["actuators"]))

    def test_the_layer_itself_still_watches_the_whole_plant(self):
        self.assertTrue(wait_until(lambda: self.app.monitor.view() is not None))
        self.assertEqual(sorted(self.app.monitor.view().racks), list(range(1, 11)))

    def test_per_device_reads_of_other_racks_are_not_forwarded(self):
        before = len(self.fake.requests)
        status, _ = self.get(0, "/sensors/rack7-top-smoke/history")
        self.assertEqual(status, 404)
        forwarded = [p for _, p, _ in self.fake.requests[before:] if "rack7" in p]
        self.assertEqual(forwarded, [])

    def test_commands_for_other_racks_are_blocked_and_logged_with_the_agent(self):
        self.assertTrue(wait_until(lambda: self.app.monitor.view() is not None))
        status, body = self.command(0, "rack7-alarm", 1)
        self.assertEqual((body["status"], body["rule"]), ("blocked", "ZONE-1"))
        self.assertIn("agent1", body["reason"])
        self.assertNotIn(("rack7-alarm", {"value": 1}), list(self.fake.commands))
        status, body = self.command(1, "rack7-alarm", 1)
        self.assertEqual(body["status"], "applied")
        records = [r for r in self.decisions() if r.get("actuator") == "rack7-alarm"]
        self.assertEqual([(r["agent"], r["rule"]) for r in records], [("agent1", "ZONE-1"), ("agent2", "SAFE")])

    def test_a_silent_agent_is_reported_but_nothing_is_sent_for_it(self):
        self.get(1, "/capabilities")
        self.assertTrue(
            wait_until(lambda: any(r.get("kind") == "agent_silent" for r in self.decisions()), timeout=4), self.decisions()
        )
        self.assertEqual(list(self.fake.commands), [])


if __name__ == "__main__":
    unittest.main()
