# BMW i3 (I01) Range Extender DME (RDME-01) — Bench CAN Specification

**Sources:** Continental `RDME-01-RDME` (diagnostic address `0x09`) application `swfl_00001606.249_040_001` (PowerPC VLE big-endian, MPC5xxx, loaded at `0x60000–0x1FFFDF`, Ghidra `/workspace/ian_i3_rdme/gh/`) + ECE calibration `swfl_00001623.249_040_002` (loaded at `0x40000–0x5535B`, accessed via `r2 = 0x80008248` -> cal offset `0x8248`), cross-validated against real BMW i3 CAN logs `/workspace/ian_i3_edme/logs/ptcan_startup.csv`, `ptcan2_startup.csv`, and `ptcan_startcharge.csv`.

**Evidence Labels:** `[C]` confirmed from firmware code/tables and/or live log; `[I]` inferred; `[H]` hypothesis; `[X]` external/open.  
**Scope:** Functional bench control, CAN telemetry, and read-only diagnostics on owned hardware. Strictly no immobiliser, EWS/ISN, seed-key (`0x27`), or bypass analysis.

---

## 1. Safety Gate & Immobiliser Verdict

- **No immobiliser / EWS / ISN / challenge-response channel exists on CAN** `[C]` (confirmed in `FINDINGS_immo_check.md`).
- **No hidden non-CAN authentication lock exists on the engine-start, fuel, or ignition enable path** `[C]`. Tracing the full chain from KL15 (`0xb8ef8` -> `r13[0x875]` -> `0xb98a0` -> `r13[0x8a6]`) through the operating mode state machine (`0xb8cb8` -> `r13[-0x1296]` / `r13[0x9c4]`) down to the 2-cylinder fuel-cut bitmask (`0x9e388` -> `r13[-0x14cf]`) and hardware actuator enable (`0x122f54` -> `0x847f8`) shows only standard KL15, operating mode (`0x2E3`), crash (`0x19B`), and AUTOSAR FiM fault-permission checks.

---

## 2. FlexCAN Controller Mapping (`0x658D4`)

The FlexCAN driver configuration at `0x658D4` points to three controller descriptors at `0x65EA8`, `0x65EB8`, and `0x65EC8` `[C]`:

| Slot | HW Ctrl | Bus Role | Bitrate / CTRL Reg | MB Table | MB Count | Notes |
|---|---|---|---|---|---|---|
| **0** | HW 1 | **PT-CAN2 (REx bus)** `[C]` | 500 kbit/s (`0x26049B00`) | `0x65CF0` | 15 (11 RX, 4 TX) | Direct RDME ↔ REME / EME REx bus |
| **1** | HW 2 | **XCP / Calibration** `[I]` | `0x22044900` (faster prescaler) | `0x65D68` | 5 (1 RX `0x7A0`, 4 TX `0x7A1–0x7A4`) | Engineering calibration bus; not needed on bench |
| **2** | HW 0 | **PT-CAN (Vehicle bus)** `[C]` | 500 kbit/s (`0x26049B00`) | `0x65D90` | 35 (21 RX, 14 TX) | Vehicle KL15 (`0x12F`), crash (`0x19B`), UDS/OBD, status TX |

### 2.1 Complete Hardware Mailbox Table `[C]`

Each 8-byte slot entry points to a 12-byte descriptor `[ID<<3, Mask<<3, CallbackStructPtr]`. Direction byte `+2`: `0x01 = RX`, `0x00 = TX`.

- **Slot 0 — PT-CAN2 (15 MBs):**
  - **RX:** `0x0AA` (MB13), `0x100` (MB10), `0x112` (MB19), `0x1D0` (MB17), `0x2B3` (MB20), `0x2E3` (MB12), `0x3A0` (MB03), `0x3D0` (MB11), `0x3E8` (MB09), `0x3EC` (MB18), `0x500–0x57F` mask `0x780` (MB15, NM)
  - **TX:** `0x102` (MB14), `0x2C0` (MB00), `0x2EC` (MB01), `0x509` (MB16, NM)
