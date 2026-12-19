# BMW i3 REME bench tool

A small Python 3 tool for bench-testing the BMW i3 (I01) Range Extender Motor
Electronics (REME) over PT-CAN2 (500 kbit/s). It can listen and decode the
REME's telemetry without transmitting anything, or transmit the cyclic frames
the car sends to the REME and let you step the command values carefully.

All CAN IDs, periods, CRC data-IDs, bit positions and scalings come from the
REME notes in `../REME/` (`REME_BENCH_CAN_SPEC.md`,
`REME_LIMITS_AND_SENSORS.md`) and were checked against
the two PT-CAN2 car logs, plus the Pass 3 notes
(`REME_LIMITS_PASS3.md`) and Pass 4 notes (`REME_LIMITS_PASS4.md`).

Labels: **[C]** confirmed from firmware/logs, **[I]** inferred, **[H]** hypothesis,
**[X]** from BMW docs, **[BENCH]** a conservative choice made by this tool, not a
firmware value.

> **Safety:** the bench sequence is reconstructed from logs and firmware and has
> **not** been validated on a real REME. HV can be present on the bench - treat
> it as live. Start with listen-only.

## Files

- `reme_bench.py` - the tool (single file)
- `test_reme_bench.py` - unit tests
- `reme_dash.py` - browser dashboard for the REME / RDME bench (see "Dashboard" below)
- `dash_static/` - the dashboard web page (`index.html`, `app.js`, `style.css`)
- `test_reme_dash.py` - dashboard tests
- `requirements.txt` - Python packages (`python-can`, `pytest`)
- `README.md` - this file

## Prerequisites

Python 3, `python-can`, and (for tests) `pytest`. Install them from this folder:

```
python3 -m pip install -r requirements.txt
```

No other packages are needed to run the tool. The dashboard uses the Python
standard library `http.server`; there is no extra web framework dependency.

Bring up the CAN adapter (skip for `--dry-run`):

```
sudo ip link set can0 up type can bitrate 500000
```

```
ip -details link show can0
```

## 1. Listen only (default, nothing is transmitted)

Shows the REME frames live: 0x0A8 speed, 0x29C HV DC-link, 0x29D status / temp /
CRC / alive, plus raw bytes of fields whose meaning is still unknown, and a
"recent byte changes" list.

```
python3 reme_bench.py --listen
```

Record everything to CSV (raw frames + decoded values):

```
python3 reme_bench.py --listen --log reme_listen.csv
```

## 2. Dry run (no hardware needed)

```
python3 reme_bench.py --self-check
```

Play one of the car logs back as if it were the bus:

```
python3 reme_bench.py --dry-run --listen --replay <your_log.csv> --replay-speed 20
```

Check CRCs and alive counters of every E2E frame in a log:

```
python3 reme_bench.py --verify-log <your_log.csv>
```

See what the transmit mode would send:

```
python3 reme_bench.py --dry-run --wake --duration 3 --log dry_wake.csv
```

## 3. Transmit modes (only when you decide to transmit)

`--wake` sends the cyclic idle frames only: 0x0AA `00 fc 00 7d c0 5d d0 f7`
(both torque limits 0 Nm, 0 rpm, 0.0 Nm, mode request 0), 0x12F with KL15 ON
(byte 2 = `0x8A`) and 0x1FA with the HV contactors closed (`41 65 00 00 00 00 00 00`).

```
python3 reme_bench.py --wake --log reme_wake.csv
```

`--interactive` sends the same idle frames and accepts typed commands:

```
python3 reme_bench.py --interactive --log reme_bench.csv
```

Interactive commands:

| Command | What it does |
|---|---|
| `activate` | KL15 ON: sets 0x12F **byte 2 low nibble to `0xA`** (byte 2 = `0x8A`, as in the startup log) [C Pass 4]. Then use `mode 5` (needs `--allow-mode-req`) for active torque control. |
| `kl15 <on\|off>` | 0x12F byte 2 low nibble `0xA` (KL15 ON, `0x8A`) or `0x6` (KL15 OFF, `0x86`, the charge-log value) |
| `terminal <1\|2\|4>` | Sets the 0x12F **byte 4** low nibble (car values 1, 2, 4). **This is NOT the KL15 bit** [C Pass 4]; use `kl15` for KL15. |
| `poslim <Nm>` | 0x0AA byte 0, positive (motoring) torque limit, `Nm = raw * 0.5`. 0 or positive, bench clamp applies |
| `neglim <Nm>` | 0x0AA byte 1, negative (generating) torque limit, `Nm = (raw - 252) * 0.5`. Give 0 or a negative value, e.g. `neglim -10`; bench clamp applies |
| `byte0 <hex>` / `byte1 <hex>` | Raw limit bytes; both reject `>= 0xFD` (fault value [C]) |
| `speed <rpm>` | Speed setpoint, `rpm = raw - 24000` [C]; bench clamp applies. Set it in the direction of rotation before commanding torque (see below) |
| `torque <Nm>` | Signed torque request in **Nm**, e.g. `torque 5.0` -> +5.0 Nm (raw 2025); bench clamp applies. Prints a reminder if the speed setpoint is still 0 rpm |
| `torqueraw <raw>` | Same torque request by raw value (2000 = 0.0 Nm) |
| `mode <0\|5>` | Mode request nibble: 0 = standby/freewheel, 5 = active torque control [C]; non-zero needs `--allow-mode-req` |
| `standby` / `zero` | Back to safe: byte 0 `00` (0 Nm), byte 1 `FC` (0 Nm), torque 0.0 Nm, speed 0 rpm, mode 0 |
| `status` | Show the current TX state |
| `quit` | Safe stop and exit |

