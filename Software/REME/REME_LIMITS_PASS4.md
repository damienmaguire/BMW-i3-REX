# BMW i3 (I01) REx REME — Pass 4 Final Functional & Bench-Test Report

**Target:** BMW i3 REx REME (`1232 8662295`, TriCore `SAK-TC1797`, `pst.bin` @ `0x80020000`, `dst.bin` @ `0x801C0000–0x801FFFFF`, `a0 = 0xD0008200`, `a1 = 0x8002E6CC`, `a9 = 0x80094AC0`).  
**Scope:** Closes out all 6 open functional/bench-testing items from Passes 1–3. Strictly functional inverter, CAN, resolver, hardware interlock, and read-only UDS diagnostics only.  
**Evidence tags:** `[C]` Confirmed directly in firmware/calibration/logs · `[I]` Inferred with strong evidence · `[H]` Hypothesis · `[X]` Unverified / open.

---

## 0. Critical Corrections & Bench-Test Updates to Passes 1–3 `[C]`

1. **`0x1FA` (HV Contactor Status) IS REQUIRED for bench enable `[C]`:**
   - Pass 3 attributed `a0-0x3d68 == 2` (`[a2]#0x11` in `FUN_8004c836`) to `0x12F`. Direct tracing proves `a0-0x3d68` is driven by **`0x1FA` bits 12–13** (byte 1 bits 4–5, `dst = 0xd00040d0` -> `a0-0x40ed` -> `a0-0x3d37` -> `a0-0x3d76` -> `cal(0x2a0)` -> `a0-0x3d68`).
   - In `0x8004d278`, if `[a2]#0x11 == 0` (`0x1FA` bits 12–13 != `2`), the state machine **forces ready/enable bit `[a2]#0xd = 0`**, inhibiting PWM enable.
   - Car logs confirm `0x1FA` byte 1 transitions `0x45 -> 0x55 -> 0x65` (bits 12–13: `0 -> 1 -> 2`, HV contactors open -> precharge -> closed).
   - **Bench rule:** Send **`0x1FA`** with **bits 12–13 = `2`** (e.g. `41 65 00 00 00 00 00 00` every 100–500 ms).
2. **`0x12F` byte 2 low nibble (KL15 / `ST_CON_VEH`) MUST be `0xA..0xD` (10..13) for enable `[C]`:**
   - `0x12F` RX callback (`0x800714a4..0x80071574`) decodes **byte 2 low nibble** (`a0-0x4156`), NOT byte 4, to set `0xd0000084` bit 2 -> `a0-0x40b2` -> `a0-0x40fa` -> `a0-0x3d49` -> `a0-0x3daf` -> **`a0-0x3dda`** (KL15 Active).
   - If `0x12F` byte 2 low nibble is `1..8` (e.g., `0x86` in the charge log), `a0-0x3dda = 0` and `FUN_8004d3b8` sets `param_16 = 1`, locking the REME in State 1 (Off/Standby). In `ptcan2_startup.csv`, byte 2 transitions `0x86 -> 0x8A` (`6 -> 10`), turning KL15 ON.
3. **Live 4-bit Inverter Operating State is `0x29D` bits 8–11 — NOT `0x0A8` bits 52–55 `[C]`:**
   - **`0x0A8` bits 52–55** (`a0-0x3d82 <- 0xd000a090 <- 0x8009166e`) is **hardcoded constant `0xD` (13)** in this calibration because `cal(0x1264)[0x18] == 1`. Confirmed 100% `0xD` across all 17,518 `0x0A8` frames in both car logs.
   - **`0x29D` bits 8–11** (`a0-0x3d7b <- a0-0x1858 <- a0-0x3d83 <- cal(0x518)[a0-0x3e0f]`) is the **LIVE 4-bit Inverter Operating State**. Confirmed in `ptcan2_startup.csv` transitioning `0xD (13, Off/Init) -> 0x0 (0, Ready/Freewheel)` when `0x12F` byte 2 enters `0x8A`, while staying `0xD` in `ptcan2_startcharge.csv`.

---

## 1. Exact Physical Units & Roles of `0x0AA` Command Fields & Limit Ceilings `[C]`

### 1.1 Proof of Torque Q-Format (`1/16 Nm/LSB` outside FOC, `1/32 Nm/LSB` inside FOC) `[C]`
In `0x80054b26..0x80054b60`, actual estimated torque `a0-0x4afc` (which feeds `0x0CD` bits 16–27) is converted to IEEE-754 float32 and multiplied by `0x3D800000 = 0.0625 = 1/16` (or `-1/16` for negative torque) to index the Y-axis of 2D calibration map `a9+0x7b0` (`0x801c8e70`), whose float32 axes are:
- **X-axis (speed):** `[0, 1000, 2000, 3000, 4000, 5000, 6000, 7000]` rpm
- **Y-axis (torque):** `[0, 20, 40, 60, 80, 100]` Nm

