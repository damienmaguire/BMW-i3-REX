# BMW i3 (I01) Range Extender DME (RDME-01) — Pass 3 Final Verification Audit

**Scope:** Final pre-handoff safety & completeness verification of `swfl_00001606.249_040_001`, ECE calibration `swfl_00001623.249_040_002`, `bmw_i3_rdme.dbc`, and all three live BMW i3 CAN logs (`ptcan_startup.csv`, `ptcan2_startup.csv`, `ptcan_startcharge.csv`) before Sam updates `/workspace/reme-bench-tool/`.  
**Labels:** `[C]` confirmed in code/cal/log; `[I]` inferred; `[H]` hypothesis; `[X]` external/open.

---

## 1. Full `0x0AA` Byte-by-Byte Audit & REME vs RDME Compatibility `[C]`

- **RDME RX Handler (`0xce5d0` -> `0xd00fc`):**
  - Checks `DLC >= 4` (`r13[-0x7f0c] > 3`).
  - Reads **ONLY Byte 3** (`r13[-0x6fd5]`). **Bytes 0, 1, 2, 4, 5, 6, and 7 are completely ignored by RDME.**
  - Scaling: `raw < 0xFD` -> `r13[-0x344e] = raw * 32 - 0xFC0` (**`1.0 Nm/bit, offset -126 Nm`**, `0x7E` = 0 Nm).
- **REME vs RDME Compatibility Verdict (Cross-checked against `/workspace/ian_reme/REME_BENCH_CAN_SPEC.md` and `ptcan2_startup.csv`):**
  - **REME reads:** Byte 0, **Byte 1** (`0xFC` standby / `0x88` active), **Byte 2** (mode request nibble), **Bytes 4–5** (16-bit speed setpoint `raw - 24000`), **Bytes 6–7** (12-bit torque-like). **REME ignores Byte 3.**
  - **RDME reads:** **Byte 3 ONLY.**
  - **Verdict: ZERO CONFLICT `[C]`.** Both ECUs share the single 10 ms `0x0AA` frame from EME on PT-CAN2 with completely disjoint byte assignments (car log: `00 fc/88 00 7d/7e c0 5d d0 f7`).
- **Actuation Chain, Timeout & Clamping (`0xbc888` -> `0xc1368` -> `r13[-0x4504]`):**
  - `0xbc888` is the **sole functional consumer** of `r13[-0x344e]` (the only other reader at `ctrl_decomp.c:984` rounds `>> 5` into 8-bit telemetry byte `r13[-0x200e]`).
  - `0xbc888` normalizes `(r13[-0x344e] - TorqueMin) / (TorqueMax - TorqueMin)` using RDME's own dynamic `0x2C0` torque envelope (`r13[-0x37ac]` / `r13[-0x37ae]`, which already reflects coolant temp, RPM, and cranking limits), clamps to `[0 .. cal[r2-22000]]` (**`0x8CCD` = 1.100×**), maps vs RPM through `0x8001388e` -> `r13[-0x128b]` -> `0xc1368` (`<< 2`) -> `r13[-0x4504]`.
  - **On `0x0AA` timeout (10 ms, Slot 13):** DEM `0x101` inhibits **0 FiM FIDs** (`FiM 0x168` remains permitted = `1`), so `r13[-0x344e]` **holds its last valid value** (or `0` = 0 Nm on cold boot).
  - **`0x0D9` override:** In `0xc1368`, if `0x0D9` ModeNibble `== 0x0C`, `r13[-0x4504]` is forced to `cal[r2-0x55AE] = 0x0000` (0 torque demand).

---

## 2. Full Byte-by-Byte Audit of `0x2E3` & Other RX IDs `[C]`

- **`0x2E3` (`0xce53c`):**
  - **B0:** CRC-8 (DataID `0x7E`, validated in `0x801b0`).
  - **B1[0:3]:** Alive counter (`0..14`, validated in `0x801b0`).
  - **B1[4:5]:** `EventReq` (`0xcff80`, triggers TX `0x102`). **B1[6:7]: UNREAD.**
  - **B2[0:3]: UNREAD.** **B2[4:7]:** `EngineModeReq` (`0xd0124`: `0..5, 0xF`).
  - **B3:** `SpeedSetpoint` (`0xcfe64`, `40 rpm/bit`, idle controller below 1500 rpm).
  - **B4, B5, B6, B7: COMPLETELY UNREAD.** No other byte in `0x2E3` gates cranking, fuel, spark, throttle, or torque/speed limits.
- **Other RX IDs (`0x19D, 0x1A1, 0x1F9, 0x328, 0x330, 0x3CD, 0x3F9, 0x541, 0x59D, 0x5E0`):**
  - None force a no-start, fuel cut, or speed/torque cap when absent on a standalone bench. `0x541` (MB03) is unmonitored; `0x59D`/`0x5E0` (MB04/05) only feed the 8-deep diagnostic/status queue `0xa40d0`; missing `0x2CA` falls back to default ambient temp; missing `0x330` inhibits only `FiM 0x29` (fuel-level/EVAP monitor).

---

## 3. ETB, Fuel/Ignition Power Stages & Missing-Sensor Bench Traps `[C/I]`