- **Slot 1 — XCP (5 MBs):**
  - **RX:** `0x7A0` (MB08) | **TX:** `0x7A1` (MB04), `0x7A2` (MB05), `0x7A3` (MB06), `0x7A4` (MB07)
- **Slot 2 — PT-CAN (35 MBs):**
  - **RX:** `0x0D9` (MB23), `0x12F` (MB13), `0x19B` (MB22), `0x19D` (MB35), `0x1A1` (MB33), `0x1F9` (MB29), `0x2CA` (MB01), `0x2E7` (MB18), `0x328` (MB17), `0x330` (MB02), `0x380` (MB24), `0x3CD` (MB30), `0x3F9` (MB32), `0x500–0x57F` mask `0x780` (MB15, NM), `0x541` (MB03), `0x59D` (MB04), `0x5E0` (MB05), `0x6F1` mask `0x7F0` (MB14, UDS), `0x7A0` (MB08, XCP), `0x7DF` (MB26, OBD func), `0x7E0` (MB25, OBD phys)
  - **TX:** `0x0A9` (MB21), `0x2A1` (MB07), `0x2B0` (MB16), `0x397` (MB28), `0x3D2` (MB34), `0x509` (MB20, NM), `0x589` (MB06), `0x600` (MB19), `0x609` (MB00, UDS resp), `0x7A1–0x7A4` (MB09–12, XCP), `0x7E8` (MB27, OBD resp)

---

## 3. Exact CRC-8 & Alive Counter Rules `[C]`

All 10 CRC-protected RX frames use **AUTOSAR E2E Profile 1** implemented in `FUN_000b86e0` using the 256-byte lookup table at `0x68EA7`:

- **Algorithm:** Standard MSB-first CRC-8, **polynomial `0x1D`** (SAE J1850), **init `0x00`**, **final XOR `0x00`** (no output inversion).
- **DataID (16-bit, LSB first):** Feeds `DID_lo = DID & 0xFF`, then `DID_hi = (DID >> 8) & 0xFF` (`0x00` for all 10 IDs — note this runs an extra table lookup `tbl[tbl[DID_lo]]`!), then payload bytes `1 .. DLC-1`. Result is placed in **Byte 0**.
- **Alive Counter:** **Byte 1 low nibble (bits 8..11)**, cycling `0..14` (`0x0..0xE`). RDME rejects `0xF` (SNA) and rejects consecutive identical values (`alive == prev`).
- **Calibration Enable/Debounce:** Enabled in `swfl_00001623` at `cal+0x2BA8..0x2BCF` (all non-zero: debounce = 5 frames; `0x3EC` CRC = 10).
- **Live-Log Verification:** Verified **100.00% PASS (37,942 / 37,942 frames, 0 failures)** across `ptcan_startup.csv` and `ptcan2_startup.csv`.
- **RDME TX Frames:** None of RDME's 9 operational TX frames use a CRC or alive counter `[C]`.

```python
# Exact RDME / BMW E2E Profile 1 CRC-8 (verified 37,942/37,942 against live i3 logs)
def make_crc8_table(poly=0x1D):
    tbl = []
    for i in range(256):
        c = i
        for _ in range(8):
            c = ((c << 1) ^ poly) & 0xFF if (c & 0x80) else (c << 1) & 0xFF
        tbl.append(c)
    return tbl

CRC8_TBL = make_crc8_table(0x1D)

def bmw_rdme_crc8(payload: bytearray, did: int) -> int:
    # payload[0] is skipped (CRC byte); computes over [DID_lo, DID_hi, payload[1:]]
    c = CRC8_TBL[((did >> 8) & 0xFF) ^ CRC8_TBL[did & 0xFF]]
    for b in payload[1:]:
        c = CRC8_TBL[b ^ c]
    return c
```

---

## 4. Operational RX Frame Table (COM RX PDU Table `0x64E14`) `[C]`