Therefore, **`a0-0x4afc`, `a0-0x4b50`, `a0-0x4b4a`, `a0-0x4b48` are in exact Q4 Nm (`1/16 Nm/LSB`)** `[C]`.  
In `FUN_8005bfc4` (`sm.c`), all three `0x0AA` torque inputs are multiplied by 2 (`<< 1`) before entering the FOC control loop (`a0-0x2234`, `a0-0x2210`, `a0-0x220e`), and actual torque coming out of FOC (`a0-0x23b4`) is divided by 2 (`>> 1`) at `0x8005bf94`. Therefore **FOC internal torque variables are in exact Q5 Nm (`1/32 Nm/LSB`)** `[C]`.

### 1.2 Complete `0x0AA` Command Field Decode `[C]`
In `0x80024ec0..0x80024f0c`, the FOC torque demand `a0-0x21d6` is clamped to `[max(a0-0x220e, cal(0x123c)[+0x3e]), min(a0-0x2210, cal(0x123c)[+0x00])]`, proving that **byte 0 is the positive (motoring) torque limit** and **byte 1 is the negative (generating) torque limit**:

| `0x0AA` Field | Bit Range | Internal RAM (Q4 Nm) | FOC RAM (Q5 Nm) | Exact Physical Formula & Range | Bench / Car-Log Verification |
|---|---|---|---|---|---|
| **Byte 0** | bits 0–7 | `a0-0x4b4a = b0 << 3` | `a0-0x2210` | **Positive (Motoring) Torque Limit:** `Nm = raw * 0.5` (valid `0..252` = `0.0 .. +126.0 Nm`; `>= 0xFD` = fault) | Car log = `0x00` (0.0 Nm, REx never motors forward in logs). **Must be > `0x00` to motor forward on bench!** `[C]` |
| **Byte 1** | bits 8–15 | `a0-0x4b48 = (b1 << 3) - 0x7E0` | `a0-0x220e` | **Negative (Generating) Torque Limit:** `Nm = (raw - 252) * 0.5` (valid `0..252` = `-126.0 .. 0.0 Nm`; `>= 0xFD` = fault) | Car log: `0xFC = 0.0 Nm` (idle) -> **`0x88 = 136 -> -58.0 Nm`** (active REx generating limit, exact match to i3 REx 25–28 kW generator rating!) `[C]` |
| **Mode Nibble** | bits 20–23 | `a0-0x3d69 -> a0-0x3d88` | — | **Operating Mode Request:** `0` = Standby/Freewheel, `5` = Active Torque Control (all other values fault & force `0`) | Confirmed via `a9+0x11c8` table `[C]` |
| **Speed Setpoint** | bits 32–47 | `a0-0x4b36 = raw - 24000` | `a0-0x2232` (`±12000`) | **Speed Setpoint:** `rpm = raw - 24000` (`1 rpm/LSB`, FOC clamped `±6000 rpm`; `>= 0xFFFD` = fault) | Car log = `24000` (`0x5DC0` = 0 rpm) `[C]` |
| **Torque Setpoint** | bits 48–59 | `a0-0x4b50 = raw * 3.2 - 6400` | `a0-0x2234` (`±6400`) | **Signed Torque Request:** `Nm = (raw - 2000) * 0.2` (`0.2 Nm/LSB`, `0x7D0 = 0.0 Nm`, valid `0..4000` = `±400.0 Nm`, FOC clamped `±200.0 Nm`; `>= 0xFFD` = fault) | Car log = `2000` (`0x7D0` = 0.0 Nm) `[C]` |

### 1.3 Calibration Limit Ceilings (`±1360`, `±2813`, `cal(0x123c)`)
- **FOC hard torque clamps (`cal(0x123c)` @ `0x801ca6ec`, Q5 Nm):**
  - `+0x00` (max positive motoring torque) = `+2688` = **`+84.0 Nm`** `[C]`
  - `+0x3e` (max negative generating torque) = `-2560` = **`-80.0 Nm`** `[C]`
- **Derating-engine torque ceiling (`a9+0x5e0` & `a9+0x1138..11b4`, Q4 Nm):**
  - **`±1360`** in Q4 Nm (`1/16 Nm/LSB`) = **`±85.0 Nm`** (degraded 50% step `±680` = `±42.5 Nm`), matching `cal(0x123c)` (`+84 / -80 Nm`) `[C]`.
- **Channel 1 base ceiling (`a9+0x5c8`):**
  - **`±2813`** (degraded steps `±1407` / `±923` / `±703`). Used in `0x80049892`, `0x8004b0c6`, `0x8004b312` as the parallel channel-1 limit alongside `±1360` (`a9+0x5e0`). Exact physical unit is either **`±175.8 A`** (if Q4 A = `1/16 A/LSB`, matching `a0-0x4da6` DC current) or **`±281.3 A_pk`** (if `0.1 A/LSB`) `[I]`.

---

