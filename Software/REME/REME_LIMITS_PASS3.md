# BMW i3 (I01) REx REME — Pass 3 Limits, Protections, Resolver, RX Timeouts & TX Status

**Target:** BMW i3 REx REME (Bosch/Continental TriCore `SAK-TC1797`, `pst.bin` @ `0x80020000`, `dst.bin` @ `0x801C0000–0x801FFFFF`, `a0 = 0xD0008200`, `a1 = 0x8002E6CC`, `a9 = 0x80094AC0`).  
**Scope:** Purely functional inverter/calibration reverse engineering building directly on `REME_BENCH_CAN_SPEC.md` (Pass 1) and `REME_LIMITS_AND_SENSORS.md` (Pass 2).  
**Evidence tags:** `[C]` Confirmed directly in firmware/cal/logs · `[I]` Inferred with strong evidence · `[H]` Hypothesis · `[X]` Unverified / open.

---

## 0. Quick Answers to the 4 Bench-Script / Car-Log Verification Questions

1. **Why does `0x29D` byte 0 transition `0x30 -> 0x37` in the charge log while `0x0AA` byte 1 stays `0xFC` and `0x12F` terminal nibble stays `1`? `[C]`**
   - **`0x29D` byte 0 is NOT a mode/status byte — it is the Stator / Machine Temperature in `°C + 48`** (`raw = (value >> 6) + 0x30`, clamped `-48..+204 °C`, packed from `a0-0x3d7e` <- `0xd000a088` <- `0x80091528` <- `a0-0x250c` <- `a0-0x2492`, fed by stator NTC `a0-0x4d04`).
   - `0x30` = 48 = **`0 °C`** (the startup/uninitialized output of the thermal estimator before it updates).
   - `0x37` = 55 = **`+7 °C`** (actual cold-ambient stator temperature during that capture, matching the `8–11 °C` IGBT temperature on byte 3).
   - It changed independently of `0x0AA` torque enable simply when the thermal estimator updated from `0 °C` to the live `+7 °C` stator NTC reading. *(This corrects the Pass 1/2 `[I]` label on `0x29D` byte 0.)*

2. **`0x0AA` mode nibble (`bits 20–23`): Pass 1 (`1..0xC`) vs Pass 2 (`0` and `5`) `[C]`**
   - **No conflict — it is a two-stage mapping:**
     - **Stage 1 (`FUN_80058b84`):** Indexes raw CAN nibble `a0-0x3d69` (`0..15`) into calibration table `a9+0x11c8` (`0x801CA524`):  
       `[0, -1, -1, -1, -1, 4, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1]`.  
       **Only raw CAN values `0` and `5` are valid** in this i3 REME calibration. Any other nibble (`1..4, 6..15`) returns `-1`, logs a fault via `FUN_80068f96`, and forces internal mode `a0-0x3d88 = 0`.
     - **Stage 2 (`0x8004cf7a`):** Switches internal `a0-0x3d88` through the generic 12-entry jump table at `0x8002F77C` (`1..12`):
       - Raw CAN `0` -> `a0-0x3d88 = 0` -> `0x8004cfde`: state-machine request `req = 3` (Standby / Freewheel), `enable = 0`.
       - Raw CAN `5` -> `a0-0x3d88 = 4` -> `0x8004cfa8`: state-machine request **`req = 6` (Active Torque Control)**, **`enable = 1`**.
   - **Bench rule:** Send **`0`** for standby and **`5`** for active torque control (never any other nibble).

3. **`0x29D` byte 3 (`bits 24–31`, `raw - 48` °C) — exact sensor source `[C]`**
   - Packed from `a0-0x3d7f` <- `(a0-0x1816 >> 6) + 0x30`, where `0x80045870..0x8004587a` copies **`a0-0x4dfc`** directly into `a0-0x1816`.
   - **`a0-0x4dfc` is IGBT Power-Module Junction Temperature 1 (`Tj1`, from the isolated serial/DMA IGBT sensor)**, NOT the stator NTC.
   - Summary of `0x29D` temperatures: **Byte 0 = Stator/Machine temp (`°C + 48`)**, **Byte 3 = IGBT `Tj1` (`°C + 48`)** `[C]`.