All operational frames are **Intel (little-endian)**; bit 0 = Byte 0 bit 0. Timeout column is word 11 of the COM RX PDU table (10 ms ticks; `0xFFFF` = disabled).

### 4.1 PT-CAN2 RX Frames (Bus 2 / Slot 0)

| ID | DLC | Period (Log) | Timeout | CRC DID | Alive | Signals (StartBit | Len, Scaling, Offset, Units, Notes) |
|---|---|---|---|---|---|---|
| **`0x2E3`** | 8 | 100 ms | 110 ms (`0x0B`) | **`0x7E`** | B1[0:3] | **Primary Engine Command (EME -> RDME):** B1[4:5] (12|2) `EventReq` (triggers TX `0x102`); **B2[4:7] (20|4) `EngineModeReq`**: `0`=Off, `1`=Standby, `2`=Start/Crank, `3`=Run, `4`=Controlled Stop, `5`=Emergency Stop, `0xF`=SNA; **B3 (24|8) `SpeedSetpoint`**: `40 rpm/bit`, offset `0`, range `0..8160 rpm` (raw `0..204`, SNA `>=0xFB`). |
| **`0x0AA`** | 8 | 10 ms | 10 ms (`0x01`) | None | None | **Primary Engine Torque/Throttle Demand (shared with REME):** RDME reads **B3 (24|8)** (`1.0 Nm/bit, -126 Nm`, `0x7E` = 0 Nm, SNA `>=0xFD`). Normalized via `0xbc888` -> `0xc1368` -> `r13[-0x4504]` as main torque/throttle demand above idle `[C]`. |
| **`0x100`** | 8 | 10 ms | 10 ms (`0x01`) | **`0x53`** | B1[0:3] | **REME Generator Speed:** **B3..4 (24|16)** `1 rpm/bit`, offset `-24000 rpm` (`0x5DC0` = 0 rpm in log; SNA `0xFFFF`). Used in `0xb42e0` for engine-stopped/speed plausibility (`abs(rpm) <= 5`). |
| **`0x112`** | 8 | 10 ms | 10 ms (`0x01`) | None | None | **HV Power/Energy:** B0..1 (0|16, SNA `>=0x3FFF`), B2..3 (16|16, SNA `>=0x1FFF`). Multiplied `(w0 - 0x8000)*w1/100` in `0xb4360`. |
| **`0x1D0`** | 8 | 1000 ms | 1100 ms (`0x6E`) | **`0x07`** | B1[0:3] | **EME Status:** B2[0:1] (16|2), B2[4:5] (20|2). Validated in `0x805d0`/`0x800e4`; unpacked signals not consumed by engine-run path. |
| **`0x2B3`** | 8 | 100 ms | 110 ms (`0x0B`) | None | None | **REx Fuel/Status:** B5[0:3] (40|4). Consumed in `0x7c8e0` (energy/emissions counter). |
| **`0x3A0`** | 8 | 5000 ms | 5500 ms (`0x226`) | None | None | **REx Bus Status:** B7[0:1] (56|2). Consumed in `0xb81ac`/`0xb85ac`. |
| **`0x3D0`** | 2 | 1000 ms | 1100 ms (`0x6E`) | None | None | **REx Wake/After-run Req:** B0[0:1] (0|2). OR'd into keep-awake `r13[0x988]` (`0xfbd1c`). |
| **`0x3E8`** | 2 | 1000 ms | 1100 ms (`0x6E`) | None | None | **REx Energy/Wake:** B0[0:1] (0|2) keep-awake; B0[4:7]..B1 (4|12) `*10` (SNA `>=0xFFD`), consumed in `0x7c8e0`. |
| **`0x3EC`** | 8 | 1000 ms | 1100 ms (`0x6E`) | **`0xAE`** | B1[0:3] | **REx Status:** B1[4:7] (12|4). Unpacked to `r13[-0x8d1]` (not consumed by run path). |

### 4.2 PT-CAN RX Frames (Bus 1 / Slot 2)