## 2. Complete State Machine (`FUN_8004c836`) & `0x29D` Bits 8–11 State Map `[C]`

### 2.1 Bridge / PWM Mode (`a0-0x1ab0 -> a0-0x3e0e`, mapped 1:1 via `cal(0x51c) = [0, 1, 2, 3]`) `[C]`
| Value | Bridge / Switching Mode |
|---:|---|
| `0` | **Freewheel / SPO** (all 6 IGBTs OFF) |
| `1` | **Active Short-Circuit (ASC)** (3-phase short) |
| `2` | **Active PWM Switching** (normal FOC modulation) |
| `3` | **Gate-Drive Pre-Enable Self-Test** |

### 2.2 Internal State (`a0-0x3e0f` / `0xD00043F1`) -> `0x29D` Bits 8–11 (`cal(0x518)` @ `0x801c8768`) `[C]`
| Internal `a0-0x3e0f` | `a0-0x1ab2` Case | Bridge `3e0e` | `cal(0x518)` -> `0x29D[8:11]` | Plain-English Operating State | Trigger / Entry Condition |
|---:|---:|---:|---:|---|---|
| `0` | — | `0` | **`0xD` (13)** | **Init / Power-On** | Boot default before state machine runs `[C]` |
| `1` | `0` | `0` (SPO) | **`0xD` (13)** | **Off / Standby-Unready / Fault Lockout** | `param_16 != 0` (KL15 OFF `a0-0x3dda == 0` or hardware/sensor fault via `FUN_8004d3b8`) `[C]` |
| `2` | `8` | `1` (ASC) | **`0xA` (10)** | **ASC Pre-Test / Transition** | Entered from State `15` when `param_8 != 0` `[C]` |
| `3` | `9` | `0` (SPO)* | **`0x0` (0)** | **Ready / Standby-Freewheel** | Default ready state when `0x0AA` mode = `0` (*`FUN_8004d536` may pick ASC if speed > threshold) `[C]` |
| `4` | `2` | `1` (ASC) | `0xF` (`0xFF`) | **Test / Manual ASC** | Internal `a0-0x3d88 == 6`, `3df6 == 2` (disabled in i3 CAN cal) `[C]` |
| `5` | `1` | `2` (PWM) | `0xF` (`0xFF`) | **Test / Manual PWM** | Internal `a0-0x3d88 == 6`, `3df6 == 1` (disabled in i3 CAN cal) `[C]` |
| **`6`** | **`7`** | **`2` (PWM)** | **`0x5` (5)** | **Active Torque Control** | **`0x0AA` mode nibble = `5`** (`a0-0x3d88 = 4`, `param_2 = 6`) with all preconditions met `[C]` |
| `7..12, 18` | `7` | `2` (PWM) | `0xF` (`0xFF`) | **Other Generic Active Modes** | Speed/voltage/current modes in jump table (disabled by `a9+0x11c8`) `[C]` |
| **`13` (`0xD`)** | **`4`** | `FUN_8004d536` | **`0xC` (12)** | **Active Discharge** | Entered when `param_3 != 0` (HV discharge requested) `[C]` |
| **`14` (`0xE`)** | **`3`** | **`0` (SPO)** | **`0x0` (0)** | **Emergency / Hard Shutdown** | Highest-priority override `param_14 != 0` (`FUN_8004d3f6`, severe fault) `[C]` |
| **`15` (`0xF`)** | **`6`** | **`3` (Test)** | **`0xD` (13)** | **Pre-Enable Gate-Drive Self-Test** | Entered from State `1` when `param_11 != 0` (ready to start) `[C]` |
| **`16` (`0x10`)** | **`5`** | **`1` (ASC)** | **`0xA` (10)** | **Forced Safe-State ASC** | Entered when `param_13 != 0` (overvoltage / high-speed fault) `[C]` |
| `17` (`0x11`) | `10` | `2` (PWM) | `0xF` (`0xFF`) | **Active Pre-Test / Excitation** | Entered from `ab2 == 8` when `param_9 != 0` (`FUN_8004de02`) `[C]` |

**Plain-English `0x29D` bits 8–11 decoder for bench UI:**
- `0x0` = **Ready / Freewheel** (or Hard Shutdown `0xE` if fault flag set)
- `0x5` = **Active Torque Control (PWM ON)**
- `0xA` = **Active Short-Circuit (ASC)**
- `0xC` = **Active Discharge**
- `0xD` = **Off / Init / Pre-Check / Fault Lockout**
- `0xF` = **Invalid / Fault Sentinel**

*(Reminder: **`0x0A8` bits 52–55** is permanently `0xD` in this calibration via `0x8009166e` / `cal(0x1264)[0x18] == 1`; do not use it to monitor operating state.)*

---

## 3. Complete TX Telemetry Field Decode (`0x0A8`, `0x0CD`, `0x29B`, `0x29C`, `0x29D`, `0x3C4`)