- **Hardware Power-Stage Enable (`0xb8ef8` -> `0x122f54(r13[0x9c4] == 0)` -> `0x847f8`/`0x847ec`):** Enables ETB H-bridge, fuel injector drivers, and ignition coil drivers whenever `r13[0x9c4] == 0` (cleared by `0xb8cb8` on `0x2E3` mode `1..4` when safety cutoff `r13[0x9c7] == 0`).
- **Missing-Sensor Impact Classification:**
  1. **Hard No-Start / Power-Stage Cut:**
     - **Crankshaft Position Sensor (CKP):** Required for tooth sync, RPM > 50 rpm, continuous fuel-pump run (`0xe8448` `RPM > 900` or cranking flag `r13[0xab1]`), and spark/injection scheduling `[C]`.
     - **Electronic Throttle Body (ETB / dual TPS):** Internal ETB/torque-monitor faults can trip `0xba660` -> `r13[0x9c7] = 1` -> `r13[0x9c4] = 1` -> disables hardware power stages (`0x122f54(0)`) `[C]`. **Keep the stock ETB plugged in on engine-stand runs** (or provide valid dual-TPS feedback).
  2. **Soft Limp / Torque or Speed Derate (Starts & Runs):**
     - **Coolant Temp (ECT), Oil Temp, Intake Air Temp (IAT), MAP:** Open/shorted sensors log DTCs and substitute calibration defaults (which may lower `0x2C0` `TorqueMax` / `SpeedLimit`), but do **not** block cranking or fuel/spark `[C/I]`.
  3. **DTC-Only / Check-Control Only (No Start Block):**
     - **Oil Pressure Switch (`GPDI 0xC3F9085A` -> `0xf1988`):** Debounced status/warning only; does not gate `0xb8cb8`, `0x9e388`, or `0xe8448` `[C]`.
     - **O2 / Lambda Sensor (`0xf05cc`):** Heater/DTC only; open-loop fueling runs normally `[C]`.
     - **Knock Sensor:** Timing retard / DTC only `[I]`.
     - **Pressurised Fuel Tank / EVAP / FTIV (`0x2E7`):** Check-Control `0x243` on `0x589` + cal fallback `0x8000` only `[C]`.

---

## 4. Network Management (`0x500–0x57F` / `0x509`) & Wake/Sleep Verdict `[C]`

- **Verdict: NO external NM keep-alive frames (`0x500–0x57F`) are required on the bench.**
- In `0xb8ef8` -> `0xb98a0`, `r13[0x875]` and `r13[0x8a6]` (KL15 active) stay latched at `1` **indefinitely** as long as `0x12F` (`ST_CON_VEH = 0x0A`) **and/or** hardwired `15WUP` (+12 V) with Vbat >= ~5.5 V is present. RDME transmits its own NM heartbeat `0x509` autonomously.

---

## 5. 100% Live-Log & DBC Cross-Check (`ptcan_startup`, `ptcan2_startup`, `ptcan_startcharge`) `[C]`

- **CRC-8 Pass Rate (RDME `FUN_000b86e0`: poly `0x1D`, init `0x00`, xor `0x00`, feeds `[DID, 0x00] + data[1:]`):**
  - `0x0D9` (DID `0x43`): **8,061 / 8,061 (100%)**
  - `0x100` (DID `0x53`): **25,492 / 25,492 (100%)**
  - `0x12F` (DID `0x13`): **2,639 / 2,639 (100%)**
  - `0x19B` (DID `0xFB`): **879 / 879 (100%)**
  - `0x1A1` (DID `0x0C`): **12,746 / 12,746 (100%)**
  - `0x1D0` (DID `0x07`): **263 / 263 (100%)**
  - `0x3EC` (DID `0xAE`): **101 / 101 (100%)**
  - `0x3F9` (DID `0x37`): **275 / 275 (100%)**
  - `0x2E3` (DID `0x7E`): **938 / 938 (100%)** (verified in `REME_BENCH_CAN_SPEC.md` and `FUN_000b86e0` table)
  - *(Note: Pass 2's chat summary had a typo citing `0xD4/0xD5/0x4C`; `RDME_BENCH_CAN_SPEC.md` and `bmw_i3_rdme.dbc` already had the exact verified DataIDs `0x13 / 0xFB / 0x7E`!)*
- **Decoded Signal Physical Ranges:** All 85 DBC signals decode to physically consistent values across all 3 logs (`0x2C0` `TorqueMax = 0..61.0 Nm`, `TorqueMin = 0..0.5 Nm`, `SpeedLimit = 1520..8160 rpm`, `CoolantTemp = 6 °C`; `0x0A9` `ActualTorque = -9.0..0.0 Nm`; `0x0AA` `TorqueCmd = -1..0 Nm`; `0x2CA` `AmbientTemp = 7.0 °C`; `0x330` `Odometer = 110217 km`).
- **Changing / Non-Zero Bytes in RDME TX Frames Not Yet Fully Named in DBC:**
  - `0x2B0`: B0 (`0x30/0x31`), B1 (`0x3b..0x3d`), B2 (`0x00/0x02`), B3 (`0xc5/0xc6`) — already decoded as 4 raw/temp bytes in DBC; B4–B5 fixed `0xFF`.
  - `0x397`: B0 (`0x00/0x02`), B1 (`0x29..0x40`), B3 (`0x96/0x97`), B4 (`0x01`), B5 (`0x1f`) — already decoded as raw fields in DBC.
  - `0x509` (NM): B4 (`0x6e/0xff`), B5 (`0x32/0xff`), B7 (`0x09` = source node ID) — raw 64-bit payload in DBC.
  - `0x589` (Check-Control): `40 22 00 14/15 ff ff ff ff` — raw 64-bit payload in DBC.
  - `0x2A1`, `0x3D2`, `0x2EC`, `0x0A9`, `0x2C0`: all active bytes covered in DBC; `0x600` absent in startup/charge logs.