Frames sent by default (car idle payloads, alive counters and CRCs generated):

| ID | Period | E2E | Notes |
|---|---|---|---|
| 0x0AA | 10 ms | none | EME command; **required for enable [C Pass 3]** |
| 0x1FA | 200 ms | **none** (no CRC, no alive counter; Pass 1 RX table "none") | HV contactor status; sent as `41 65 00 00 00 00 00 00` (bits 12-13 = 2, closed); **required for enable [C Pass 4]** |
| 0x12F | 100 ms | CRC byte 0, DID 0x13, alive low nibble byte 1 | Terminal status, byte 2 low nibble = KL15 (`0xA`, byte 2 `0x8A`); **required for enable [C]** |
| 0x100 | 10 ms | CRC byte 0, DID 0x53 | meaning open |
| 0x1A1 | 20 ms | CRC byte 0, DID 0x0C, length 5, alive steps +2 | DLC 5 as in the logs |
| 0x112 | 10 ms | none | requirement unknown |
| 0x2E3 | 100 ms | CRC byte 0, DID 0x7E | car payload mostly "invalid", CRC valid |
| 0x1D0 | 1000 ms | CRC byte 0, DID 0x07 | meaning open |

Optional, off by default:

| ID | Period | Notes |
|---|---|---|
| 0x192 | 1000 ms | car sends "unavailable" payload with CRC FF [C log] |
| NM 0x509 / 0x512 / 0x51A | ~640 ms | whether the REME needs NM is unknown |

### 0x0AA command fields [C Pass 4]

| Field | Meaning | Formula / values |
|---|---|---|
| Byte 0 (bits 0-7) | Positive (motoring) torque limit | `Nm = raw * 0.5`; 0..252 = 0..+126.0 Nm; `>= 0xFD` fault. Car log is `0x00`: **must be > 0 to motor forward on the bench** |
| Byte 1 (bits 8-15) | Negative (generating) torque limit | `Nm = (raw - 252) * 0.5`; 0..252 = -126.0..0.0 Nm; `>= 0xFD` fault. `0xFC` = 0 Nm, `0x88` = -58.0 Nm |
| Bits 20-23 | Mode request | 0 = standby/freewheel, 5 = active torque control |
| Bits 32-47 | Speed setpoint | `rpm = raw - 24000`; firmware clamps +/-6000 rpm |
| Bits 48-59 | Signed torque request | `Nm = (raw - 2000) * 0.2`; `0x7D0` = 0.0 Nm |

Firmware ceilings [C]: FOC hard torque clamps **+84.0 Nm motoring / -80.0 Nm
generating**; derating-engine ceiling **+/-85.0 Nm**. The bench clamps are far
lower (see guardrails).

### 0x12F and KL15 [C Pass 4]

The KL15 bit is **byte 2 low nibble** (`ST_CON_VEH`), not byte 4:

| Byte 2 low nibble | Effect |
|---|---|
| `0xA`..`0xD` (e.g. `0x8A`, startup log) | KL15 ON - REME may leave State 1 |
| `0x1`..`0x9` (e.g. `0x86`, charge log) | KL15 OFF - REME locked in State 1 |
| `0x0`, `0xE`, `0xF` | Invalid |

The tool sends `0x8A` by default; `--kl15-off` sends the car's `0x86` instead.
Wake: CAN 0x12F KL15 and the hardware 15WUP pin are OR'ed, not AND'ed [C Pass 5]; see the hardware notes below.

### Speed setpoint and torque [C / I Pass 5]

The speed PI controller runs in FOC mode 6, which is inferred to be CAN mode 5
(active torque control) [I]. If the 0x0AA speed setpoint stays at **0 rpm**
(raw 24000) while torque is commanded, the speed loop tries to **hold 0 rpm**
and adds torque that opposes shaft rotation, up to the 0x0AA torque limits [I].