4. **`0x12F` byte 5 (`0x31` vs `0x35`) and `0x1A1` byte 1 high nibble (`0xC`) `[C]`**
   - Direct inspection of the COM PDU signal descriptor tables in `pst.bin` (`sigs2.txt`):
     - **`0x12F` (PDU 27, 5 signals):** `sig 0` bits 0–7 (CRC DID `0x13`), `sig 1` bits 8–11 (Alive), `sig 2` bits 16–19 (byte 2 low nibble), `sig 3` bits 32–35 (byte 4 low nibble), `sig 4` **bits 40–41 ONLY** (byte 5 bits 0–1). **Bit 42 (byte 5 bit 2, the only bit differing between `0x31` and `0x35`) is NOT unpacked by the REME.**
     - **`0x1A1` (PDU 24, 4 signals):** `sig 0` bits 0–7 (CRC DID `0x0C`), `sig 1` bits 8–11 (Alive), `sig 2` bits 16–31 (u16), `sig 3` bits 32–35 (byte 4 low nibble). **Bits 12–15 (byte 1 high nibble, `0xC`) are NOT unpacked by the REME.**
   - Neither bit affects REME logic (they only enter the byte-0 CRC calculation).

---

## 1. HV DC-Link & 12 V (KL30B) Trip Points

### 1.1 12 V (KL30B) Redundant ADC Channels — Exact Volts `[C]`
In `0x8005ca70`, the selected 12 V RAM variable `a0-0x4d46` (from `a0-0x4cfa` / `a0-0x4cfc` in `0x80052e80`) is scaled by `val * 10 >> 9` (`val * 10 / 512`) into a `u8` in `0.1 V/bit` (saturated at `25.5 V` for `0x32FF = 13055`). Therefore **`a0-0x4cfa` and `a0-0x4cfc` are in Q9 volts (`1/512 V` per LSB)** `[C]`.

| Channel / Monitor | RAM / Cal Ref | Raw (Q9 V) | Exact Voltage | Function / Role |
|---|---|---:|---:|---|
| Main KL30B (`a0-0x4cfa`, ADC0+0x188) plausibility | `a9+0xa14` / `a9+0xa10` | `1024` / `14336` | **2.00 V – 28.00 V** | ADC out-of-range check (FS = 14542 = 28.40 V) `[C]` |
| KL30B Overvoltage Monitor 1 (`0x800541aa`) | `a9+0x9f0` / `a9+0x9f4` | `8755` / `8858` | **17.10 V** (clear) / **17.30 V** (trip) | High OV fault with 0.20 V hysteresis `[C]` |
| KL30B Overvoltage Monitor 2 (`0x800541ca`) | `a9+0x9e8` / `a9+0x9ec` | `7680` / `7936` | **15.00 V** (clear) / **15.50 V** (trip) | Soft OV warning/inhibit with 0.50 V hysteresis `[C]` |
| KL30B Low-voltage gate (`0x80056492`) | `a9+0x6b8` | `4946` | **9.66 V** | Minimum `4cfa` threshold in `0x80056492` `[C]` |
| Secondary KL30B (`a0-0x4cfc`, ADC1+0x190) UV 1 (`0x8005420a`) | `a9+0xa00` / `a9+0xa04` | `4045` / `4291` | **7.90 V** (trip) / **8.38 V** (clear) | UV fault with 0.48 V hysteresis (FS = 5224 = 10.20 V) `[C]` |
| Secondary KL30B (`a0-0x4cfc`) UV 2 (`0x800541ea`) | `a9+0x9f8` / `a9+0x9fc` | `4000` / `4096` | **7.81 V** (trip) / **8.00 V** (clear) | Deep UV fault with 0.19 V hysteresis `[C]` |
| Redundant 12 V cross-check (`0x8004e532`, `0x8005422a`) | `a9+0xb94` / `a9+0xb90` | `6032` / `5069` | **`4cfa > 11.78 V` & `4cfc < 9.90 V`** | Dual-divider plausibility fault `[C]` |
| Internal 5 V rails (`a0-0x4cf2`, `a0-0x4cf4`) | ADC0/1+0x184 | `2429–2699`, `2427–2693` | **4.74–5.27 V** / **4.74–5.26 V** | Internal 5 V ±5% supply monitors `[C values, I rail]` |
| Gate-drive rail (`a0-0x4cf6`, ADC2+0x188) | — | `12960–18224` | **12.66–17.80 V** (if Q10) | Likely 15 V gate-drive supply `[H]` |