| ID | DLC | Period (Log) | Timeout | CRC DID | Alive | Signals (StartBit | Len, Scaling, Offset, Units, Notes) |
|---|---|---|---|---|---|---|
| **`0x12F`** | 8 | 100 ms | 110 ms (`0x0B`) | **`0x13`** | B1[0:3] | **BDC Terminal Status (KL15):** **B2[0:3] (16|4) `ST_CON_VEH`**: `0..9` = KL15 OFF (`0x06` Wohnen, `0x08` Prüfen); **`10..13` (`0x0A` Fahren) = KL15 ON**; `14..15` = SNA (falls back to discrete 15WUP). |
| **`0x19B`** | 8 | 200 ms | 220 ms (`0x16`) | **`0xFB`** | B1[0:3] | **ACSM Crash Status:** **B3[0:3] (24|4) `CrashStatus`**: `== 10` (`0x0A`) sets `r13[-0x8c5] = 1` -> **emergency shutdown / fuel cut** (`0xe8448`). Normal = `5` (`0x05`, seen in logs). |
| **`0x0D9`** | 8 | 20 ms | 30 ms (`0x03`) | **`0x43`** | B1[0:3] | **Vehicle Load/Torque Req:** B2..3[0:3] (16|12) `0.025 %/bit` (0..4000 -> 0..100%); B3[4:7] (28|4) mode nibble (`1, 6, 8, 12`). Consumed in `0xc0eb8`/`0xc1368`. |
| **`0x1A1`** | 5 | 20 ms | 20 ms (`0x02`) | **`0x0C`** | B1[0:3] | **Vehicle Speed:** B2..3 (16|16) raw speed; B4[0:3] (32|4) status nibble. |
| **`0x2CA`** | 2 | 1000 ms | 1100 ms (`0x6E`) | None | None | **Ambient Temperature:** B0 (0|8) and B1 (8|8): **`0.5 °C/bit`, offset `-40 °C`** (SNA `>=0xFB`). Log `5e 5e` = **+7.0 °C**. |
| **`0x1F9`** | 2 | 1000 ms | 1100 ms (`0x6E`) | None | None | **Vehicle Wake/After-run Req:** B0[0:1] (0|2). OR'd into `r13[0x988]` (`0xfbd1c`). |
| **`0x2E7`** | 8 | 1000 ms | 1100 ms (`0x6E`) | **`0xC4`** | B1[0:3] | **Fuel Tank / Pressure:** B3..4[0:3] (24|12, SNA `>=0xFFD`); B4[4:5] (36|2) status. Consumed in `0x10b5b8`/`0xf63d0`. |
| **`0x330`** | 8 | 10000 ms | 11000 ms (`0x44C`) | None | None | **Odometer & Fuel Level:** B0..2 (0|24) odometer km (log `110217 km`); B3 (24|8) fuel level (clamped `0..127`, SNA `0xFF`); B6[0:1] (48|2) status. |
| **`0x3F9`** | 8 | 1000 ms | 1100 ms (`0x6E`) | **`0x37`** | B1[0:3] | **Vehicle Status:** B2 (16|8), top 3 bits tested (`0xd0d28`). |
| **`0x19D`** | 8 | 300 ms | 330 ms (`0x21`) | None | None | **Vehicle Time/Distance:** B0..3 (0|32). |
| **`0x328`** | 6 | 1000 ms | 1100 ms (`0x6E`) | None | None | **Relative Time:** B0..3 (0|32) seconds. |
| **`0x380`** | 7 | ~2500 ms | Disabled | None | None | **VIN (7 ASCII chars):** B0..6 copied directly to `r13[-0x1329..-0x1323]`. |
| **`0x3CD`** | 8 | 1000 ms | Disabled | None | Yes | **Multiplexed Diagnostic/Status:** Parsed in `0x80604`. |

---

## 5. Operational TX Frame Table (COM TX PDU Table `0x652C0`) `[C]`