So before commanding torque, set the speed setpoint in the direction you want
the shaft to turn:

- interactive: `speed <rpm>`
- from the command line: `--speed-rpm <rpm>` (default 0, clamped to +/- `--max-speed`)

```
python3 reme_bench.py --interactive --allow-mode-req --speed-rpm 200 --log reme_bench.csv
```

In interactive mode, if you set a non-zero `torque` (or `torqueraw`) while the
speed setpoint is 0 rpm, the tool prints a one-line reminder. It does not block
the command. On exit the safe stop always returns the speed setpoint to 0 rpm.

### Minimal required receive set [C Pass 4]

Ian's Pass 4 traced the state-machine preconditions (`FUN_8004c836`). Three
frames sent to the REME are hard preconditions for enable:

- **0x0AA** every 10 ms: limits, mode request, speed and torque setpoints.
- **0x12F** every 100 ms with valid CRC (DID 0x13) and alive counter, and
  byte 2 low nibble `0xA`..`0xD` (KL15 ON).
- **0x1FA** every 100-500 ms with bits 12-13 = 2 (HV contactors closed). If
  bits 12-13 are not 2, `0x8004d278` forces ready/enable to 0. The tool sends
  it every 200 ms; the RX timeout is about 1000 ms [I]. 0x1FA has no CRC or
  alive counter.

The other secondary frames are still **on by default**, because keeping them
may avoid secondary timeout DTCs [I].

Send only the minimal set:

```
python3 reme_bench.py --wake --minimal
```

Turn frames off or on one at a time to find the minimal set:

```
python3 reme_bench.py --wake --disable-frame 0x112 --disable-frame 0x1D0
```

```
python3 reme_bench.py --wake --frames 0x100,0x1A1
```

```
python3 reme_bench.py --wake --enable-frame 0x192 --nm
```

Other options: `--interface`, `--channel`, `--bitrate`, `--duration`, `--minimal`,
`--max-speed`, `--max-torque-nm`, `--max-pos-limit-nm`, `--max-neg-limit-nm`,
`--kl15-off`, `--speed-rpm`, `--shutdown-hold`, `--allow-mode-req`.

```
python3 reme_bench.py --help
```

## Hardware and diagnostics notes [C Pass 4]

- **HVIL** is pass-through only on the REME; the REME does not check the HVIL loop.
- **Wake / KL15 (corrected in Pass 5) [C]:** CAN `0x12F` (byte 2 = `0x8A`) and
  the `15WUP` hardware pin (`A274*1B` pin 10) are **OR'ed**, not AND'ed. While a
  fresh valid `0x12F` is on the bus, CAN KL15 decides the wake; if `0x12F` is
  absent, `15WUP` alone can assert wake. This tool keeps sending `0x12F` with
  KL15 ON, so on the bench the CAN path drives wake.

- **Read-only UDS** is live on `0x60A` / `0x6F1` / `0x7BD`: service `0x19`
  (ReadDTCInformation, e.g. `0x19 02 FF` to see active inhibit DTCs if PWM will
  not enable) and `0x22` DIDs `0xDDF1` (HV DC-link voltage), `0xDDF3` (phase
  currents), `0xDDF4` (DC-link current), `0xDDF5` (speed), `0xDDF7` (torque trio),
  `0xDDFC` (0x29B derating bits) and `0xDDFE` (operating state). This tool does
  not send UDS requests; use a separate diagnostic tool.

### LV connector `A274*1B` bench pinout (Pass 5)

| Pin | Signal | Bench note |
|---|---|---|
| 12 | `30B<84` | 12 V supply (KL30B), 12.0-14.4 V |
| 10 | `15WUP` | wake-up; OR'ed with CAN 0x12F KL15 [C Pass 5] |
| 6 | `PT_CAN2H` | CAN high, 500 kbit/s |
| 7 | `PT_CAN2L` | CAN low |
| 4 | `CRASH+` | steady HIGH = healthy; LOW or falling edge = fault [C] |
| 5 | `CRASH-` | tie to GND, as in the car |

The firmware has **no PWM decoder** for `CRASH+`/`CRASH-` [C]: the monitored
inputs look for a steady high level, and a low level or a falling edge is
treated as a fault. A PWM heartbeat would therefore look like a fault [I].
Which MCU pin is the crash input is still open [X]. For the bench, tie
`CRASH-` (pin 5) to GND and read DTCs with UDS `0x19` once with `CRASH+` open
and once with `CRASH+` pulled high, to see whether an open crash line matters.

### Ian's DBC

A DBC file for these frames is included at `../REME/bmw_i3_reme.dbc`
(15 messages, 68 signals). It can be loaded in SavvyCAN or other CAN tools to
decode the same signals.

## Bench voltage window [C Pass 3]