**Bench takeaway:** Hold KL30B cleanly at **12.0–14.4 V** (well inside the 9.66–15.00 V fault-free band).

### 1.2 HV DC-Link Thresholds & Derating — Exact Volts `[C]`
The HV DC-link measurement `a0-0x4cf8` (isolated SPI/DMA ADC `[a0-0x4392+6] << 4`, descriptor `0x8002BB34`) flows to `a0-0x4d44` -> `a0-0x17de` and filtered `a0-0x4d9c` -> `a0-0x1834` / `a0-0x1836`. Scaling is **Q5 volts (`1/32 V` per LSB)** `[C]` (verified against `0x0A8` bits 56–63 = `17de >> 6` = `2 V/bit`, `0x29C` bits 0–11 = `1 V/bit`, and discharge check `1344 / 32 = 42.0 V`).

| HV DC-Link Function | Routine / Cal Ref | Raw (Q5 V) | Exact Voltage | Behavior |
|---|---|---:|---:|---|
| ADC plausibility ceiling | `a9+0xa18` | `14301` | **446.9 V** | Raw `a0-0x4cf8` upper plausibility limit `[C]` |
| Active-discharge "safe/done" | `a9+0x5ec` | `1344` | **42.0 V** | Discharge complete below 42.0 V `[C]` |
| State-machine low-voltage checks | `a9+0xefc` / `a9+0xf00` | `640` / `1280` | **20.0 V** / **40.0 V** | Checked against `|a0-0x17de|` in `0x8004d2d4` `[C]` |
| **HV Present / Minimum Enable Window** | `0x80051eb0` (`a9+0xbb8` / `a9+0xbb0`) | `5760` / `5280` | **180.0 V** (ON) / **165.0 V** (OFF) | Sets HV-OK flag `a0-0x3dee` (`[a2]#0x10` in state machine) with 15 V hysteresis `[C]` |
| **OV Derating — Generating (Regen / Neg Torque)** | `0x8004aeb2` (`a9+0x1130`, 6 pts) | `12800 -> 13600 -> 13760 -> 13792` | **400.0 V (100%) -> 425.0 V (44.4%) -> 430.0 V (2.2%) -> 431.0 V (0%)** | Prevents bus overvoltage during generation `[C]` |
| **OV Derating — Motoring (Pos Torque)** | `0x8004af70` (`a9+0x1134`, 6 pts) | `13440 -> 14240 -> 14400 -> 14432` | **420.0 V (100%) -> 445.0 V (44.4%) -> 450.0 V (2.2%) -> 451.0 V (0%)** | Soft zero-torque ceiling at 451.0 V `[C]` |

**Bench takeaway:** HV DC-link must be **>= 180.0 V** to satisfy the HV-OK flag `a0-0x3dee` (drops out at **<= 165.0 V**), and keep it **<= 400 V** for full generating capability (**<= 420 V** for full motoring).

---

## 2. Thermal Derating, Overspeed & Torque/Current Ceilings

All 1D derating curves in the entire `a9` calibration table (`0x0000..0x1800`) were scanned and decoded. They execute via `FUN_8004e38c` / `FUN_8004e3ba` returning a Q11 scaling factor (`2048 = 100%`, `0 = 0%`) `[C]`. Temperatures use **Q6 °C (`1/64 °C` per LSB)** `[C]`.

