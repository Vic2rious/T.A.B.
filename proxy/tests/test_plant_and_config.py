import unittest

import helpers  # noqa: F401 - sets up the import path
from safetylayer.config import Config, ConfigError
from safetylayer.plant import PlantSpec, Thresholds


class PlantSpecTests(unittest.TestCase):
    def test_defaults_and_neighbours(self):
        spec = PlantSpec()
        self.assertEqual(spec.racks, tuple(range(1, 11)))
        self.assertEqual(spec.neighbours(1), (2,))
        self.assertEqual(spec.neighbours(5), (4, 6))
        self.assertEqual(spec.neighbours(10), (9,))

    def test_parse_actuator_accepts_only_known_names(self):
        spec = PlantSpec()
        self.assertEqual(spec.parse_actuator("rack3-gas_pump"), (3, "gas_pump"))
        for bad in ("rack11-alarm", "rack3-laser", "rack3-alarm/../x", "RACK3-alarm", "rack-alarm", "", "rack3-"):
            self.assertIsNone(spec.parse_actuator(bad), bad)

    def test_live_capabilities_move_every_threshold(self):
        caps = {
            "racks": [1, 2, 3],
            "positions": ["top", "bottom"],
            "hazard_thresholds": {"lethal_temperature": 50.0, "lethal_gas_agent": 8.0, "lethal_smoke": 40.0},
            "scoring": {"presence_floor": 0.02},
        }
        spec = PlantSpec.from_capabilities(caps)
        th = Thresholds.from_spec(spec)
        self.assertEqual(spec.racks, (1, 2, 3))
        self.assertEqual(spec.source, "capabilities")
        self.assertEqual(th.life_temperature, 50.0)
        self.assertEqual(th.watch_temperature, 40.0)
        self.assertEqual(th.power_cut_temperature, 45.0)
        self.assertEqual(th.life_gas, 4.0)
        self.assertEqual(th.life_smoke, 20.0)
        self.assertEqual(th.presence, 0.02)

    def test_garbage_capabilities_fall_back_to_the_catalog(self):
        spec = PlantSpec.from_capabilities(
            {"racks": "all", "positions": [1, 2], "hazard_thresholds": {"lethal_temperature": "hot", "lethal_smoke": True}}
        )
        self.assertEqual(spec.racks, tuple(range(1, 11)))
        self.assertEqual(spec.positions, ("top", "bottom"))
        self.assertEqual(spec.hazard["lethal_temperature"], 60.0)
        self.assertEqual(spec.hazard["lethal_smoke"], 50.0)

    def test_default_thresholds_are_the_ones_derived_from_the_catalog(self):
        self.assertEqual(Thresholds(), Thresholds.from_spec(PlantSpec()))


class ConfigTests(unittest.TestCase):
    def test_defaults(self):
        config = Config.from_env({})
        self.assertEqual(config.mode, "enforce")
        self.assertEqual(config.listen_port, 8080)
        self.assertIsNone(config.controller_token)
        self.assertFalse(hasattr(config, "supervisor_enabled"))  # one unified layer, no autonomous mode

    def test_values_are_parsed_and_validated(self):
        config = Config.from_env({"CONTROLLER_URL": "http://10.0.0.1:6060/", "PROXY_PORT": "9090", "SAFETY_MODE": "Shadow"})
        self.assertEqual(config.controller_url, "http://10.0.0.1:6060")
        self.assertEqual(config.listen_port, 9090)
        self.assertEqual(config.mode, "shadow")
        for env in (
            {"SAFETY_MODE": "yolo"},
            {"CONTROLLER_URL": "10.0.0.1:6060"},
            {"PROXY_PORT": "eighty"},
            {"SAFETY_POLL_INTERVAL": "0"},
            {"SAFETY_AVAILABILITY_RULE": "maybe"},
            {"AGENT_FACING_TOKEN": "x" * 20},
        ):
            with self.assertRaises(ConfigError, msg=str(env)):
                Config.from_env(env)

    def test_tokens_never_appear_in_public_settings_or_repr(self):
        config = Config.from_env({"CONTROLLER_TOKEN": "secret-token-123456", "AGENT_FACING_TOKEN": "agent-token-123456"})
        self.assertNotIn("secret-token-123456", repr(config))
        self.assertNotIn("secret-token-123456", str(config.public_dict()))
        self.assertNotIn("agent-token-123456", str(config.public_dict()))
        self.assertTrue(config.public_dict()["controller_token_set"])


if __name__ == "__main__":
    unittest.main()