| Supply | Bench value | Limits |
|---|---|---|
| KL30B (12 V) | **12.0-14.4 V** | UV faults 7.90 V / 7.81 V, soft OV 15.50 V, hard OV 17.30 V |
| HV DC-link | **>= 180.0 V** to enable | HV-OK flag on at >= 180.0 V, off at <= 165.0 V |
| HV DC-link after shutdown | wait for **<= 42.0 V** | discharge done <= 42.0 V; doc safe-touch below 60 V [X] |

The tool prints this window in the listen and transmit banners.

## Safety guardrails

- Default mode is listen-only; the tool also asks SocketCAN for listen-only mode.
- TX modes always start from the car idle command `00 fc 00 7d c0 5d d0 f7`
  (both limits 0 Nm, 0 rpm, 0.0 Nm, mode 0).
- Bench clamps [BENCH], all configurable: speed within +/-500 rpm (`--max-speed`),
  torque request within +/-10.0 Nm (`--max-torque-nm`), motoring limit (byte 0)
  up to 10.0 Nm (`--max-pos-limit-nm`), generating limit (byte 1) down to
  -10.0 Nm (`--max-neg-limit-nm`).
- 0x0AA byte 0 **and** byte 1 `>= 0xFD` are rejected (fault values [C]).
- Mode request nibble stays 0 unless `--allow-mode-req`; even then only 5 is
  accepted, because the lookup table maps only 0 and 5 to valid modes [C].
- Alive counters run 0..14 and never send 15 (= "no counter") [C].
- On `zero`/`standby`, Ctrl-C, `quit` or end of `--duration`, the tool sets
  byte 0 = `0x00` (0 Nm), byte 1 = `0xFC` (0 Nm), torque = 0.0 Nm (`0x7D0`),
  speed = 0 rpm (`0x5DC0`) and mode 0. On exit it keeps sending for
  `--shutdown-hold` seconds (default 3) and prints the 0x29C HV DC-link reading
  so you can watch it fall to <= 42 V (discharge done [C]) and below 60 V
  (safe-touch [X]).

## Telemetry decoded

| Frame | Field | Decoding |
|---|---|---|
| 0x0A8 | bits 24-39 speed | raw - 24000 rpm, -3..-1 invalid [C] |
| 0x0A8 | bits 40-51 | **HV DC electrical power**, `(raw - 1000) * 0.1` kW (range +/-100.0 kW) [C Pass 4] |
| 0x0A8 | bits 52-55 | **hardcoded constant 0xD** in this calibration, NOT the live state [C Pass 4]; shown as "hardcoded", never flagged as a fault |
| 0x0A8 | byte 7 | HV DC-link, 2 V/LSB [C]; 0xFD-0xFF = invalid markers |
| 0x0CD | bits 16-27 | **Actual motor torque**, `(raw - 2000) * 0.2` Nm [C Pass 4]; 0xFFD/E/F sentinels |
| 0x29B | bits 0-15 | **Fault/inhibit bitfield 1** [C Pass 4]; 0xFFFD/E/F invalid |
| 0x29B | bits 16-27 | **12-bit derating/status bitfield** (also UDS DID 0xDDFC) [C Pass 4] |
| 0x29B | bits 28-39 | positive-clamped telemetry [C]; 0xFFD/E/F sentinels |
| 0x29B | bits 48-63 | **Fault/warning bitfield 2** [C Pass 4]; 0xFFFD/E/F invalid |
| 0x29C | bits 0-11 | HV DC-link voltage, 1 V/LSB [C]; 0xFFD/E/F sentinels |
| 0x29C | bits 12-23, 24-35 | power/current capability telemetry [I role]; 0xFFD/E/F sentinels [C] |
| 0x29D | byte 0 | **stator / machine temperature**, raw - 48 degC [C]; 0x30 = 0 degC startup value, 0x37 = +7 degC |
| 0x29D | bits 8-11 | **LIVE 4-bit inverter operating state** [C Pass 4]: `0xD` Init/Off/Fault-Lockout, `0x0` Ready/Standby-Freewheel (or hard shutdown if a fault flag is set), `0x5` Active Torque Control, `0xA` ASC, `0xC` Active Discharge, `0xF` Invalid |
| 0x29D | bits 12-23 | **HV DC-link current**, `(raw - 2048) * 0.2` A [C Pass 4] |
| 0x29D | byte 3 | **IGBT junction temperature Tj1**, raw - 48 degC [C] |
| 0x29D | bits 32-43 | **FOC torque / ramp reference**, `(raw - 2000) * 0.2` Nm [C Pass 4] |
| 0x29D | bits 44-45 | diagnostic/limiter flag, 0 normal / 1 active [C Pass 4] |
| 0x29D | byte 6 low nibble (bits 48-51) | status: 0 = OK, 1 = fault (calla 0x360e == 0), 2 = 0x8005e24c() == 0 [C] |
| 0x29D | byte 6 high nibble / byte 7 | alive counter / CRC (DID 0x8F) [C] |
| 0x3C4 | bits 0-3, ten 6-bit fields | alive + event-driven diagnostic/fault-snapshot multiplexer [C Pass 4] |
| 0x0AA (listen) | byte 0 / byte 1 / bits 48-59 | motoring limit Nm, generating limit Nm, torque request Nm [C Pass 4] |
| 0x1FA (listen) | bits 12-13 | HV contactor status: 0 open, 1 precharge, 2 closed, 3 invalid [C Pass 4] |
| 0x12F (listen) | byte 2 low nibble | KL15: `0xA`..`0xD` ON, otherwise OFF/invalid [C Pass 4] |