| Protection / Limiter | Routine & Input RAM | Cal Table | Start (100%) | End (0% Torque) | Notes |
|---|---|---|---:|---:|---|
| **IGBT Junction Temp (`Tj`)** | `0x8004aa36`, `max(4dfc, 4dfe)` | `a9+0x1170` / `0x1174` | **135.0 °C** (`8640`) | **145.0 °C** (`9280`) | Linear derate, identical for motoring & generating `[C]` |
| **IGBT ΔT (`Tj − T_baseplate`)** | `0x8004aa36`, `a9+0x1154 = 4800` (75 °C) | Feeds same `1170/1174` curve | **60.0 °C ΔT** | **70.0 °C ΔT** | Uses `max(Tj, ΔT + 75 °C)` into 135→145 °C curve `[C]` |
| **Power-Module Baseplate / Coolant Temp** | `0x8004ad10`, `a0-0x4e00` | `a9+0x11b8` / `0x11bc` | **90.0 °C** (`5760`) | **100.0 °C** (`6400`) | Linear derate, identical for motoring & generating `[C]` |
| **Overspeed Torque Derating** | `0x8004980c`, `a0-0x4dae` | `a9+0x118c / 1190 / 1194 / 1198` | **±7000 rpm** | **±7200 rpm** | Symmetric forward & reverse speed ceiling `[C]` |
| **Stator Temp Sensor (`a0-0x4d04`)** | `0x80053106` / `0x800923ba` | `a9+0x9dc` / `0x9e0`, clamp `-100..+400 °C` | — | — | Sensor plausibility/filtering in `0x80053106`; no separate `2048->0` 1D stator curve in `a9` `[C]`; feeds machine thermal model `a0-0x2492` & `0x29D` byte 0 `[C]`. |

### Torque / Current Base Ceilings (`0x8004bfe0` & `a9+0x1138..0x11b4`) `[C]`
- **Channel 1 base ceiling (`a9+0x5c8`):** **`±2813`** with degraded fault-mode steps `±1407` (50%), `±923` (33%), `±703` (25%) `[C]`.
- **Channel 2 / derating-engine base ceiling (`a9+0x5e0`, `a9+0x1138/1140/1164/116c/1178/1180/11ac/11b4`):** **`±1360`** with degraded step `±680` (50%) `[C]`.
- Physical scaling of `1360` / `2813`: `1360` matches `136.0 Nm` at `0.1 Nm/LSB` or `85 Nm` at `1/16 Nm/LSB` (BMW i3 REx generator is ~25–28 kW / ~55–65 Nm continuous, ~85 Nm peak; `2813` at `0.1 A/LSB` = `281.3 A_pk` phase current) `[H]` — exact unit conversion inside the FOC inner loop (`0x80022xxx..0x80025xxx`) was not fully traced in Pass 3 `[X]`.

---

## 3. Resolver / Rotor-Position Sensor & Speed Thresholds

- **Speed pipeline `[C]`:** Raw angle/velocity increment `a0-0x2484` (written in the fast motor-control ISR `0x800240e0` / `0x8002534c`) is scaled in `0x800924b0` (`* 96 >> 5 = * 3`, clamped to `±20000`, then 5-sample moving average in `a0-0x2480` -> `0xd000a098` -> `>> 1` in `0x80051ee4` -> mechanical speed `a0-0x4dae` in **1 rpm/LSB**, max `±10000 rpm`).
- **Electrical frequency conversion & pole pairs `[C math, I pole pairs]`:**
  - In `0x80051f2a`, mechanical speed `d15` (rpm) is multiplied by `a9+0xb1c = 1365` and shifted `>> 11` (`1365 / 2048 = 0.6665 = 2/3`), then multiplied by `a9+0xb14 = 5147` (`5147 / 2048 = 2.5132 = 0.4 * 2π`).
  - `f_elec = p * rpm / 60`. For **4 pole pairs (8-pole machine)**, `10 * f_elec = 40/60 * rpm = 2/3 * rpm = 0.6667 * rpm` (exact match to `1365 / 2048`) and `(10 * f_elec) * (0.4 * 2π) = 4 * ω_elec`. This strongly indicates **4 motor pole pairs (8 poles)** `[I]`.