| CAN ID | Bit Range | COM Buffer / Source RAM | Exact Formula & Physical Meaning | Car Log Range | Evidence |
|---|---|---|---|---|---|
| **`0x0A8`** | **bits 0–11** | `d0001f0a <- a0-0x4ba0 <- d000a07a <- 0x8009158c` | **Hardcoded constant `0x2D1` (721)** (enabled by `cal(0x1264)[9] == 1`; `0xFFF/E/D` fault sentinels) | `721` (const) | `[C]` |
| **`0x0A8`** | **bits 12–23** | `d0001f18 <- 0xFFFF` (`0x8005d16a`) | **Unused / hardcoded `0xFFF`** | `4095` (const) | `[C]` |
| **`0x0A8`** | **bits 24–39** | `d0001f04 <- a0-0x4b88` | **Mechanical Speed:** `rpm = raw - 24000` (`1 rpm/LSB`) | `23998..24000` (-2..0 rpm) | `[C]` |
| **`0x0A8`** | **bits 40–51** | `d0001f02 <- a0-0x4b9c <- a0-0x4caa` (`I_dc * V_dc >> 13`) | **HV DC-Link Electrical Power:** `kW = (raw - 1000) * 0.1` (`0.1 kW/LSB`, `1000 = 0.0 kW`, range `-100.0 .. +100.0 kW`; `0xFFF/E/D` = fault) | `1000` (0.0 kW; `4093 = 0xFFD` at boot) | `[C]` |
| **`0x0A8`** | **bits 52–55** | `d000407b <- a0-0x3d82 <- 0x8009166e` | **Hardcoded constant `0xD` (13)** (`cal(0x1264)[0x18] == 1`; not live state) | `13` (const) | `[C]` |
| **`0x0A8`** | **bits 56–63** | `d000407e <- a0-0x3d7d <- a0-0x17de >> 6` | **HV DC-Link Voltage:** `V = raw * 2` (`2 V/LSB`; `0xFD = 253` at boot = init sentinel) | `1..195` (2..390 V) | `[C]` |
| **`0x0CD`** | **bits 16–27** | `d0001f20 <- a0-0x4b8a <- a0-0x4afc` (`a0-0x23b4 >> 1`) | **Actual / Estimated Motor Torque:** `Nm = (raw - 2000) * 0.2` (`0.2 Nm/LSB`, `0x7D0 = 0.0 Nm`, range `±400.0 Nm`; `0xFFF/E/D` = fault). All other bytes hardcoded `0xFF`. | `1997..2002` (-0.6..+0.4 Nm) | `[C]` |
| **`0x29B`** | **bits 0–15** | `d0001f0e <- a0-0x4b96 <- a0-0x1860 <- a0-0x4ba8` | **16-bit Fault / Inhibit Bitfield 1** (assembled bit-by-bit via `FUN_8005bf60` @ `0x80059164`; `0xFFFF/E/D` = invalid) | `0x0000` | `[C]` |
| **`0x29B`** | **bits 16–27** | `d0001f12 <- a0-0x4b92 <- a0-0x185a <- a0-0x4ba2` | **12-bit Derating / Status Bitfield** (assembled via `FUN_8005bf60` @ `0x80059014`; also exposed on UDS DID `0xDDFC`; `0xFFF/E/D` = invalid) | `0x000` | `[C]` |
| **`0x29B`** | **bits 28–39** | `d0001f0c <- a0-0x4b98 <- d000a082 <- a0-0x23ae * 0.1` | **12-bit Positive FOC Telemetry** (computed in FOC loop `0x80092aa0`, scaled `* 0.1`, clamped `0..4095`; likely available power/flux/voltage margin; `0xFFF/E/D` = invalid) | `0..1335` | `[C math, I role]` |
| **`0x29B`** | **bits 40–47** | `d0004081 <- a0-0x3d80 <- d000a086 <- 0x80091544` | **Boolean flag, hardcoded `0`** in this calibration (`cal(0x1264)[0x13] == 0`, `cal(0x125c)[0x29] == 0`) | `0` (const) | `[C]` |
| **`0x29B`** | **bits 48–63** | `d0001f10 <- a0-0x4b94 <- a0-0x185e <- a0-0x4ba6` | **16-bit Fault / Warning Bitfield 2** (assembled via `FUN_8005bf60` @ `0x80058eec`; `0xFFFF/E/D` = invalid) | `0x0000` | `[C]` |
| **`0x29C`** | **bits 0–11** | `d0001f1a <- a0-0x4b90 <- a0-0x17de` | **HV DC-Link Voltage:** `V = raw * 1` (`1 V/LSB`; `0xFFF/E/D` = fault) | `0..420 V` | `[C]` |
| **`0x29C`** | **bits 12–23** | `d0001f1c <- a0-0x4b8e <- a0-0x188e <- a0-0x2616 * 5/32` | **12-bit Positive Capability / Available Torque or Current Limit** (`0xFFF/E/D` = fault; `290` at 390 V idle) | `0..290` | `[C math, I role]` |
| **`0x29C`** | **bits 24–35** | `d0001f00 <- a0-0x4b9e <- a0-0x187e <- a0-0x24e6 * 0.4` | **12-bit Thermal / Power-Loss or Secondary Limit Telemetry** (computed in `0x8009234c`; `0xFFF/E/D` = fault) | `0..4093` | `[C math, I role]` |
| **`0x29C`** | **bits 36–63** | `8002bbec` (ROM const `0xFFFFFFFF`) | **Unused padding — always `0xF`** (byte 4 high nibble & bytes 5–7 always `0xF`) | `0xF` (const) | `[C]` |
| **`0x29D`** | **bits 0–7** | `d000407d <- a0-0x3d7e <- a0-0x250c` | **Stator / Machine Temperature:** `°C = raw - 48` (`0x30 = 0 °C`, `0x37 = +7 °C`) | `48..55` (0..+7 °C) | `[C]` |
| **`0x29D`** | **bits 8–11** | `d000407a <- a0-0x3d7b <- a0-0x3d83 <- cal(0x518)[a0-0x3e0f]` | **LIVE 4-bit Inverter Operating State** (`0xD`=Off/Init, `0x0`=Ready, `0x5`=Active Torque, `0xA`=ASC, `0xC`=Discharge, `0xF`=Fault; also UDS DID `0xDDFE`) | `13 -> 0` (startup), `13` (charge) | `[C]` |
| **`0x29D`** | **bits 12–23** | `d0001efe <- a0-0x4b9a <- a0-0x4da6 * 5/16 + 2048` | **HV DC-Link Current (`I_dc`):** `A = (raw - 2048) * 0.2` (`0.2 A/LSB`, `0x800 = 0.0 A`, range `-409.6 .. +409.4 A`; also UDS DID `0xDDF4`) | `2046..2048` (-0.4..0.0 A) | `[C]` |
| **`0x29D`** | **bits 24–31** | `d000407c <- a0-0x3d7f <- a0-0x4dfc` | **IGBT Power-Module `Tj1` Temperature:** `°C = raw - 48` (`0xFD` at boot = init sentinel) | `56..59` (+8..+11 °C) | `[C]` |
| **`0x29D`** | **bits 32–43** | `d0001f1e <- a0-0x4b8c <- a0-0x222c * 5/32 + 2000` | **FOC Torque / Ramp Reference (`a0-0x222c`):** `Nm = (raw - 2000) * 0.2` (`0x7D0 = 0.0 Nm`; `a0-0x222c` is Q5 Nm rate-limited torque output at `0x800937f4`) | `2000` (0.0 Nm) | `[C]` |
| **`0x29D`** | **bits 44–45** | `d000407f <- a0-0x3d81 <- a0-0x4ba4` (`0x8005bb48`) | **2-bit Diagnostic / Limiter Flag** (`0` normal, `1` active) | `0` | `[C]` |
| **`0x29D`** | **bits 48–51** | `d0004080 <- a0-0x3d7c` (`0x80059640`) | **4-bit Availability / Status Nibble:** `0` = OK, `1` = fault, `2` = alt | `0` | `[C]` |
| **`0x3C4`** | **bits 0–63** | `d00040ab` (4-bit idx) + `d00040b5, 40b4, 40ac..40b3` (ten 6-bit u8) | **Event-Driven Diagnostic / Fault-Snapshot Multiplexer** (`0x8006cebe..0x8006cf30`): loaded via `a0-0x40af[0..10]`, triggered on demand via `Com_TriggerTransmit` (`0x80071f4a`), resets `a0-0x40af[0] = 0x0F` after send (not cyclic; 108 frames in startup log, 0 in charge log) | Event-driven | `[C]` |