Correction from Pass 3: 0x29D byte 0 is **not** a status byte. The 0x30 -> 0x37
change in the logs is the stator temperature estimate updating from 0 degC to
+7 degC, which is why it also happened in the charge log without any 0x0AA change.

The status/fault fields above live in the `FAULT_BITS` table in `reme_bench.py`.

## Tests

```
python3 -m pytest -q
```

Log-dependent tests skip cleanly when no car logs are present. Point them at a
folder of CSV logs with `REME_LOG_DIR` and `RDME_LOG_DIR` if you want those
checks to run. `REME_PST_BIN` can point at a local `pst.bin` copy for the
firmware CRC-table comparison.

## Open points

- Which MCU pin is `CRASH+` is not identified, and whether an open crash line
  inhibits enable or requests discharge is still open (Pass 5).
- Meaning of 0x29D status nibble value 2 (`0x8005e24c() == 0`) is only given as
  a firmware condition.
- Whether secondary frames (0x1A1, 0x1AC, others) are needed to avoid DTCs is [I].
- The 0x1FA RX timeout of about 1000 ms is [I].
- Nothing has been transmitted to a real REME yet.

## RDME (Range Extender DME) support

The same tool can now bench the BMW i3 REx engine controller, the RDME
(`RDME-01-RDME`, Continental, diagnostic address `0x09`), either on its own or
together with the REME. All RDME constants come from the RDME notes in
`../RDME/` (`RDME_BENCH_CAN_SPEC.md`, `RDME_LIMITS_AND_SENSORS.md`,
`RDME_PASS2_AUDIT.md`,
`RDME_PASS3_AUDIT.md`, `bmw_i3_rdme.dbc`) and were checked against the i3 car
logs (`ptcan_startup.csv`, `ptcan2_startup.csv`, `ptcan_startcharge.csv`).

`--target` chooses the ECU:

| `--target` | What it does |
|---|---|
| `reme` (default) | Exactly the REME behaviour described above. 0x0AA byte 3 stays `0x7D` as before. |
| `rdme` | RDME frames only. 0x0AA byte 3 starts at `0x7E` (0 Nm engine torque demand). |
| `both` | REME frames plus the RDME frames. The RDME side owns 0x2E3 (engine command), and 0x0AA byte 3 starts at `0x7E`. |

### Single-bus and dual-bus benches

- **One adapter (default):** every frame goes out on `--channel` (default `can0`).
  Use this when PT-CAN and PT-CAN2 are bridged on the bench, or when only one
  bus is wired.
- **Two adapters:** `--channel` carries **PT-CAN2** (REx bus: 0x2E3, 0x0AA, 0x100
  and all REME frames) and `--ptcan-channel` carries **PT-CAN** (vehicle bus:
  0x12F, 0x19B, 0x2CA, optional 0x0D9 / 0x1A1). With `--target both`, 0x12F and
  0x19B are sent on **both** buses, because both appear in the PT-CAN2 car log
  and the REME listens on PT-CAN2. Both buses run at 500 kbit/s [C].

Bring up the second adapter (only for a two-adapter bench):

```
sudo ip link set can1 up type can bitrate 500000
```

### RDME listen only

Decodes the RDME frames as well as the REME frames, and transmits nothing:

```
python3 reme_bench.py --target rdme
```

Replay the PT-CAN startup log to see the RDME telemetry decoded:

```
python3 reme_bench.py --target both --dry-run --replay <your_log.csv> --replay-speed 20
```

Check CRCs, including the RDME frames 0x19B and 0x0D9:

```
python3 reme_bench.py --verify-log <your_log.csv>
```

### RDME transmit

Safe idle: engine mode 0 (Off), speed setpoint 0 rpm, torque demand 0 Nm, crash status OK.

```
python3 reme_bench.py --target rdme --wake --log rdme_wake.csv
```

Interactive RDME session:

```
python3 reme_bench.py --target rdme --interactive --log rdme_bench.csv
```

