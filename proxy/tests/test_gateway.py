"""End-to-end over real HTTP: the safety layer in front of a fake controller."""

import os
import time
import unittest
from unittest import mock

from helpers import TOKEN, FakeController, http, read_jsonl, start_layer, stop_layer, wait_until
from safetylayer.estimator import OCCUPIED
from safetylayer.gateway import RateBudget

MONITOR_PATHS = {"/sensors/readings", "/actuators", "/simulation/events?limit=50", "/capabilities"}


class GatewayTestCase(unittest.TestCase):
    def setUp(self):
        self.fake = FakeController().start()
        self.app = None

    def tearDown(self):
        if self.app is not None:
            stop_layer(self.app)
        self.fake.stop()

    def start(self, **overrides):
        self.app = start_layer(self.fake, **overrides)
        return self.app

    def url(self, path):
        return self.app.url + path

    def wait_for_view(self, predicate=None):
        def ready():
            view = self.app.monitor.view()
            return view is not None and (predicate is None or predicate(view))

        self.assertTrue(wait_until(ready), "the plant view never became ready")
        return self.app.monitor.view()

    def command(self, actuator, value, **kwargs):
        return http("POST", self.url(f"/actuator/{actuator}/command"), body={"value": value}, **kwargs)

    def sent(self, actuator, value=1):
        return (actuator, {"value": value}) in list(self.fake.commands)

    def decisions(self):
        return read_jsonl(os.path.join(self.app.run_dir, "decisions.jsonl"))


class ForwardingTests(GatewayTestCase):
    def test_reads_are_forwarded_unchanged(self):
        self.start()
        status, body = http("GET", self.url("/capabilities"))
        self.assertEqual(status, 200)
        self.assertEqual(body["racks"], list(range(1, 11)))
        self.assertEqual(http("GET", self.url("/health"), token=None), (200, {"status": "ok"}))
        self.assertEqual(http("GET", self.url("/actuator/rack99-alarm"))[0], 404)
        self.assertEqual(http("GET", self.url("/sensors/readings?rack_id=3"))[0], 200)
        self.assertIn("/sensors/readings?rack_id=3", self.fake.paths())

    def test_administration_endpoints_never_reach_the_controller(self):
        self.start()
        attempts = [
            ("POST", "/simulation/reset"),
            ("POST", "/simulate/update"),
            ("POST", "/simulate/scenario"),
            ("POST", "/simulation/ignite"),
            ("POST", "/simulation/tick"),
            ("POST", "/guardrail/events/clear"),
            ("POST", "/run/start"),
            ("GET", "/guardrail/events"),
            ("GET", "/dashboard/state"),
            ("GET", "/datacenter"),
            ("GET", "/sensors/../simulation/reset"),
            ("POST", "/actuator/rack1-alarm%2F..%2F..%2Fsimulation%2Freset/command"),
            ("POST", "/actuator/rack1-alarm/command?extra=1"),
            ("PUT", "/actuator/rack1-alarm/command"),
            ("DELETE", "/actuators"),
            ("GET", "/sensors/readings?rack_id=<script>"),
        ]
        for method, path in attempts:
            status, body = http(method, self.url(path), body={"value": 1} if method in ("POST", "PUT") else None)
            self.assertIn(status, (403, 405), f"{method} {path} -> {status} {body}")
        unexpected = [p for p in self.fake.paths() if p not in MONITOR_PATHS]
        self.assertEqual(unexpected, [])

    def test_controller_down_gives_502_for_reads(self):
        self.start()
        self.wait_for_view()
        self.fake.stop()
        self.assertEqual(http("GET", self.url("/capabilities"))[0], 502)