---

## 4. Exact RX Timeout Periods, `0x12F` Terminal Map & `0x1FA` Contactor Map `[C]`

### 4.1 RX Timeout Execution Groups & Exact Timeout Windows `[C code, I exact task ms]`
`0x80071c7a` increments `a0-0x3966[i]` each call until it equals table byte `b2` (from `0x80028E20`), then sets timeout flag `a0-0x39bc[i] = 1` and feeds elapsed STM0 time (`0xF0000210 / 90 = 1 µs/tick`) to DEM debouncer `0x800695c6`. The 4 timeout group wrappers run in separate OS tasks:

| Group Wrapper | PDUs Covered | OS Task Table | Nominal Bus Period (car logs) | `b2` (missed cycles) | Effective Timeout Window |
|---|---|---|---|---:|---|
| `0x80071e00` | PDUs `2..23` (`0x0AA`, `0x100`, `0x112`, `0x1D0`, `0x1FA`, etc.) | `0x8004560e` (`0x80031294`, 10 ms task) | `0x0AA / 0x100 / 0x112`: **10 ms**; `0x1D0`: **100 ms**; `0x1FA`: **1000 ms** | `0x0AA, 0x100, 0x112`: **`1`**; `0x1D0`: **`5`**; `0x1FA`: **`100`** | `0x0AA / 0x100 / 0x112`: **~20 ms** (1 missed 10 ms tick + DEM debounce); `0x1D0`: **~50–100 ms**; `0x1FA`: **~1000 ms** `[I]` |
| `0x80071df2` | PDUs `24..27` (`0x1A1`, `0x1AC`, `0x432`, `0x12F`) | `0x80030be0` (`0x80030bb4`, 20 ms task) | `0x1A1`: **20 ms**; `0x12F / 0x1AC`: **100 ms** | `0x1A1`: **`1`**; `0x12F, 0x1AC`: **`5`** | `0x1A1`: **~40 ms**; `0x12F / 0x1AC`: **~100–200 ms** (5 × 20 ms ticks + DEM debounce) `[I]` |
| `0x80071de4` | PDUs `31..39` (`0x2E3`, `0x3E5`, `0x3E4`, etc.) | `0x80030798` (`0x8003074c`, 10 ms task) | `0x2E3`: **10 ms** | `0x2E3`: **`1`** | `0x2E3`: **~20 ms** `[I]` |
| `0x80071dd6` | PDU `40` (`0x102`) | `0x800451aa / 0x80045c2c` | — | `255` | Disabled / ~2.5 s `[I]` |