- **State-machine speed interlocks (`0x8004d22a`, `0x8004d2d4`) `[C]`:**
  - Standstill / low-speed window (`a9+0xec4` / `0xec8`): **0 – 200 rpm**.
  - High-speed active-short-circuit / freewheel transition thresholds: **5600 / 6000 rpm** (`a9+0xed4` / `0xee0`, when `[a2]#0x12 == 0`) and **3500 / 4000 rpm** (`a9+0xed8` / `0xee4`, when `[a2]#0x12 != 0`).
- **Fault aggregation & gate-drive inhibit `[C]`:**
  - Hardware/sensor faults aggregate into `a0-0x3dda`, which feeds `[a2]#0x17` into `0x8004d3b8` -> `[a2]#0x27` (parameter 16 of `FUN_8004c836`). When `[a2]#0x27 != 0` (or `a0-0x3dda == 0` fault), `FUN_8004c836` inhibits active PWM and forces standby/fault transition `[C]`.
  - Exact resolver excitation/LOS/DOS hardware register bit-level decode in the `0x80024xxx` ISR remains `[X]`.

---

## 4. RX Timeouts & Minimal Required CAN Frames for Bench Enable

### 4.1 RX Timeout Mechanism & Timing `[C]`
- `0x80082f2e` initializes RAM pointer `a0-0x6d90` to the **`0x80028E20`** PDU timing table (20-byte entries).
- On RX reception, `FUN_80071bf8` reloads `a0-0x3966[i] = per - 1` (where `per = 1`, so counter resets to `0`).
- Periodically, `0x80071e0c` (via 4 group wrappers: `0x80071e00` PDUs `2..23` including `0x0AA`; `0x80071df2` PDUs `24..27` including `0x1A1, 0x1AC, 0x432, 0x12F`; `0x80071de4` PDUs `31..39`; `0x80071dd6` PDU `40 = 0x102`) decrements/checks the counter and calls `0x80071c7a`.
- `0x80071c7a` increments `a0-0x3966[i]` until it reaches table byte **`b2`** (offset `+8`), at which point it sets the RX timeout flag `a0-0x39bc[i] = 1` and reports elapsed wall-clock time to the DEM debouncer `0x800695c6` using **TC1797 STM0 (`0xF0000210`) divided by 90** (`90 MHz -> 1 µs/tick`) `[C]`.
- Because `0x80071e00` is called from the main **10 ms** cyclic task (`0x80045640 / 0x80046132 / 0x80046b5e`), `b2` represents the missed-cycle count at that PDU's monitoring rate (e.g., `0x0AA` `b2 = 1` -> fast 10–50 ms timeout; `0x12F` `b2 = 5` -> ~500 ms at 100 ms nominal cycle) `[I]`.

### 4.2 State-Machine Preconditions (`0x8004ce76` -> `FUN_8004c836`) — Minimal Bench CAN Set `[C]`
Tracing every input loaded into the state-machine precondition struct `a0-0x1aae` (`0x8004ce76..0x8004d4de`):
- **`a0-0x3d88` (Mode request -> `[a2]#0x2e`, `[a2]#0xb`):** Driven ONLY by **`0x0AA`** (`bits 20–23 = 0` standby / `5` active torque, plus `0x0AA` torque setpoint & valid alive/timeout via `FUN_8005ba98`) `[C]`.
- **`a0-0x3d68` (`== 2` -> `[a2]#0x11`):** Driven by `a0-0x3d76` via lookup `a9+0x2a0` (`0x8005b988`) — **`0x12F` terminal status** (KL15/driving state; must map to `2`) `[C]`.
- **`a0-0x3dee` (`[a2]#0x10`):** Internal **HV DC-link OK** flag (`>= 180.0 V` ON / `<= 165.0 V` OFF) `[C]`.
- **`a0-0x3d59` (`[a2]#0x2f`):** Internal flag from `0xd000a072` (`0x8005bf72`, inverted to `0` or `2`) `[C]`.
- **`a0-0x3dda` (`[a2]#0x17`):** Internal hardware/sensor fault aggregator (KL30B, 5 V rails, temp sensors, resolver, HV plausibility) `[C]`.

