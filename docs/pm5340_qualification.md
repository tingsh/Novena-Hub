# PM5340 document-backed replay and qualification

Status: **Schneider-documented measurement subset verified locally; physical CM4 → public Hub run pending**. Schneider Electric's documentation defines the replay map independently of Novena. Novena's PM5340 catalog is checked against that map in a separate test; it is never the simulator's source of truth. This is a narrow exact-model test fixture, not PM5340 firmware. A successful replay cannot establish that every real PM5340 firmware and wiring configuration behaves identically.

Local verification on 2026-12-04 included wire-level tests against the Gateway's pinned PyModbus 3.9.2 client and a direct call to the Gateway's actual `validate_modbus` path. All seven original points returned `success`; the Gateway decoded `0.9936000109 kW × 1000` as `993.6000109 W`, and the other six values matched the profile. The Gateway's discovery probe found Unit ID 255 and marked Modbus protocol verified. The earlier wrong-ID 1 probes consumed roughly 12 seconds in this local run before the 255 probe succeeded, so record discovery latency during the physical replay. The CM4 at its previously recorded management address `192.168.0.20` did not respond to ICMP or TCP 22 during this session; no Laptop 2/CM4/public-Hub E2E was executed.

## Primary evidence and scope

- [Schneider PM51xx/PM53xx register workbook v2038/v2066 R01](https://www.se.com/br/pt/faqs/FA283821/), `Register List` sheet, PM5340 column (firmware v2.3.8), checked against the [earlier v2011/v2021 R01 workbook](https://www.se.com/my/en/faqs/FA234017/). All seven selected register numbers, types, widths and units match in both workbooks. The downloaded v2038/v2066 XLS used for this audit has SHA-256 `489ff0fb00e7939d064f7337bd8b67855922114fbabf180492e72393ec1e1d3a`.
- [Schneider PM5340 Ethernet Unit ID FAQ](https://www.se.com/sg/en/faqs/FA341569/): fixed Modbus TCP Unit ID **255**.
- [Schneider PM5300 connection limit FAQ](https://www.se.com/us/en/faqs/FA240773/): up to **three concurrent TCP connections**.
- [PM5300 user manual](https://download.se.com/files?p_Doc_Ref=EAV15107-EN): PM5340 has Ethernet Modbus TCP; wiring, CT/PT settings, and meter display are installation-dependent.
- [Current public PM5340 v2.4.2 firmware page](https://www.se.com/be/en/download/document/PM5340_FW_V242/): v2.4.2 exists, but its package did not contain a newer register workbook. We have **not** established that v2.4.2 is register-identical to v2.3.8.

The replay uses a balanced 3-phase, 4-wire Wye, 230 V phase-to-neutral, 50 Hz, import-only load with CT/PT effectively 1:1. On an actual installation, verify the configured wiring and CT/PT ratios before comparing readings. `Voltage A-N` is reportable only when the A-to-neutral voltage is wired. The selected PF is the workbook's **Total IEC** value. The active-power register is **Total**, not phase A, and reports **kW**; Novena multiplies by 1,000 to display W.

| Signal | Schneider register (one-based) | Wire address (zero-based) | FC / width | Unit | Replay normal |
| --- | ---: | ---: | --- | --- | ---: |
| Active energy delivered / import | 2700 | 2699 | 03 / FLOAT32, 2 words | kWh | 43012 initially |
| Active energy received / export | 2702 | 2701 | 03 / FLOAT32, 2 words | kWh | 0 |
| Current A | 3000 | 2999 | 03 / FLOAT32, 2 words | A | 1.5 |
| Voltage A-N | 3028 | 3027 | 03 / FLOAT32, 2 words | V | 230 |
| Active power total | 3060 | 3059 | 03 / FLOAT32, 2 words | kW | 0.9936 |
| Frequency | 3110 | 3109 | 03 / FLOAT32, 2 words | Hz | 50 |
| Power factor total IEC | 3192 | 3191 | 03 / FLOAT32, 2 words | ratio | 0.96 |

The OEM `Product ID Number` at register 90 (wire 89) is also served as unsigned 16-bit value **15276**. The replay does not serve the OEM text identity fields, FC43 device identity, measurements outside this eight-signal subset, configuration registers, coils, alarms, logs, write commands, BACnet, or the OEM's measurement invalid-value conditions. It responds with a Modbus exception for unsupported reads/functions and silently ignores other Unit IDs. Those are useful strict fixture behaviors, **not measured claims about the meter's exact exception or timeout behavior**. Schneider's workbook documents a FLOAT32 N/A encoding of `0xFFC00000`; that condition is outside the current normal/incident replay.

Six-slot onboarding catalog revision 3 recommends five telemetry readings: total active power, import energy, voltage A–N, current A, and frequency. Power factor, export energy, and Current A THD are optional choices. Current A THD is Schneider register **21300** (Gateway address **21299**), FC03, two-word FLOAT32, percent; the strict replay serves 2.4%. The OEM workbook auditor checks this eighth measurement as well as Product ID. Product ID is read during commissioning and never sent as periodic telemetry. Revision 2 remains available for devices already assigned to it; it is no longer offered for new standard selection after the catalog import.

### Reproduce the OEM map audit

Download the XLS attachment from Schneider's FAQ above, verify its SHA-256, and convert it with `soffice --headless --convert-to xlsx --outdir /tmp PM51xx_PM53xx_PMC_Register_List_v2038_v2066_R01.xls` (adjust the downloaded filename and output path). Run `python -m scripts.verify_pm5340_schneider_workbook /tmp/<converted-file>.xlsx` from the Hub repo with `openpyxl` installed. The auditor checks the PM5340 availability column, Schneider descriptions, register numbers, units, two-word FLOAT32 types, read access, Product ID 15276, and the replay's zero-based addresses. The fixed TCP Unit ID 255 is separately sourced from Schneider FAQ FA341569. The OEM workbook and FAQ establish the device contract; the test `test_novena_catalog_separately_matches_schneider_contract` checks the optional Novena mapping afterward.

## Run on Laptop 2

1. Copy `scripts/pm5340_replay.py` to Laptop 2. It uses only Python 3.10+ standard library; no PyModbus package is required on Laptop 2. Keep the existing generic simulator stopped so port 502 has one listener.
2. Bind to Laptop 2's actual CM4-facing IPv4 address and allow inbound TCP 502 from the CM4. Port 502 may need an elevated shell. For the existing test LAN:

   ```bash
   python scripts/pm5340_replay.py --host 10.0.0.20 --port 502 --mode normal
   ```

3. State defaults to `~/.novena/pm5340-replay-state.json` and persists import/export counters after each successful response. Use `--state-file PATH` to isolate a specific replay. Preserve that file when switching modes or restarting; otherwise energy will reset to the fixture's initial value. `--mode incident` changes A current to 4.5 A and total power to 2.9808 kW. `--mode cycle --mode-seconds 90` alternates normal, incident, normal. Both currents fit the manual's 0.05–5(6) A meter-input rating. Energy integrates actual elapsed runtime, including cycle transitions; it does not accumulate while the replay process is stopped.
4. Configure the Hub PM5340 draft template with Unit ID **255**, TCP port **502**, BIG byte/word order, the five recommended addresses above, and a 10-second poll. The updated Gateway probe includes 255; the Hub and Gateway validation paths accept 255 for TCP while RTU remains limited to 1–247. The Hub catalog revision 3 updates the PM5340 evidence and fixed-ID instructions. Before using it in a database, run `python manage.py import_energy_catalog --dry-run`, inspect the revision, then import. Do not overwrite an existing customer map.

## Next physical E2E acceptance

Use a reviewed Hub/Gateway release pair containing the Unit ID fixes. Record their commit IDs, Laptop 2 script hash, CM4 serial/version, Hub deployment version, template revision, LAN address, meter fixture mode, and test timestamps. Preserve raw Modbus requests/responses or a packet capture from the CM4-Laptop 2 link alongside the Hub telemetry export and UI screenshots.

1. Confirm a direct PyModbus 3.9.2 read at Unit ID 255 succeeds for the five recommended signals, Product ID, and any optional readings under test; a read at Unit ID 1 must not produce the same data. Check raw 16-bit words decode to the values and units above.
2. In a fresh test site, discover `10.0.0.20:502`, select the exact PM5340 template, enter/retain Unit ID 255, live-validate five recommended readings plus Product ID 15276, explicitly confirm the map, and deploy the signed connector configuration. Inspect the applied CM4 config to confirm `unitId: 255`, host, port, FC03, two words, BIG order and the 1,000 power multiplier.
3. Observe at least 30 minutes of 10-second CM4 polls and public MQTT/TLS → Hub samples. Compare raw Modbus values with Gateway decoded values and Hub values at the same timestamps. Expected: power `0.9936 kW` on the wire and `993.6 W` in Hub; no unexplained missing samples, nonfinite values, wrong register offsets or cross-device identity mix-ups. Record sample interval distribution and any retry/timeout.
4. Switch to incident mode while preserving the state file. Confirm `2.9808 kW` on the wire, `2980.8 W` in Hub, a high-power alert threshold between normal and incident values, then normal-mode recovery and resolution. Confirm import kWh never decreases across polls or process restarts and export kWh stays zero for this import-only scenario.
5. Stop/restart the simulator once and disconnect/reconnect the field cable once. Record Gateway retry, sample gap, recovery and Hub freshness independently. The user reports the earlier random port-502 dropout was resolved after correcting a Python-package/PyModbus conflict; do not treat that old incident as an open blocker unless it recurs.

Passing these steps would demonstrate that Novena's actual CM4 and public Hub can ingest **this OEM-documented PM5340 map** under the tested profile. Keep the catalog label **Documented draft / simulator tested**. Promotion to **field verified** requires at least one physical PM5340 with recorded firmware, wiring, CT/PT settings and a meter-display or independent reference comparison for each selected value. Marketing should name the exact model and evidence level; the replay alone does not establish all Schneider equipment as supported.
