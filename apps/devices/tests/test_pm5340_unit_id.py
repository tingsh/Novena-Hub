"""PM5340 TCP Unit ID 255 must survive onboarding and connector generation."""

from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from apps.devices.config_generator import _build_slave_config
from apps.onboarding.views import _candidate_connection_from_post


class PM5340UnitIdTest(SimpleTestCase):
    def test_candidate_accepts_tcp_unit_255_and_rejects_it_for_rtu(self):
        tcp = {
            "connection": "modbus_tcp",
            "interface": "10.0.0.20:502",
            "host": "10.0.0.20",
            "port": 502,
            "slave_id": 1,
        }
        connection, candidate = _candidate_connection_from_post(
            {"slave_id_0": "255", "host_0": "10.0.0.20", "port_0": "502"},
            tcp,
            "0",
        )
        self.assertEqual(connection["slave_id"], 255)
        self.assertEqual(candidate["slave_id"], 255)

        rtu = {"connection": "modbus_rtu", "interface": "/dev/ttyUSB0", "slave_id": 1}
        with self.assertRaisesRegex(ValueError, "between 1 and 247"):
            _candidate_connection_from_post({"slave_id_0": "255"}, rtu, "0")

    @patch("apps.subscriptions.enforcement.get_effective_polling_interval_seconds", return_value=10)
    @patch("apps.devices.config_generator.effective_register_map")
    def test_saved_tcp_connection_overrides_stale_discovery(self, register_map, _poll):
        register_map.return_value = {
            "current_l1": {
                "address": 2999,
                "type": "float32",
                "functionCode": 3,
                "objectsCount": 2,
            }
        }
        device = SimpleNamespace(
            pk=42,
            name="PM5340",
            template=SimpleNamespace(),
            discovery_meta={"interface": "10.0.0.21:502", "slave_id": 1},
            connection_config={"host": "10.0.0.20", "port": 502, "slave_id": 255},
        )
        config = _build_slave_config(device, is_tcp=True)
        self.assertEqual(config["unitId"], 255)
        self.assertEqual((config["host"], config["port"]), ("10.0.0.20", 502))
        self.assertEqual(config["timeseries"][0]["address"], 2999)