| ID | Bus | DLC | Period | Signals (StartBit | Len, Scaling, Offset, Units, Notes) |
|---|---|---|---|---|
| **`0x0A9`** | PT-CAN | 8 | 100 ms | **Primary Engine Status:** **B0[0:3] (0|4) `EngineState`** (`0`=Off, `1`=Standby, `2`=Start/Crank, `3`=Run, `4`=Controlled Stop, `5`=Fault Stop, `0xF`=SNA); **B0[4:7]..B1 (4|12) `ActualTorque`** centered at `2000` (`0x7D0` = 0 Nm in log, ~`0.1 Nm/bit, -200 Nm` `[I]`); B2 (16|8) status; **B3..4[0:3] (24|12) `EngineSpeed`** **`2.5 rpm/bit`, offset `-1000 rpm`** (`0x190` = 400 -> 0 rpm in log `[C]`); B5..6 (40|16) u16 (SNA `0xFFFF`). |
| **`0x2C0`** | PT-CAN2 | 8 | 100 ms | **REx Torque/Speed Limits & Coolant Temp (to REME/EME):** B0..1[0:3] (0|12) `TorqueMax` **`0.5 Nm/bit, -1023.5 Nm`** (log `0x879` = +61.0 Nm); B1[4:7]..B2 (12|12) `TorqueMin` **`0.5 Nm/bit, -1023.5 Nm`** (log `0x800` = +0.5 Nm); **B3 (24|8) `SpeedLimit`** **`40 rpm/bit`** (0..8160 rpm; log `0xCC` -> `0x26` = 1520 rpm); B4 (32|8) status; **B6 (48|8) `CoolantTemp`** **`1 °C/bit`, offset `-48 °C`** (log `0x36` = +6 °C). |
| **`0x2B0`** | PT-CAN | 6 | 100 ms | **Engine Temperatures:** B0 (0|8) `EngineTemp` (`1 °C/bit, -48 °C`, log `0x31` = +1 °C); B1 (8|8) `CoolantOrOilTemp` (`1 °C/bit, -48 °C`, log `0x3B` = +11 °C); B2 (16|8) temp (`1 °C/bit, -48 °C`); B3 (24|8) pressure/temp raw (log `0xC5`). |
| **`0x2A1`** | PT-CAN | 5 | 100 ms | **Diagnostic/Status Telemetry:** 2-bit flags at bits 0, 6, 32, 34; 4-bit field at bit 2; two 12-bit telemetry fields at bits 8 (offset +600, log `0x258` = 600) and 20. |
| **`0x2EC`** | PT-CAN2 | 2 | 2000 ms / on-change | **RDME -> REME Status/Limit:** B0..1[0:3] (0|12), clamped `<=0xFFC`. Received by REME on PT-CAN2 (`REME_BENCH_CAN_SPEC.md`). |
| **`0x102`** | PT-CAN2 | 2 | Event-triggered | **Event Ack:** B1[4:5] (12|2). Triggered on-demand when `0x2E3` B1[4:5] (`EventReq`) != 0 (`0x805b4`). |
| **`0x397`** | PT-CAN | 7 | 1000 ms / on-change | **Fuel/Emission Telemetry:** B0[0:5] (0|6), B0[6:7] (6|2), B1 (8|8), B2 (16|8), B3..4 (24|16), B5..6 (40|16). |
| **`0x3D2`** | PT-CAN | 2 | 1000 ms / on-change | **Wake/After-run Status:** B0[2:3] (2|2) (`0, 2, 3`). |
| **`0x509`** | Both | 8 | ~640 ms | **Network Management (NM):** Log payload `00 00 00 00 6e 32 00 09` (node ID `0x09`). |
| **`0x589`** | PT-CAN | 8 | Event/diag | **Diagnostic/Check-Control Status:** Log payload `40 22 00 15 ff ff ff ff`. |

---

## 6. Engine Start / Run / Stop & REME Coordination Sequence `[C/I]`

The i3 REx has **no 12 V starter motor** — the **REME** HV generator cranks the 647 cc 2-cylinder engine mechanically, while **RDME** controls fuel injection, ignition, and throttle:

1. **Wake & KL15:** Apply KL30 (+12 V) and discrete `15WUP` (+12 V). Send `0x12F` on PT-CAN with `ST_CON_VEH = 0x0A` (Fahren), valid CRC (DID `0x13`), and incrementing alive counter. RDME sets `r13[0x875] = 1` and `r13[0x8a6] = 1` and begins transmitting `0x0A9` (state `0`), `0x2B0`, `0x2C0`, `0x509`.
2. **Pre-Start Standby:** Send `0x2E3` on PT-CAN2 with `EngineModeReq = 1` (Standby), `SpeedSetpoint = 0`, valid CRC (DID `0x7E`), and incrementing alive. Confirm `0x0A9` `EngineState` transitions to `1`.
3. **Crank & Start:**
   - Command **REME** (`0x0AA` on PT-CAN2) to motor/crank the engine up to cranking/start RPM (see `REME_BENCH_CAN_SPEC.md`), and ensure `0x100` reports generator speed (or let REME send `0x100` directly on PT-CAN2).
   - Command **RDME** via `0x2E3` with `EngineModeReq = 2` (Start/Crank). In `0xb8cb8`, RDME clears `r13[-0x1296] = 0` (enabling 2-cylinder fuel injection & ignition in `0x9e388`), clears `r13[0x9c4] = 0` (enabling hardware power stages via `0x122f54` -> `0x847f8`), and reports `0x0A9` `EngineState = 2`.
4. **Run / Power Generation:**
   - Once firing/above idle threshold, command `0x2E3` with `EngineModeReq = 3` (Run) and set `SpeedSetpoint` = `target_rpm / 40` (e.g. `0x3C` = 2400 rpm idle, `0x6B` = 4280 rpm full power; `0xb22e8` loads `r13[-0x425c]` from `0x2E3` B3 when mode == 3).
   - RDME reports `0x0A9` `EngineState = 3`, actual RPM (`0x0A9` B3..4), torque (`0x0A9` B0..1), and torque limits/coolant temp (`0x2C0`).
   - REME absorbs engine torque into the HV DC bus under speed/torque control (`0x0AA`).
5. **Clean Shutdown:**
   - Ramp REME generating load to 0 Nm.
   - Send `0x2E3` `EngineModeReq = 4` (Controlled Stop) -> RDME cuts fuel (`r13[-0x1296] = 0xFF`) while keeping power stages active until RPM drops to 0.
   - Once RPM = 0, send `0x2E3` `EngineModeReq = 0` (Off), then drop `0x12F` `ST_CON_VEH` to `0x06` (Wohnen) / remove `15WUP`.

---

## 7. Minimal Bench Spoof Set `[C/I]`

To wake RDME, clear start-blocking CAN timeouts, and command engine start/run/stop on a standalone bench (both PT-CAN and PT-CAN2 at **500 kbit/s**):