**Minimal Bench CAN Set:**
- **Required for enable:** **`0x0AA`** (10 ms — mode nibble `0` -> `5`, torque command, byte 1) and **`0x12F`** (100 ms — valid CRC DID `0x13`, alive, terminal nibbles bytes 2 & 4) `[C]`.
- **Recommended to keep bus clean / avoid secondary DTCs:** `0x1A1` (20 ms, CRC DID `0x0C`) and `0x1AC` (100 ms, CRC) if vehicle-speed / drive-readiness monitors are active `[I]`.

---

## 5. TX Status & Fault Signal Map

| CAN ID | Bit Range | RAM Source | Exact Encoding / Meaning | Evidence |
|---|---|---|---|---|
| **`0x29D`** | **bits 0–7 (byte 0)** | `a0-0x3d7e` <- `0xd000a088` (`a0-0x250c`) | **Stator / Machine Temperature:** `raw = (T_Q6 >> 6) + 0x30` (`°C + 48`, `0x30 = 0 °C`, `0x37 = +7 °C`) | `[C]` |
| **`0x29D`** | **bits 24–31 (byte 3)** | `a0-0x3d7f` <- `a0-0x1816` <- `a0-0x4dfc` | **IGBT Power-Module `Tj1` Temperature:** `raw = (T_Q6 >> 6) + 0x30` (`°C + 48`, `0x38..0x3B = 8..11 °C`) | `[C]` |
| **`0x29D`** | **bits 48–51 (byte 6 lo)** | `a0-0x3d7c` (`0x80059640`) | **Status/availability nibble:** `0` = OK, `1` = fault (`calla 0x360e == 0`), `2` = `0x8005e24c() == 0` | `[C]` |
| **`0x29D`** | bits 52–55 / 56–63 | COM ALV / CRC | Alive `0..14` / CRC-8 (DID `0x8F`) | `[C]` |
| **`0x29C`** | **bits 0–11** | `a0-0x4b90` <- `a0-0x17de` | **HV DC-Link Voltage** (`1 V/LSB`, `0xFFF`/`0xFFE`/`0xFFD` = fault/invalid sentinels) | `[C]` |
| **`0x29C`** | bits 12–23 / 24–35 | `a0-0x4b8e` (`188e`) / `a0-0x4b9e` (`187e`) | 12-bit power/current capability telemetry (`0xFFF/E/D` = fault sentinels) | `[C sentinel, I role]` |
| **`0x29B`** | **bits 28–39** | `a0-0x4b98` <- `0xd000a082 * 0.1` (`0x8005999c`) | 12-bit positive-clamped telemetry (`0xFFF/E/D` = fault sentinels; log = `1333`) | `[C]` |
| **`0x29B`** | **bits 48–63** | `a0-0x4b94` <- `a0-0x185e` (`0x80059954`) | 16-bit signed telemetry (`-2`/`-3` = fault/invalid sentinels) | `[C]` |
| **`0x0A8`** | **bits 40–51** | `a0-0x4b9c` <- `a0-0x1852` (`0x80059c6a`) | 12-bit signed-offset `+1000` (`0x3E8`, clamped `0..2000`, `0xFFF/E/D` = fault sentinels) | `[C]` |
| **`0x0A8`** | **bits 52–55** | `a0-0x3d82` <- `0xd000a090` (`0x80059caa`) | **4-bit Inverter Operating State / Status** (`0xF/E/D` = fault/invalid sentinels) | `[C]` |
| **`0x0A8`** | **bits 56–63** | `a0-0x3d7d` <- `a0-0x17de >> 6` | **HV DC-Link Voltage** (`2 V/LSB`, log `195 = 390 V`) | `[C]` |
| **`0x0CD`** | **bits 16–27** | `a0-0x4b8a` (`0x80059a00`) | 12-bit signed-offset `+2000` (`0x7D0`, `raw = val * 5 / 16 + 0x7D0`, `0xFFF/E/D` = fault sentinels) | `[C]` |
| **`0x3C4`** | **bits 0–3 / 4–63** | PDU 42 TX (`sigs2.txt`) | 4-bit Alive + **ten 6-bit u8 diagnostic/status fields** (`d00040b5, 40b4, 40ac..40b3`) | `[C layout, I diag]` |