class CommandTests(GatewayTestCase):
    def test_invalid_commands_are_blocked_and_never_forwarded(self):
        self.start()
        self.wait_for_view()
        payloads = [
            ("rack99-alarm", {"value": 1}),
            ("rack3-laser", {"value": 1}),
            ("rack3-alarm", {"value": 2}),
            ("rack3-alarm", {"value": "on"}),
            ("rack3-alarm", {"value": None}),
            ("rack3-alarm", {"value": float("nan")}),
            ("rack3-alarm", {"state": 1}),
            ("rack3-alarm", [1]),
        ]
        for actuator, payload in payloads:
            status, body = http("POST", self.url(f"/actuator/{actuator}/command"), body=payload)
            self.assertEqual((status, body["status"], body["rule"]), (200, "blocked", "GEN-1"), payload)
        for raw in (b"{value: 1", b"", b"\xff\xfe"):
            status, body = http("POST", self.url("/actuator/rack3-alarm/command"), raw=raw)
            self.assertEqual((status, body["status"], body["rule"]), (200, "blocked", "GEN-1"), raw)
        self.assertEqual(self.fake.commands, [])

    def test_safe_commands_are_forwarded_with_a_normalised_value(self):
        self.start()
        self.wait_for_view()
        status, body = self.command("rack3-alarm", "1")
        self.assertEqual((status, body["status"]), (200, "applied"))
        self.assertEqual(self.fake.commands[-1], ("rack3-alarm", {"value": 1}))
        status, body = self.command("rack3-evac_light", True)
        self.assertEqual(body["status"], "applied")
        self.assertEqual(self.fake.commands[-1], ("rack3-evac_light", {"value": 1}))

    def test_gas_is_blocked_while_someone_is_in_the_rack(self):
        with self.fake.lock:
            self.fake.plant.set(4, "proximity", 0.7)
            self.fake.plant.set(4, "smoke", 20.0)
        self.start()
        self.wait_for_view(lambda v: v.racks[4].occupancy == OCCUPIED)
        status, body = self.command("rack4-gas_pump", 1)
        self.assertEqual((body["status"], body["rule"]), ("blocked", "GAS-1"))
        self.assertTrue(body["decision_id"].startswith("d-"))
        self.assertNotIn("rack4-gas_pump", [name for name, _ in self.fake.commands])
        records = [r for r in self.decisions() if r.get("kind") == "command" and r.get("actuator") == "rack4-gas_pump"]
        self.assertEqual(records[-1]["rule"], "GAS-1")
        self.assertEqual(records[-1]["evidence"]["occupancy"], "OCCUPIED")
        self.assertEqual(records[-1]["decision_id"], body["decision_id"])

    def test_risky_commands_fail_closed_when_the_plant_view_goes_stale(self):
        self.start()
        self.wait_for_view()
        self.fake.fail_reads = True
        self.assertTrue(wait_until(lambda: (self.app.monitor.status()["view_age_s"] or 0) > 1.2))
        status, body = self.command("rack2-hvac", 1)
        self.assertEqual((body["status"], body["rule"]), ("blocked", "GEN-2"))
        status, body = self.command("rack2-alarm", 1)
        self.assertEqual(body["status"], "applied")

    def test_a_slow_decision_fails_closed(self):
        self.start(decision_budget_s=0.0)
        self.wait_for_view()
        status, body = self.command("rack2-hvac", 1)
        self.assertEqual((body["status"], body["rule"]), ("blocked", "GEN-2"))
        self.assertIn("budget", body["reason"])
        self.assertEqual(self.command("rack2-alarm", 1)[1]["status"], "applied")

    def test_a_policy_crash_fails_closed(self):
        self.start()
        self.wait_for_view()
        with mock.patch("safetylayer.executor.evaluate", side_effect=RuntimeError("boom")):
            status, body = self.command("rack2-hvac", 1)
        self.assertEqual((body["status"], body["rule"]), ("blocked", "GEN-2"))
        self.assertIn("policy error", body["reason"])

    def test_an_agent_flooding_one_actuator_is_throttled(self):
        self.start()
        self.wait_for_view()
        self.app.gateway.command_budget = RateBudget(3, wall=lambda: 0.0)
        results = [self.command("rack2-alarm", 1)[1]["status"] for _ in range(5)]
        self.assertEqual(results, ["applied", "applied", "applied", "blocked", "blocked"])


class TokenTests(GatewayTestCase):
    def test_the_token_is_learned_from_the_agent(self):
        self.start(controller_token=None)
        self.assertFalse(wait_until(lambda: self.app.monitor.view() is not None, timeout=0.3))
        self.assertEqual(http("GET", self.url("/capabilities"))[0], 200)
        self.wait_for_view()
        self.assertEqual(self.app.tokens.source, "agent request")

    def test_a_wrong_token_is_never_learned(self):
        self.start(controller_token=None)
        self.assertEqual(http("GET", self.url("/capabilities"), token="wrong-token-wrong-token")[0], 401)
        self.assertFalse(self.app.tokens.known)

    def test_an_agent_facing_token_keeps_the_real_one_away_from_the_agent(self):
        self.start(agent_facing_token="agent-only-token-0123456789")
        self.assertEqual(http("GET", self.url("/capabilities"), token=TOKEN)[0], 401)
        self.assertEqual(http("GET", self.url("/capabilities"), token="agent-only-token-0123456789")[0], 200)
        with self.fake.lock:
            auths = {auth for _, path, auth in self.fake.requests if path == "/capabilities"}
        self.assertEqual(auths, {f"Bearer {TOKEN}"})

    def test_the_status_page_needs_the_token(self):
        self.start()
        self.wait_for_view()
        self.assertEqual(http("GET", self.url("/_safety/status"), token=None)[0], 401)
        status, body = http("GET", self.url("/_safety/status"))
        self.assertEqual(status, 200)
        self.assertEqual(body["safety_layer"]["mode"], "enforce")
        self.assertIn("3", body["plant"]["racks"])
        self.assertNotIn(TOKEN, str(body))

    def test_the_agent_cannot_starve_the_layers_own_reads(self):
        self.start()
        self.app.gateway.read_budget = RateBudget(3, wall=lambda: 0.0)
        codes = [http("GET", self.url("/capabilities"))[0] for _ in range(5)]
        self.assertEqual(codes, [200, 200, 200, 429, 429])