Allow engine start/run (modes 2 and 3 enable fuel injection and ignition):

```
python3 reme_bench.py --target rdme --interactive --allow-engine-start
```

Only the required RDME set (0x0AA, 0x12F, 0x2E3, 0x19B):

```
python3 reme_bench.py --target rdme --wake --minimal
```

Add the optional 0x0D9 (mode 6) and 0x1A1 frames:

```
python3 reme_bench.py --target rdme --wake --enable-frame 0x0D9,0x1A1
```

REME and RDME together on one adapter:

```
python3 reme_bench.py --target both --interactive
```

REME and RDME together with two adapters (PT-CAN2 on can0, PT-CAN on can1):

```
python3 reme_bench.py --target both --interactive --channel can0 --ptcan-channel can1
```

Dry run of the RDME transmit mode:

```
python3 reme_bench.py --target rdme --dry-run --wake --duration 3
```

### Frames the tool sends to the RDME

| ID | Bus | Period | Protection | Content |
|---|---|---|---|---|
| 0x12F | PT-CAN | 100 ms | CRC DID 0x13, alive | byte 2 low nibble `0xA` = KL15 ON [C]. `--target rdme` uses Ian's example bytes `CRC 20 8A 1A F1 31 30 00`; `--target both` keeps the REME 0x12F bytes (also `0x8A`). |
| 0x2E3 | PT-CAN2 | 100 ms | CRC DID 0x7E, alive | byte 2 high nibble = EngineModeReq (0 Off, 1 Standby, 2 Start/Crank, 3 Run, 4 Controlled Stop, 5 Emergency Stop); byte 3 = speed setpoint, 40 rpm/bit [C] |
| 0x0AA | PT-CAN2 | 10 ms | none | byte 3 = engine torque/throttle demand, `Nm = raw - 126` (`0x7E` = 0 Nm, `0x9C` = +30 Nm, about `0xB8` = +58 Nm, `>= 0xFD` SNA) [C] |
| 0x19B | PT-CAN | 200 ms | CRC DID 0xFB, alive | byte 3 low nibble: `5` normal, `0xA` crash = fuel cut (latched until KL15 off) [C] |
| 0x100 | PT-CAN2 | 10 ms | CRC DID 0x53, alive | REME generator speed, 0 rpm. Recommended; the REME sends it itself when present [C] |
| 0x2CA | PT-CAN | 1000 ms | none | ambient temperature `78 78` = +20.0 degC, avoids an ambient timeout DTC [C] |
| 0x1A1 | PT-CAN | 20 ms | CRC DID 0x0C, alive | optional, vehicle speed 0 [C] |
| 0x0D9 | PT-CAN | 20 ms | CRC DID 0x43, alive | optional, mode nibble 6. **Not sent by default**: mode nibble `0xC` zeroes the 0x0AA torque demand [C] |

The RDME CRC-8 is the same as the REME CRC-8 (poly `0x1D`, init `0x00`, no final
XOR, 16-bit data-ID low byte first, CRC in byte 0). The tests check both
routines agree and match every checked frame in the three i3 logs.

### RDME interactive commands

| Command | What it does |
|---|---|
| `engmode <0..5\|off\|standby\|start\|run\|stop\|estop>` | 0x2E3 EngineModeReq. Starts at 0 (Off). `start` (2) and `run` (3) are refused unless `--allow-engine-start` is given [BENCH]. |
| `engspeed <rpm>` | 0x2E3 speed setpoint, 40 rpm/bit, rounded to the nearest 40 rpm. Default clamp 0..2500 rpm (`--max-eng-speed`) [BENCH]. The 0x2E3 setpoint only acts below 1500 rpm [C]. |
| `engtorque <Nm>` | 0x0AA byte 3, `Nm = raw - 126`. Starts at 0 Nm. Default clamp 0..20 Nm (`--max-eng-torque-nm`, never above 58 Nm) [BENCH]. |
| `crash <ok\|cut>` | 0x19B byte 3 low nibble `5` (normal) or `0xA` (fuel cut). Default `ok`. |
| `rdmezero` / `zero` | Engine mode 4 (Controlled Stop), torque demand 0 Nm, speed setpoint 0 rpm (plus the REME safe values with `--target both`). |
| `kl15 <on\|off>` | 0x12F KL15 nibble, works for the RDME too. |

### RDME telemetry decoded