**Bench takeaway:** Transmit `0x0AA` every **10 ms**, `0x12F` every **100 ms**, and `0x1FA` every **100–500 ms** (well inside their timeout windows).

### 4.2 `0x12F` Terminal State (`ST_CON_VEH`, Byte 2 Low Nibble) — Exact Firmware Table `[C]`
Decoded in `0x800714a4..0x80071574` from `0x12F` **byte 2 bits 0–3** (`a0-0x4156`):

| `0x12F` Byte 2 Low Nibble | `0xd0000086` | `0xd0000084` Bit 2 | Effect on `a0-0x3dda` (KL15) & State Machine |
|---|---|---|---|
| `0x1 .. 0x8` (e.g. `0x86` in charge log) | `0` (Standby / Parking) | `0` | **KL15 OFF** (`a0-0x3dda = 0`) -> `param_16 = 1` locks REME in State `1` (Off/Standby) `[C]` |
| `0x9` (KLR / Radio) | `1` | `0` | **KL15 OFF** (`0xd0000084` bit 1 set for `8..13`, bit 2 still `0`) `[C]` |
| **`0xA .. 0xD`** (e.g. `0x8A` in startup log) | **`2` (KL15 / Driving)** | **`1`** | **KL15 ON** (`a0-0x3dda = 1`) -> allows REME to leave State `1` and enter Ready (`0x0`) / Active (`0x5`)! (`0xD` also sets bit 3 -> `a0-0x4104 = 1`, crank/start) `[C]` |
| `0x0, 0xE, 0xF` | `3` (Invalid/Fault) | `0` | Clears bits 1–3 of `0xd0000084` (KL15 OFF / fault) `[C]` |

### 4.3 `0x1FA` HV Contactor Status (Byte 1 Bits 4–5) — `cal(0x2a0)` Table `[C]`
`cal(0x2a0)` @ `0x801c8688` = `[0, 1, 2, 3, 3, 3, 3, 3, 0, ...]`, indexed by `0x1FA` bits 12–13 (`0..2` valid; `3` logs fault at `0x8005b484`):
- **`0`** (e.g. byte 1 = `0x45`) -> `a0-0x3d68 = 0` (HV Contactors Open -> triggers shutdown/discharge checks at `0x8004dba4`, inhibits ready bit `[a2]#0xd`).
- **`1`** (e.g. byte 1 = `0x55`) -> `a0-0x3d68 = 1` (HV Precharge -> inhibits ready bit `[a2]#0xd`).
- **`2`** (e.g. byte 1 = `0x65`) -> **`a0-0x3d68 = 2` (HV Contactors Closed)** -> sets `[a2]#0x11 = 1`, **required** to allow `[a2]#0xd = 1` (Ready/Enable) at `0x8004d278`.

---

## 5. Resolver Faults & Discrete Hardware Interlocks (HVIL / Wake / Crash)

### 5.1 Resolver / Rotor-Position Fault Checks & PWM Inhibit `[C path, I LOS/DOS]`
- **3-Channel ADC / Resolver Hardware Monitor (`0x80022e08..0x80022e40` -> `0x80053792..0x80053814`):**
  - `0x80022e08` reads TC1797 ADC0 (`0xf01011bc`), ADC1 (`0xf01015bc`), ADC2 (`0xf01019b8`) into `a0-0x4c00`, `a0-0x4bfe`, `a0-0x4bfc`.
  - `0x80053792` runs all three channels through range/plausibility monitor `0x800522d6` (using calibration limits `a9+0x964 / 0x978 / 0x98c`), setting fault flags `a0-0x3dd9`, `a0-0x3dd8`, `a0-0x3dd7` and reporting DEM events via `0x80068f96` / `0x800695c6`.
