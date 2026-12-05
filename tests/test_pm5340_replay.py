"""Wire-level checks for the independent PM5340 Modbus/TCP replay."""

import asyncio
import json
import math
import struct
import tempfile
import unittest
from pathlib import Path

from scripts.pm5340_replay import FLOAT_REGISTERS, PM5340Model, PM5340Server

# Independently transcribed from Schneider's v2.3.8 workbook (PM5340 column).
OEM_REGISTER_NUMBERS = {
    "energy_import": 2700,
    "energy_export": 2702,
    "current_l1": 3000,
    "voltage_l1_n": 3028,
    "active_power_total": 3060,
    "frequency": 3110,
    "power_factor_total": 3192,
    "thd_current_l1": 21300,
}


class PM5340ReplayTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.state_file = Path(self.temporary.name) / "energy.json"
        self.now = 1000.0
        self.model = PM5340Model(self.state_file, clock=lambda: self.now)
        self.replay = PM5340Server(self.model)
        self.server = await self.replay.start("127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        self.reader, self.writer = await asyncio.open_connection("127.0.0.1", self.port)

    async def asyncTearDown(self):
        self.writer.close()
        await self.writer.wait_closed()
        self.server.close()
        await self.server.wait_closed()
        self.temporary.cleanup()

    async def request(self, address, count=2, unit=255, function=3, transaction=7):
        pdu = struct.pack(">BHH", function, address, count)
        self.writer.write(struct.pack(">HHHB", transaction, 0, len(pdu) + 1, unit) + pdu)
        await self.writer.drain()
        header = await asyncio.wait_for(self.reader.readexactly(7), 0.5)
        response_transaction, protocol, length, response_unit = struct.unpack(">HHHB", header)
        body = await asyncio.wait_for(self.reader.readexactly(length - 1), 0.5)
        self.assertEqual((response_transaction, protocol, response_unit), (transaction, 0, unit))
        return body

    async def test_replay_uses_schneider_registers_and_float_order(self):
        self.assertEqual(FLOAT_REGISTERS, {name: number - 1 for name, number in OEM_REGISTER_NUMBERS.items()})
        expected = {
            "energy_import": 43012.0,
            "energy_export": 0.0,
            "current_l1": 1.5,
            "voltage_l1_n": 230.0,
            "active_power_total": 0.9936,
            "frequency": 50.0,
            "power_factor_total": 0.96,
            "thd_current_l1": 2.4,
        }
        for name, address in FLOAT_REGISTERS.items():
            with self.subTest(name=name):
                body = await self.request(address)
                self.assertEqual(body[:2], b"\x03\x04")
                self.assertTrue(math.isclose(struct.unpack(">f", body[2:])[0], expected[name], rel_tol=1e-5))
        self.assertTrue(self.state_file.exists())
        self.assertEqual(await self.request(89, count=1), b"\x03\x02\x3b\xac")

    async def test_novena_catalog_separately_matches_schneider_contract(self):
        catalog = json.loads(
            (Path(__file__).resolve().parents[1] / "apps/devices/catalog/energy_v1.json").read_text(encoding="utf-8")
        )
        pm5340 = next(
            item
            for item in catalog["templates"]
            if item["catalog_key"] == "schneider-pm5340-modbus-tcp" and item["catalog_revision"] == 3
        )
        for name, register in OEM_REGISTER_NUMBERS.items():
            with self.subTest(name=name):
                mapping = (pm5340["register_map"] | pm5340["optional_register_map"])[name]
                self.assertEqual(mapping["address"], register - 1)
                self.assertEqual(mapping["functionCode"], 3)
                self.assertEqual(mapping["objectsCount"], 2)

    async def test_wrong_unit_and_unmapped_or_unsupported_reads_do_not_look_valid(self):
        pdu = struct.pack(">BHH", 3, 2999, 2)
        self.writer.write(struct.pack(">HHHB", 8, 0, len(pdu) + 1, 1) + pdu)
        await self.writer.drain()
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(self.reader.readexactly(7), 0.05)
        self.assertEqual(await self.request(2998), b"\x83\x02")
        self.assertEqual(await self.request(3200), b"\x83\x02")
        self.assertEqual(await self.request(2999, function=4), b"\x84\x01")

    async def test_energy_integrates_elapsed_time_and_persists_across_restart(self):
        self.now += 3600
        self.assertEqual((await self.request(2699))[:2], b"\x03\x04")
        self.assertAlmostEqual(self.model.import_kwh, 43012.9936, places=4)
        saved = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertAlmostEqual(saved["energy_import_kwh"], self.model.import_kwh)
        restarted = PM5340Model(self.state_file, mode="incident", clock=lambda: self.now)
        self.assertAlmostEqual(restarted.import_kwh, self.model.import_kwh)
        self.assertAlmostEqual(restarted.snapshot()["active_power_total"], 2.9808)

    async def test_cycle_energy_integrates_both_phases(self):
        cycle = PM5340Model(self.state_file, mode="cycle", mode_seconds=90, clock=lambda: self.now)
        self.now += 180
        values = cycle.snapshot()
        expected = (0.9936 + 2.9808) * 90 / 3600
        self.assertAlmostEqual(cycle.import_kwh, 43012.0 + expected, places=5)
        self.assertAlmostEqual(values["active_power_total"], 0.9936)

    async def test_multiple_registers_and_request_framing(self):
        body = await self.request(2699, count=4, transaction=1234)
        self.assertEqual(body[:2], b"\x03\x08")
        self.assertAlmostEqual(struct.unpack(">f", body[2:6])[0], 43012.0, places=2)
        self.assertEqual(struct.unpack(">f", body[6:10])[0], 0.0)
        self.assertEqual(await self.request(2999, count=0), b"\x83\x03")

    async def test_pinned_gateway_pymodbus_client_reads_exact_map(self):
        try:
            from pymodbus.client import ModbusTcpClient
        except ImportError:
            self.skipTest("Run with the Gateway venv to exercise pinned pymodbus 3.9.2")

        def poll():
            client = ModbusTcpClient("127.0.0.1", port=self.port, timeout=1)
            try:
                self.assertTrue(client.connect())
                values = {}
                for name, address in FLOAT_REGISTERS.items():
                    reply = client.read_holding_registers(address, count=2, slave=255)
                    self.assertFalse(reply.isError(), name)
                    values[name] = struct.unpack(">f", struct.pack(">HH", *reply.registers))[0]
                return values
            finally:
                client.close()

        values = await asyncio.to_thread(poll)
        self.assertAlmostEqual(values["active_power_total"] * 1000, 993.6, places=2)
        self.assertAlmostEqual(values["voltage_l1_n"], 230.0)


if __name__ == "__main__":
    unittest.main()