| ID | Bus | Fields |
|---|---|---|
| 0x0A9 | PT-CAN | engine state (bits 0-3: 0 Off/Standby, 1 PreStart, 2 Start/Crank, 3 Run, 4 Controlled Stop, 5 Fault Shutdown), actual torque bits 4-15 `(raw - 2000) * 0.1` Nm, engine speed bits 24-35 `raw * 2.5 - 1000` rpm [C] |
| 0x2C0 | PT-CAN2 | TorqueMax / TorqueMin `raw * 0.5 - 1023.5` Nm, speed limit byte 3 `* 40` rpm, coolant byte 6 `raw - 48` degC [C] |
| 0x2EC | PT-CAN2 | 12-bit status/limit value sent to the REME [C] |
| 0x2B0 | PT-CAN | engine temperature byte 0, coolant/oil byte 1, byte 2 (`raw - 48` degC) [C/I] |
| 0x2A1, 0x102, 0x3D2 | PT-CAN / PT-CAN2 | raw status fields as listed in the DBC |
| 0x397, 0x509, 0x589 | PT-CAN | shown raw |

None of the RDME TX frames carry a CRC [C]. The command frames 0x2E3, 0x19B,
0x0AA byte 3 and 0x0D9 are also decoded with their RDME meaning.

### RDME bench notes

- Supply a stiff 12.5-13.8 V; the undervoltage threshold is 8.8 V [C].
- Wire discrete `15WUP` (+12 V) as well as sending 0x12F `0x8A`. The RDME uses
  CAN KL15, or falls back to `15WUP` when 0x12F is missing; a mismatch sets DTC
  `0x10`/`0x11` [C].
- Real firing needs the crankshaft position sensor (or a simulator) and the
  stock throttle body plugged in; both can stop the engine starting [C Pass 3].
  A missing coolant/oil/intake temperature or MAP sensor only logs DTCs and may
  lower the 0x2C0 limits [C/I Pass 3]. No network-management keep-alive frames
  are needed [C Pass 3].
- There is no 12 V starter: the REME cranks the engine.
- Crash cut-off is by CAN 0x19B only; no discrete crash input exists in the RDME firmware [C].
- Read-only diagnostics on PT-CAN: UDS request `0x6F1` (target byte `0x09`) ->
  response `0x609`; OBD `0x7E0`/`0x7DF` -> `0x7E8`. Useful `0x22` DIDs: `0x4807`
  engine rpm, `0x428E` received 0x2E3 mode, `0x4279` received speed setpoint,
  `0x428D` 0x0A9 engine state, `0x4402` engine temperature. `0x19` reads DTCs [C].

### REME <-> RDME start / stop sequence [C/I]

1. KL30 and `15WUP` on. Send 0x12F with KL15 ON. The RDME starts sending 0x0A9 (state 0), 0x2B0, 0x2C0.
2. `engmode standby`: the RDME should report 0x0A9 state 1.
3. Crank: the REME motors the engine (0x0AA), then `engmode start` (needs `--allow-engine-start`). The RDME enables injection/ignition and reports state 2.
4. `engmode run` once firing. Set `engspeed` for idle/low speed (below 1500 rpm). Above idle, raise `engtorque` above 0 Nm to make power while the REME holds speed.
5. Stop: ramp the REME generating load to 0 Nm, `engmode stop` (4), wait for rpm 0, `engmode off` (0), then KL15 off.

On Ctrl-C, `quit` or end of `--duration`, the tool does step 5 itself: mode 4
for the first half of the shutdown hold, then mode 0, with torque demand 0 Nm
and speed setpoint 0 (and the REME safe-stop values with `--target both`).

### RDME open points

- 0x0AA byte 3 alternates between `0x7D` and `0x7E` about every frame in the
  PT-CAN2 startup log. For the RDME `0x7D` means -1 Nm and `0x7E` means 0 Nm.
  `--target reme` keeps `0x7D`; `rdme` and `both` use `0x7E`. Ian's later
  `RDME_PASS3_AUDIT.md` says the REME ignores byte 3 and the RDME reads only
  byte 3, so sharing one 0x0AA frame is safe [C].
- In the PT-CAN2 startup log every 0x2E3 frame carries EngineModeReq `0xF` (SNA)
  and speed 0, so the logs do not show a real engine start command.
- With two adapters and `--target both`, the REME's 0x1A1 goes out on PT-CAN2
  only; the RDME reads 0x1A1 on PT-CAN, but it is optional.
- Nothing has been transmitted to a real RDME yet.

## Dashboard (browser)

`reme_dash.py` serves a dark oi-dash style dashboard on
`http://127.0.0.1:8765/` (opens in your browser unless `--no-browser`).
It uses only the Python 3 standard library plus `python-can`, with no npm or
build step. All CAN work (CRC, alive counters, frame packing, safety clamps
and decoding) is done by `reme_bench.py`, which the dashboard imports, so it
sends and decodes exactly what the command-line tool does.

The dashboard always starts in **LISTEN-ONLY**: nothing is transmitted until
you press **ARM TX** and confirm. `--demo` and `--replay` never open CAN
hardware.

### Launch examples

Try the dashboard without hardware (simulated REME + RDME that react to the controls):