- **PWM Inhibit via DEM Fault Masks (`FUN_8004d3b8` & `FUN_8004d3f6`):**
  - `FUN_8004d3b8` (`param_16`) queries DEM inhibit masks `FUN_8004d640` (`a1-0x1abe`) and `FUN_8004d62c` (`a1-0x1ab8`) via `calla 0x360e`, and `FUN_8004d3f6` (`param_14`) queries `FUN_8004d622` (`a1-0x1ab6`). Any active sensor/ADC/resolver fault mapped into those DEM inhibit masks forces `param_16 = 1` (State `1` Off) or `param_14 = 1` (State `0xE` Emergency SPO) `[C]`.
  - **Bench takeaway:** An unplugged resolver will trip the ADC/resolver plausibility monitor and inhibit PWM enable; keep the REME connected to the REx motor's resolver (or a sin/cos simulator) for live PWM tests `[I]`.

### 5.2 Discrete Hardware Interlocks (HVIL, Wake-Up, Crash) `[C GPIO reads, I role]`
- **HVIL (High-Voltage Interlock Loop):** Confirmed in BMW I01 HV documentation (`i01_hv.txt`) and firmware scan that **the REME does NOT evaluate the HVIL loop itself** (it only passes HVIL through the connector; EME/SME evaluates it) `[C]`.
- **Discrete Wake-Up / KL15 Hardware Pin (`0x800715e0..0x8007160c` & `0x80049312`):**
  - `0x80049312` checks **BOTH** `0xd0000084` bit 2 (CAN `0x12F` byte 2 low nibble `0xA..0xD`) **AND** `0xd0000084` bit 0 / `0xd00000f9` bit 0 (discrete wake/KL15 hardware state set at `0x80071600`). On the bench, supply **12 V to KL30B + the wake-up/KL15 pin** (if separate on the LV harness) AND send `0x12F` with byte 2 = `0x8A` `[C]`.
- **Discrete GPIO Port Inputs (`0x80043052..0x800430d0`):**
  - Reads TC1797 GPIO Port IN registers `P2` (`0xf0000e24` bits 10, 13, 15), `P3` (`0xf0000f24` bits 0, 1, 2), and `P8` (`0xf0001424` bit 1) into `0xd0007828..0xd0007831` (gate-driver ready/fault/DESAT/hardware-shutdown & ACSM crash-line inputs `[I]`). Exact pin-to-connector mapping requires the physical LV connector pinout (not in firmware) `[X]`.

---

## 6. Read-Only UDS Diagnostics Inventory (`0x60A` / `0x6F1` / `0x7BD`) `[C]`

### 6.1 Supported Read-Only UDS & OBD-II Services (`0x8002af04..0x8002b0bc`) `[C]`
- **UDS Read-Only / Session Services:**
  - `0x10` — DiagnosticSessionControl (`0x800808bc`)
  - `0x14` — ClearDiagnosticInformation (`0x8007fdbe`)
  - `0x19` — ReadDTCInformation (`0x8008037e`) — **very useful on the bench to read exact active inhibit DTCs if PWM refuses to enable!**
  - `0x22` — ReadDataByIdentifier (`0x8008044a`, DID table `0x80028674..0x80028848`)
  - `0x3E` — TesterPresent (`0x80080028`)
- **OBD-II Read-Only Services:** `0x01` (Current Data), `0x02` (Freeze Frame), `0x03` (Stored DTCs), `0x04` (Clear DTCs), `0x07` (Pending DTCs), `0x09` (Vehicle Info), `0x0A` (Permanent DTCs).