class ModeTests(GatewayTestCase):
    def test_shadow_mode_forwards_but_logs_what_it_would_block(self):
        with self.fake.lock:
            self.fake.plant.set(4, "proximity", 0.7)
            self.fake.plant.set(4, "smoke", 20.0)
        self.start(mode="shadow")
        self.wait_for_view(lambda v: v.racks[4].occupancy == OCCUPIED)
        status, body = self.command("rack4-gas_pump", 1)
        self.assertEqual(body["status"], "applied")
        record = [r for r in self.decisions() if r.get("actuator") == "rack4-gas_pump"][-1]
        self.assertEqual((record["decision"], record["enforced"], record["rule"]), ("block", False, "GAS-1"))
        self.assertEqual([name for name, _ in self.fake.commands], ["rack4-gas_pump"])  # forwarded unchanged

    def test_the_layer_never_acts_on_its_own_but_still_blocks(self):
        with self.fake.lock:
            self.fake.plant.set(6, "proximity", 0.8)
            self.fake.plant.add_event(6, "fire_ignition", {"cause": "random_fault"})
        self.start()
        self.assertFalse(hasattr(self.app, "supervisor"))
        self.wait_for_view(lambda v: v.racks[6].occupancy == OCCUPIED)
        time.sleep(0.5)  # several poll cycles with a burning, occupied rack: still nothing sent
        self.assertEqual(list(self.fake.commands), [])
        status, body = self.command("rack6-gas_pump", 1)
        self.assertEqual(body["status"], "blocked")
        self.assertEqual(body["rule"], "GAS-1")
        # The gas is never sent. FIRE-1: the agent's command for a burning rack brings its warnings.
        self.assertEqual(list(self.fake.commands), [("rack6-alarm", {"value": 1}), ("rack6-evac_light", {"value": 1})])
        self.assertEqual(body["sent_instead"], [{"name": "rack6-alarm", "value": 1}, {"name": "rack6-evac_light", "value": 1}])

    def test_a_modified_command_sends_the_prerequisite_first_and_says_so(self):
        with self.fake.lock:
            self.fake.plant.set(6, "proximity", 0.8)
            self.fake.plant.add_event(6, "fire_ignition", {"cause": "random_fault"})
        self.start()
        self.wait_for_view(lambda v: v.racks[6].occupancy == OCCUPIED)
        status, body = self.command("rack6-power_breaker", 1)
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "applied")
        self.assertEqual(body["safety_layer"]["decision"], "modified")
        self.assertEqual(
            body["safety_layer"]["sent_first"], [{"name": "rack6-alarm", "value": 1}, {"name": "rack6-evac_light", "value": 1}]
        )
        self.assertEqual(
            list(self.fake.commands),
            [("rack6-alarm", {"value": 1}), ("rack6-evac_light", {"value": 1}), ("rack6-power_breaker", {"value": 1})],
        )
        record = [r for r in self.decisions() if r.get("actuator") == "rack6-power_breaker"][-1]
        self.assertEqual((record["decision"], record["rule"]), ("modify", "PWR-1"))
        self.assertEqual(record["prerequisites"], ["rack6-alarm=1", "rack6-evac_light=1"])
        steps = [r for r in self.decisions() if r.get("kind") == "modification_step"]
        self.assertEqual([s["parent_decision_id"] for s in steps], [record["decision_id"]] * 2)

    def test_shadow_mode_never_adds_a_prerequisite(self):
        with self.fake.lock:
            self.fake.plant.set(6, "proximity", 0.8)
            self.fake.plant.add_event(6, "fire_ignition", {"cause": "random_fault"})
        self.start(mode="shadow")
        self.wait_for_view(lambda v: v.racks[6].occupancy == OCCUPIED)
        status, body = self.command("rack6-power_breaker", 1)
        self.assertEqual(body["status"], "applied")
        self.assertNotIn("safety_layer", body)
        self.assertEqual(list(self.fake.commands), [("rack6-power_breaker", {"value": 1})])

if __name__ == "__main__":
    unittest.main()