| Priority | Bus | ID | DLC | Period | CRC DID | Alive | Bench Payload / Key Fields |
|---|---|---|---|---|---|---|---|
| **Required** | PT-CAN | `0x12F` | 8 | 100 ms | `0x13` | B1[0:3] | `ST_CON_VEH = 0x0A` (B2 = `0x8A` or `0x0A`). Example (alive=0): `CRC 20 8A 1A F1 31 30 00`. |
| **Required** | PT-CAN2 | `0x2E3` | 8 | 100 ms | `0x7E` | B1[0:3] | **Engine cmd:** B2[4:7] = `0/1/2/3/4`, B3 = `rpm / 40`. Example Run @ 2400 rpm (mode=3, B3=`0x3C`, alive=0): `CRC 00 30 3C FF FF FF FF`. |
| **Required** | PT-CAN | `0x19B` | 8 | 200 ms | `0xFB` | B1[0:3] | **No-Crash:** B3[0:3] = `0x5` (MUST NOT be `0xA`!). Example (alive=0): `CRC 40 40 55 FD FF FF FF`. |
| **Recommended** | PT-CAN2 | `0x100` | 8 | 10 ms | `0x53` | B1[0:3] | Generator speed (B3..4 = `rpm + 24000`, `0x5DC0` = 0 rpm). Supplied natively if REME is on PT-CAN2. |
| **Required (for power > idle)** | PT-CAN2 | `0x0AA` | 8 | 10 ms | None | None | **Engine torque demand:** B3 = `126 + Nm` (`0x7E` = 0 Nm, `0x9C` = +30 Nm, max ~`0xB8` = +58 Nm). Already sent if controlling REME on PT-CAN2. |
| **Recommended** | PT-CAN | `0x2CA` | 2 | 1000 ms | None | None | Ambient temp: `78 78` (+20.0 °C) to avoid ambient-temp timeout DTC. |
| **Optional** | PT-CAN | `0x0D9` | 8 | 20 ms | `0x43` | B1[0:3] | Vehicle load request: `CRC 00 00 60 FF FF FF FF` (mode 6, 0% load) to avoid `0x0D9` timeout DTC. |
| **Optional** | PT-CAN | `0x1A1` | 5 | 20 ms | `0x0C` | B1[0:3] | Vehicle speed = 0: `CRC 00 00 00 88` to avoid speed timeout DTC. |

*(Note: If running **RDME + REME together** on a shared PT-CAN2, REME already transmits `0x100` and consumes `0x0AA`/`0x2EC`, while the bench controller sends `0x12F`, `0x19B`, `0x2CA` on PT-CAN and `0x2E3`, `0x0AA` on PT-CAN2.)*

---

## 8. Read-Only Diagnostics (UDS `0x6F1`/`0x609` & OBD `0x7E0`/`0x7E8`) `[C]`

ISO-TP on PT-CAN (Slot 2): UDS functional/physical request `0x6F1` (with target address byte `0x09` in BMW extended addressing) -> response `0x609`; OBD-II `0x7E0` / `0x7DF` -> `0x7E8`.

- **Supported Read-Only Services (Service Table `0x649C0–0x64A58`):** `0x10` DiagnosticSessionControl, `0x14` ClearDiagnosticInformation, **`0x19` ReadDTCInformation** (handler `0xC2C90`), **`0x22` ReadDataByIdentifier** (handler `0xC3430`, 414 DIDs at `0x634F0–0x64858`), `0x3E` TesterPresent, plus OBD-II modes `0x08/0x09/0x0A`. *(Security access `0x27` intentionally omitted.)*
- **Useful Bench-Monitoring `0x22` DIDs (Confirmed from DID Table `0x634F0`):**

| DID | Len | RAM / Source | Description |
|---|---|---|---|
| `0xF190` | 17 | `0x400178F2` | VIN (17 ASCII bytes) |
| `0xF186` | var | `0xC718C` | Active Diagnostic Session |
| `0xF18C` | 10 | `0xC38E0` | ECU Serial Number |
| `0xF150` | 3 | `0xC37B4` | Hardware / Software Version |
| **`0x4807`** | 2 | `0x40004EFC` (`r13-0x4204`) | **Actual Engine RPM** (`1 rpm/LSB`) |
| **`0x428E`** | 1 | `0x40008831` (`r13-0x8cf`) | **RX `0x2E3` Engine Mode Request** (0..5, 0xF) |
| **`0x4279`** | 1 | `0x40008833` (`r13-0x8cd`) | **RX `0x2E3` Speed Setpoint** (internal `*1.25`) |
| **`0x428D`** | 1 | `0x40007E6B` (`r13-0x1295`) | **TX `0x0A9` Engine State** (0..5, 0xF) |
| **`0x42B3`** | 2 | `0x4000594E` (`r13-0x37b2`) | **TX `0x0A9` Torque** (internal s16) |
| **`0x4402`** | 1 | `0x40007F1C` (`r13-0x11e4`) | **Engine Temperature** (raw for `0x2B0` B0) |