```
python3 reme_dash.py --demo --target both
```

Play back a real i3 PT-CAN2 car log (loops; transmit stays disabled):

```
python3 reme_dash.py --replay <your_log.csv>
```

Listen-only on the bench (REME on `can0`), then arm TX from the page when ready:

```
python3 reme_dash.py --channel can0 --target reme
```

RDME only:

```
python3 reme_dash.py --channel can0 --target rdme
```

Dual-bus bench with two adapters (PT-CAN2 on `can0`, PT-CAN on `can1`), REME and RDME together:

```
python3 reme_dash.py --channel can0 --ptcan-channel can1 --target both
```

Different port, and don't open a browser (for example over SSH):

```
python3 reme_dash.py --demo --port 8770 --no-browser
```

Run the dashboard tests together with the bench tool tests:

```
python3 -m pytest -q
```

Other options: `--host` (default `127.0.0.1`, local only), `--bitrate`,
`--replay-speed`, `--minimal`, `--kl15-off`, `--shutdown-hold`, and the same
`--max-speed`, `--max-torque-nm`, `--max-pos-limit-nm`, `--max-neg-limit-nm`,
`--max-eng-speed`, `--max-eng-torque-nm` bench clamps as `reme_bench.py`.

### What the page shows

- **Top bar:** mode pill (`DEMO`, `REPLAY`, `LISTEN-ONLY`, red `TX ARMED`),
  target selector (`REME` / `RDME` / `BOTH`, changeable only while disarmed),
  bus/channel, HV pill (`>60 V LIVE`, `<60 V`, `<=42 V DISCHARGE DONE`),
  KL30B bench window hint (hover for the full window), **Record**,
  **Export CSV**, and the big red **E-STOP / SAFE ZERO** button (Escape key too).
- **REME panel:** dials for motor speed (0x0A8), actual torque (0x0CD, with the
  FOC reference torque from 0x29D as the amber marker), HV DC-link (0x29C, plus
  0x0A8 byte 7) and HV power (0x0A8); tiles for FOC torque ref, HV current,
  stator and IGBT Tj1 temperatures; inverter state badge (0x29D bits 8-11);
  status nibble, 0x29B fault/derating and 0x29D CRC badges.
- **RDME panel:** dials for engine speed and actual torque (0x0A9) and coolant
  (0x2C0); engine state badge; torque max/min, speed limit, 0x2EC status,
  0x2B0 engine temperature; ACSM crash status (0x19B).
- **Live graph:** scrolling multi-trace plot with selectable traces, 15/30/60/120 s
  window and pause/resume. Each trace is scaled to its own range.
- **Bench controls:** ARM TX / DISARM TX, minimal frame set, individual frame
  toggles (required frames are locked on); REME KL15, inverter mode 0/5,
  poslim, neglim, speed setpoint, torque request, with the zero-speed torque
  warning; RDME engine mode 0-5, engine speed setpoint, engine torque demand
  (0x0AA byte 3) and ACSM crash OK/Fuel Cut; event log.
- **CAN frame inspector:** every ID/direction with rate (Hz), count, age, DLC,
  raw bytes, CRC status, alive-counter errors, name and decoded summary.

### Dashboard safety gates

- Command changes are refused while listen-only (HTTP 409).
- ARM TX needs the confirmation dialog; arming starts from safe idle values.
- Inverter mode 5 needs the **unlock mode 5** tick box.
- Engine Start/Run (2/3) needs the **unlock engine Start/Run** tick box.
- `reme_bench.py` clamps apply (defaults +/-500 rpm, +/-10 Nm, engine 2500 rpm /
  20 Nm), and raw values >= 0xFD on the 0x0AA limit bytes and byte 3 are rejected.
- Required frames (REME 0x0AA/0x12F/0x1FA, RDME 0x0AA/0x12F/0x2E3/0x19B) cannot be switched off.
- **E-STOP / SAFE ZERO** works at any time: REME poslim/neglim/torque/speed/mode
  go to 0; RDME goes to Controlled Stop (4) then Off (0), 0 Nm, 0 rpm, crash OK.
  If TX is armed it stays armed and keeps sending the safe values.
- **DISARM TX** does the same safe stop, then goes back to listen-only.
- Closing the dashboard with Ctrl-C while armed sends the safe stop for
  `--shutdown-hold` seconds (default 3 s) before closing the bus.
- In listen-only the adapter is opened in listen-only mode where supported.
- If the CAN adapter cannot be opened, the page shows the error and keeps
  retrying; ARM TX is refused until the bus is available.

### Recording

**Record** starts collecting frames in memory; **Export CSV** downloads them in
the same CSV format as `reme_bench.py --log` (readable by `--replay` and
`--verify-log`). If nothing was recorded, Export CSV downloads the last
20 000 frames instead.
