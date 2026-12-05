"""Schneider-documented PM5340 Modbus/TCP measurement-subset replay.

The register map below comes from Schneider's PM51xx/PM53xx register workbook,
PM5340 v2.3.8 column. It does not derive from a Novena template. This narrow
server is not a PM5340 firmware emulator. See docs/pm5340_qualification.md.
"""

import argparse
import asyncio
import json
import math
import os
import struct
import time
from contextlib import suppress
from pathlib import Path

UNIT_ID = 255
# Zero-based wire addresses from Schneider PM51xx/PM53xx register list v2.3.8.
# Source sheet "Register List", rows 208, 209, 244, 260, 278, 297, 305.
FLOAT_REGISTERS = {
    "energy_import": 2699,
    "energy_export": 2701,
    "current_l1": 2999,
    "voltage_l1_n": 3027,
    "active_power_total": 3059,
    "frequency": 3109,
    "power_factor_total": 3191,
    "thd_current_l1": 21299,  # Schneider register 21300, PM5340 v2.3.8 column.
}
PRODUCT_ID_REGISTER = 89  # Schneider sheet row 7: register 90, PM5340 product ID 15276.


def float_words(value):
    return struct.unpack(">HH", struct.pack(">f", value))


class PM5340Model:
    def __init__(self, state_file, mode="normal", mode_seconds=90, clock=time.monotonic):
        self.state_file = Path(state_file)
        self.mode = mode
        self.mode_seconds = mode_seconds
        self.clock = clock
        self.started = self.last_tick = clock()
        self.import_kwh = 43012.0
        self.export_kwh = 0.0
        if self.state_file.exists():
            state = json.loads(self.state_file.read_text(encoding="utf-8"))
            self.import_kwh = self._valid_counter(state["energy_import_kwh"])
            self.export_kwh = self._valid_counter(state["energy_export_kwh"])

    @staticmethod
    def _valid_counter(value):
        value = float(value)
        if not math.isfinite(value) or value < 0:
            raise ValueError("Energy state must contain finite nonnegative counters")
        return value

    def current_mode(self, at_time=None):
        if self.mode != "cycle":
            return self.mode
        at_time = self.clock() if at_time is None else at_time
        return ("normal", "incident", "normal")[int((at_time - self.started) // self.mode_seconds) % 3]

    @staticmethod
    def power_kw(mode):
        current = 4.5 if mode == "incident" else 1.5
        return 3 * 230.0 * current * 0.96 / 1000  # balanced 3P4W Wye load

    def snapshot(self):
        now = self.clock()
        if self.mode == "cycle":
            cursor = self.last_tick
            while cursor < now:
                phase = int((cursor - self.started) // self.mode_seconds)
                phase_end = self.started + (phase + 1) * self.mode_seconds
                end = min(now, phase_end)
                self.import_kwh += self.power_kw(self.current_mode(cursor)) * (end - cursor) / 3600
                cursor = end
        else:
            self.import_kwh += self.power_kw(self.mode) * max(0, now - self.last_tick) / 3600
        self.last_tick = now
        mode = self.current_mode()
        voltage = 230.0
        current = 4.5 if mode == "incident" else 1.5
        pf = 0.96
        power_kw = self.power_kw(mode)
        return {
            "energy_import": self.import_kwh,
            "energy_export": self.export_kwh,
            "current_l1": current,
            "voltage_l1_n": voltage,
            "active_power_total": power_kw,
            "frequency": 50.0,
            "power_factor_total": pf,
            "thd_current_l1": 2.4,
        }

    def save(self):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "energy_import_kwh": self.import_kwh,
            "energy_export_kwh": self.export_kwh,
        }
        temporary = self.state_file.with_name(self.state_file.name + ".tmp")
        temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, self.state_file)


class PM5340Server:
    def __init__(self, model):
        self.model = model
        self.active_clients = 0
        self.server = None

    def response(self, transaction_id, unit_id, pdu):
        if unit_id != UNIT_ID:
            return None  # The documented PM5340 unit ID is fixed at 255.
        function = pdu[0] if pdu else 0
        if function != 3:
            response_pdu = bytes((function | 0x80, 1))  # illegal function
        elif len(pdu) != 5:
            response_pdu = bytes((0x83, 3))  # illegal data value
        else:
            address, count = struct.unpack(">HH", pdu[1:])
            if not 1 <= count <= 125 or address + count > 65536:
                response_pdu = bytes((0x83, 3))
            else:
                values = self.model.snapshot()
                words = {
                    wire + offset: word
                    for name, wire in FLOAT_REGISTERS.items()
                    for offset, word in enumerate(float_words(values[name]))
                }
                words[PRODUCT_ID_REGISTER] = 15276
                if any(register not in words for register in range(address, address + count)):
                    response_pdu = bytes((0x83, 2))  # illegal data address
                else:
                    response_pdu = bytes((3, count * 2)) + b"".join(
                        struct.pack(">H", words[register]) for register in range(address, address + count)
                    )
        body = bytes((unit_id,)) + response_pdu
        return struct.pack(">HHH", transaction_id, 0, len(body)) + body

    async def handle(self, reader, writer):
        if self.active_clients >= 3:
            writer.close()
            await writer.wait_closed()
            return
        self.active_clients += 1
        try:
            while True:
                header = await reader.readexactly(7)
                transaction_id, protocol_id, length, unit_id = struct.unpack(">HHHB", header)
                if protocol_id != 0 or not 2 <= length <= 254:
                    break
                pdu = await reader.readexactly(length - 1)
                response = self.response(transaction_id, unit_id, pdu)
                if response is not None:
                    writer.write(response)
                    await writer.drain()
                    self.model.save()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            self.active_clients -= 1
            writer.close()
            await writer.wait_closed()

    async def start(self, host, port):
        self.server = await asyncio.start_server(self.handle, host, port)
        return self.server


def parse_args():
    parser = argparse.ArgumentParser(description="Schneider-documented PM5340 measurement-subset Modbus/TCP replay")
    parser.add_argument("--host", default="10.0.0.20", help="Laptop 2 LAN address")
    parser.add_argument("--port", type=int, default=502)
    parser.add_argument("--mode", choices=("normal", "incident", "cycle"), default="normal")
    parser.add_argument("--mode-seconds", type=float, default=90.0)
    parser.add_argument(
        "--state-file",
        type=Path,
        default=Path.home() / ".novena" / "pm5340-replay-state.json",
    )
    args = parser.parse_args()
    if args.mode_seconds <= 0 or not math.isfinite(args.mode_seconds):
        parser.error("--mode-seconds must be positive and finite")
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    return args


async def run(args):
    model = PM5340Model(args.state_file, args.mode, args.mode_seconds)
    model.save()  # fail before announcing a live listener if state is unwritable
    replay = PM5340Server(model)
    server = await replay.start(args.host, args.port)
    print(
        f"[pm5340-replay] listening on {args.host}:{args.port}, Unit ID 255, mode={args.mode}, state={args.state_file}",
        flush=True,
    )
    try:
        async with server:
            await server.serve_forever()
    finally:
        model.save()


if __name__ == "__main__":
    with suppress(KeyboardInterrupt):
        asyncio.run(run(parse_args()))