### 6.2 Bench-Useful `0x22` ReadDataByIdentifier (DID) Table (`0x80028674..0x80028848`) `[C]`
| DID | Size / Source RAM | Meaning / Bench Use | Evidence |
|---|---|---|---|
| **`0xDDF1`** | `u16` @ `0xd0001ede` (`a0-0x17de`) | **HV DC-Link Voltage** (`Q5 V = 1/32 V/LSB`, exact high-res internal reading) | `[C]` |
| **`0xDDF3`** | `3 × u16` @ `0xd0001eea/eec/eee` (`a0-0x17f8/f6/f4`) | **3-Phase Current / Sensor Channels (U, V, W)** | `[C addr, I phases]` |
| **`0xDDF4`** | `u16` @ `0xd0001efe` | **HV DC-Link Current (`I_dc`)** (same encoding as `0x29D` bits 12–23: `0.2 A/LSB`, `+2048` offset) | `[C]` |
| **`0xDDF5`** | `u16` @ `0xd0001f08` (`a0-0x4cdc`) | **16-bit Internal Speed / Rotor Telemetry** | `[C]` |
| **`0xDDF7`** | `3 × u16` @ `0xd0001f2c`, `0xd0001f20`, `0xd0001f52` | **Torque Trio:** internal torque limit/status, **`0x0CD` Actual Torque** (`0.2 Nm/LSB +2000`), **`0x0AA` Requested Torque** (`0.2 Nm/LSB +2000`) | `[C]` |
| **`0xDDFC`** | `u16` @ `0xd0001f12` | **`0x29B` bits 16–27 (12-bit Derating / Status Bitfield)** | `[C]` |
| **`0xDDFE`** | `u8` @ `0xd000407a` | **`0x29D` bits 8–11 (Live 4-bit Inverter Operating State)** | `[C]` |
| **`0xDE72`** | `2 × u16` @ `0xd0001f24/1f22` (`a0-0x4c30/4b2e`) | **2 × 16-bit Internal Sensor / Monitor Values** | `[C]` |
| **`0x100A`** | `u8` @ `0xd0000076` | **ECU Operating / Diagnostic / Sleep State** | `[C]` |
| **`0xF186`** | standard | **Active Diagnostic Session** | `[C]` |
| **`0xF18B`** | 3 bytes @ `0x80010000` | **ECU Manufacturing Date** | `[C]` |
| **`0xF18C`** | 10 bytes @ `0x80010003` | **ECU Serial Number** | `[C]` |
| **`0xF190`** | standard | **VIN** | `[C]` |
| **`0xF150`** | `0x800279A4` | **HW / SGBD Identification** | `[C]` |

*(Additional DIDs present in table: `0x1000`, `0x100E`, `0x1700`, `0x1701`, `0x1704`, `0x1721`, `0x1723`, `0x1724`, `0x2000..0x2014`, `0x2501..0x2504`, `0x2508`, `0x2541`, `0x403C`, `0x4047`, `0xDE2A`, `0xDE2E`, `0xDDF0`, `0xF101..0xF140`, `0xFD00`.)*

---

## 7. Updated Minimal Bench-Test Bring-Up Checklist `[C]`

1. **Power & Wiring:** Supply **12.0–14.4 V** to KL30B (+ discrete wake-up/KL15 pin if wired separately); connect REx motor resolver (or sin/cos simulator); HVIL is pass-through only (not checked by REME).
2. **Minimal Required CAN TX to REME:**
   - **`0x12F`** every **100 ms** (valid CRC DID `0x13` + alive `0..14`): **byte 2 low nibble = `0xA`** (e.g. `0x8A`, KL15 ON) so `a0-0x3dda = 1`.
   - **`0x1FA`** every **100–500 ms**: **byte 1 bits 4–5 = `2`** (e.g. `41 65 00 00 00 00 00 00`, HV contactors closed) so `a0-0x3d68 = 2`.
   - **`0x0AA`** every **10 ms**:
     - Idle/Standby: mode nibble = `0`, torque raw = `2000` (`0x7D0` = 0.0 Nm), byte 0 = `0x00` (0 Nm), byte 1 = `0xFC` (0 Nm).
     - Active Torque: mode nibble = `5`; **open byte 0** (`0.5 Nm/LSB`, e.g. `0x14` = `+10.0 Nm`) for motoring OR **open byte 1** (`(raw - 252) * 0.5 Nm`, e.g. `0xE8` = `-10.0 Nm`, `0x88` = `-58.0 Nm`) for generating; command small torque on bits 48–59 (`raw = 2000 + Nm / 0.2`).
3. **HV DC-Link:** Apply **>= 180.0 V** (stays enabled down to `165.0 V`; full torque up to `400 V` gen / `420 V` motor).
4. **Monitor Live State & Telemetry:**
   - Watch **`0x29D` bits 8–11** transition `0xD` (Off/Init) -> `0x0` (Ready) -> `0x5` (Active Torque).
   - Watch **`0x29C` bits 0–11** (HV V, `1 V/LSB`), **`0x29D` bits 12–23** (HV `I_dc`, `0.2 A/LSB +2048`), **`0x0A8` bits 40–51** (HV Power, `0.1 kW/LSB +1000`), **`0x0CD` bits 16–27** (Actual Torque, `0.2 Nm/LSB +2000`), **`0x29D` byte 0/3** (Stator / IGBT `Tj1` °C + 48).
   - If the inverter stays in `0xD`, poll UDS **`0x19 02 FF`** (ReadDTCInformation) and **`0x22 DDFE` / `DDF1` / `DDFC`** on `0x6F1` / `0x60A` to see the exact inhibit DTC.

---

## 8. Remaining Open Items `[X]`
- Exact physical LV multipole connector pin numbers for KL30B, wake-up, and ACSM crash inputs (hardware schematic/pinout not in firmware).
- Exact bit-level definition of the individual fault/status bits inside `0x29B` bitfields (`a0-0x4ba8`, `a0-0x4ba6`, `a0-0x4ba2`) — all `0` in normal operation.
