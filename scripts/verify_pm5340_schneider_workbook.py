"""Audit the replay's register subset against Schneider's converted XLS workbook.

Convert the official XLS attachment to XLSX with LibreOffice/soffice first.
This audit uses openpyxl; the Laptop 2 replay itself uses only stdlib.
"""

import argparse
from pathlib import Path

from openpyxl import load_workbook

from scripts.pm5340_replay import FLOAT_REGISTERS, PRODUCT_ID_REGISTER, UNIT_ID

ROWS = {
    "energy_import": (208, "Active Energy Delivered (Into Load)", 2700, "kWh"),
    "energy_export": (209, "Active Energy Received (Out of Load)", 2702, "kWh"),
    "current_l1": (244, "Current A", 3000, "A"),
    "voltage_l1_n": (260, "Voltage A-N", 3028, "V"),
    "active_power_total": (278, "Active Power Total", 3060, "kW"),
    "frequency": (297, "Frequency", 3110, "Hz"),
    "power_factor_total": (305, "Power Factor Total IEC", 3192, "---"),
    "thd_current_l1": (2121, "THD Current A", 21300, "%"),
}


def verify(path):
    workbook = load_workbook(path, read_only=True, data_only=True)
    sheet = workbook["Register List"]
    assert sheet.cell(1, 9).value == "PM5340_41", "Wrong model column"
    assert set(FLOAT_REGISTERS) == set(ROWS), "Replay register subset changed without OEM audit"
    for name, (row, description, register, unit) in ROWS.items():
        actual = tuple(sheet.cell(row, col).value for col in (4, 9, 11, 12, 13, 14, 15))
        expected = (description, "Y", register, unit, 2, "FLOAT32", "R")
        assert actual == expected, f"Schneider {name}: {actual!r} != {expected!r}"
        assert FLOAT_REGISTERS[name] == register - 1, f"Replay {name} wire address differs"
    product = tuple(sheet.cell(7, col).value for col in (4, 9, 11, 13, 14))
    assert product == ("Product ID Number", "Y", 90, 1, "INT16U")
    assert "PM5340 = 15276" in sheet.cell(7, 17).value
    assert PRODUCT_ID_REGISTER == 89
    assert UNIT_ID == 255  # Cross-check fixed ID against Schneider FAQ FA341569 separately.
    assert workbook["Data Types"].cell(8, 1).value == "FLOAT32"
    assert workbook["Data Types"].cell(8, 4).value == "0xFFC00000"
    print(f"PASS: Schneider PM5340 workbook matches {len(ROWS)} replay signals and product ID")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workbook", type=Path, help="XLSX converted from Schneider workbook v2038/v2066 R01")
    verify(parser.parse_args().workbook)
