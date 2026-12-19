# BMW i3 (I01) Range Extender DME (RDME-01) — Limits, Interlocks & Bench Sensors

**Sources:** Application `swfl_00001606.249_040_001` (`0x60000–0x1FFFDF`, `r13 = 0x40009100`) + ECE calibration `swfl_00001623.249_040_002` (`0x40000–0x5535B`, `r2 = 0x80008248` -> cal offset `0x8248`), cross-checked against live i3 CAN logs (`ptcan_startup.csv`, `ptcan2_startup.csv`, `ptcan_startcharge.csv`).

**Evidence Labels:** `[C]` confirmed from code/cal/log; `[I]` inferred; `[H]` hypothesis; `[X]` external/open.

---

## 1. Engine-Start, Fuel Injection & Ignition Enable Chain (Safety Gate Verification) `[C]`

Tracing the complete software enable chain from CAN/GPIO inputs to the 2-cylinder fuel-cut mask and hardware actuator enable **confirms zero hidden immobiliser, EWS/ISN, or non-CAN authentication locks**:

1. **KL15 / Ignition Gate (`0xb8ef8` -> `0xb98a0`):**
   - Reads CAN `0x12F` `ST_CON_VEH` (`0xd0c8c` -> `r13[-0x8c2]`: `0..9` = OFF, `10..13` = ON, `14..15` = SNA) and discrete **15WUP** GPIO (`0x848e4` reads MPC5xxx SIU GPDI `0xC3F9088B` -> `r13[0xe14]`).
   - Sets `r13[0x875] = 1` when `0x12F` reports ON, **or** when `0x12F` is SNA/timed-out AND discrete `15WUP` is high AND 12 V battery voltage `r13[-0x382e] >= 256` (`~5.5 V`).
   - `0xb98a0` copies `r13[0x875]` -> `r13[0x8a6]` (system run flag), gated **only** by `r13[0x446] == 0` (`r13[0x446]` is only set in `0xa8810` during bootloader reset `FUN_001fde5e`).
2. **Engine Mode & FiM Permission Gate (`0xb8cb8`):**
   - Reads `0x2E3` `EngineModeReq` (`r13[-0x8cf]`; cal override `r2-0x548e = 0` disabled).
   - Queries 4 standard AUTOSAR FiM function permissions via `FUN_0007efac` -> `FUN_0011d61c` (`!(r13[-0x189e + fid] & 0x80)`):
     - `0x11B`: master start/run permission (required for states 1–5)
     - `0x11A`: fault-shutdown inhibit (if `0`, forces `TX 0x0A9` state = `5` Fault Shutdown)
     - `0x156`: crank/run permission (required for states `2` Start and `3` Run)
     - `0x155`: standby permission (required for state `1` Standby)
   - When `mode == 2` (Start) or `3` (Run) and `FiM(0x11B) & FiM(0x11A) & FiM(0x156)`:
     - Sets `r13[-0x1296] = 0x00` (fuel/ign enable; otherwise `0xFF`) -> `0xb3fa8` copies to `r13[-0x20d4]` and sets `r13[0x606] = 1`.
     - Clears `r13[0x9c4] = 0` (engine stop request OFF) -> `0xb8ef8` calls `0x122f54(1)` -> `0x847f8()` (asserts hardware actuator/power-stage enable bit `r13[-0x60a4] |= 0x8000`).
3. **2-Cylinder Fuel-Injection Cut-Off Mask (`0x9e388`):**
   - `r13[-0x14cf] = r13[-0x20d4] | r13[-0x14e4] | r13[-0x1285] | (KL15==0 ? 3 : 0) | (safety_cut ? 3 : 0)`
   - Bit 0 = Cylinder 1 cut, Bit 1 = Cylinder 2 cut; `0x00` = both cylinders firing.
   - `r13[-0x14e4]` (`0xf9e54`) cuts individual cylinders when DEM/misfire/injector fault status `FUN_0007cf28` is active on either cylinder.
   - `safety_cut` = `r13[0x9cc] || cRam40016e2c || cRam40017b25` (watchdog/monitoring/crash shutdown).
   - Separately, `0xba5a8` drives hardware cutoff output `FUN_00076554(1, ..., 3)` whenever `r13[0x9c4] == 1` (engine stop) or safety flags assert.

---

## 2. Operating Limits & Calibration Thresholds (`swfl_00001623.249_040_002`) `[C/I]`

### 2.1 12 V Supply (KL30 / KL15)
- **Internal scaling `[C]`:** `r13[-0x192a]` is **`0.1 V/LSB`**, confirmed from the 5-point Vbat lookup axis at `cal+0x2725` (`0x80002725`): `[60, 89, 108, 138, 158]` = **6.0 V, 8.9 V, 10.8 V, 13.8 V, 15.8 V**. High-res Vbat `r13[-0x382e]` uses ~`46.5 counts/V` `[I]`.
- **Undervoltage operating threshold (`0xba85c`) `[C]`:** `cal[r2-0x5914] = 88` (**8.8 V**), `cal[r2-0x5912] = 410` (**~8.8 V**, selected via `cal[r2-0x58e5] = 1`). Below 8.8 V sets `r13[0x9e0] = 1`.
- **KL15 hardware-fallback threshold (`0xb8ef8`) `[C]`:** `cal[r2-0x5ee4] = 256` (**~5.5 V**) with 15WUP debounce `75` ticks (`cal[r2-0x5ee5]`) and CAN KL15 debounce `50` ticks (`cal[r2-0x5ee6]`).
- **Bench recommendation:** Supply a clean, stiff **12.5–13.8 V** (10 A+ capable if driving fuel pump/coils/injectors).

### 2.2 Engine Speed (RPM) Limits
- **Internal scaling `[C]`:** `r13[-0x4204]` = **`1 rpm/LSB`** (0..8160 rpm; exposed on UDS DID `0x4807` and transmitted on `0x0A9` as `2.5 rpm/bit, -1000 rpm`).
- **Confirmed calibration thresholds in `swfl_00001623` `[C]`:**
  - **Engine-stopped threshold (`0xb42e0`):** `cal+0x13E2` (`r2-0x6E66`) = **50 rpm** (and REME `0x100` speed `<= 5 rpm`).
  - **Crash / stall RPM threshold (`0xe8448`):** `cal+0x2C7E` (`r2-0x55CA`) = **700 rpm** (hysteresis **900 rpm** at `r2-0x55CC`).
  - **Idle / low-speed bands:** **800 rpm** (`r2-0x6E60`), **1500 rpm** (`r2-0x70E2`, max RPM for direct `0x2E3` setpoint entry in `0xb22e8`), **2400 rpm** (`r2-0x6E6A`, nominal REx low-generation speed `[I]`).
  - **High-speed / overspeed limits:** **4500 rpm** (`r2-0x6F1E`, nominal max REx operating speed ~4300–4500 rpm `[I/X]`), **5120 rpm** (`r2-0x6E78`), **5500 rpm** (`r2-0x6FA4`), **7000 rpm / 8000 rpm** (`r2-0x64D0` / `r2-0x64E2` / `r2-0x64E4` hard overspeed window).
  - **Setpoint range (`0x2E3` B3):** `0..8160 rpm` in `40 rpm/bit` steps (raw `0..204`).

### 2.3 Temperatures (Coolant, Oil/Engine, Ambient)
- **Internal coolant temperature scaling `[C]`:** `r13[-0x20d2]` is **`0.75 °C/bit`, offset `-48 °C`** (packed to `0x2C0` B6 as `*3/4` -> **`1 °C/bit, -48 °C`**; verified against `ptcan2_startup.csv` `0x36` = +6 °C vs `0x2CA` ambient +7.0 °C).
- **Startup / operating coolant window (`0xa4128`) `[C]`:**
  - Low threshold `cal[r2-0x59D4] = 24` -> `24 * 0.75 - 48` = **-30.0 °C**.
  - High threshold `cal[r2-0x59D3] = 204` -> `204 * 0.75 - 48` = **+105.0 °C**.
- **Ambient temperature (`0x2CA`):** `0.5 °C/bit, -40 °C` (SNA `>=0xFB`).

### 2.4 Crash & Emergency Interlocks
- **CAN Crash Signal (`0x19B` on PT-CAN, 200 ms, CRC DID `0xFB`) `[C]`:**
  - `0xd0cb8` sets `r13[-0x8c5] = (B3[0:3] == 0x0A)`.
  - In `0xe8448`, when `r13[-0x8c5] == 1` and KL15 is active (`r13[0x8a6] == 1`), RDME forces emergency state `5` (fuel/ignition cut).
  - Normal value in live logs: `0x5` (`B3 = 0x55`). **Must NOT be `0xA` on bench.**
- **Discrete Crash Line `[X]`:** BMW i3 ACSM also wires a hardware crash/wake line to REx modules; verify connector pinout before bench powering if an open/shorted crash pin sets a fault.

---

## 3. Wake / KL15 & Bench Hardware Expectations

| Subsystem / Sensor | Bench Requirement | Evidence / Behaviour |
|---|---|---|
| **KL30 + GND** | **Required** (12.5–13.8 V) | Undervoltage threshold 8.8 V (`0xba85c`) `[C]`. |
| **KL15 / 15WUP** | **Wire discrete `15WUP` (+12 V) AND send `0x12F` (`ST_CON_VEH = 0x0A`)** | `0xb8ef8` cross-checks both; mismatch sets DTC `0x10`/`0x11` though CAN `0x12F` still activates `r13[0x875]` `[C]`. |
| **PT-CAN & PT-CAN2** | **Both 500 kbit/s** | `0x12F`, `0x19B`, `0x2CA`, UDS on PT-CAN; `0x2E3`, `0x0AA`, `0x100` on PT-CAN2 `[C]`. |
| **Crank / Cam Position Sensors** | **Required for real firing** (or crank simulator on bench) | `r13[-0x4204]` RPM drives cranking detection, injection/ignition timing, and `0x0A9` speed telemetry `[C]`. |
| **Coolant Temp NTC** | **Required** (or ~2.2 kΩ resistor ≈ 20 °C) | Open/short NTC trips coolant plausibility/FiM; `0xa4128` checks -30..+105 °C window `[C]`. |
| **Electronic Throttle Body (ETB)** | **Required** for closed-loop run | Standard DME throttle actuator; open circuit will set FiM faults `[I]`. |
| **Fuel Injectors (×2) & Ignition Coils (×2)** | **Required** for real run (or dummy loads on dry bench) | `0xf9e54` checks per-cylinder fault status `FUN_0007cf28` and masks cylinders in `r13[-0x14e4]` `[C]`. |
| **Fuel Pump / Tank Pressure / Evap** | **Monitor via `0x19` DTCs on bench** | `0x2E7` (tank pressure/level) and `0x2B3`/`0x330` feed fuel/evap monitoring (`0x10b5b8`, `0xf63d0`); evaporative/tank DTCs typically do not block initial crank/run unless FiM `0x11A`/`0x11B`/`0x156` trips `[I]`. |
| **Oil Pressure Switch** | **Recommended** (simulate closed/OK when running) | Standard engine protection; check via UDS `0x19` if low-oil-pressure fault inhibits FiM `0x11A` `[I/X]`. |

---

## 4. Cross-Validation Against Live BMW i3 Logs `[C]`

All decoded frames and `bmw_i3_rdme.dbc` were validated with `cantools` (strict mode) against `ptcan_startup.csv` and `ptcan2_startup.csv`:
- **CRC-8:** 37,942 / 37,942 frames passed (0 failures) across `0x0D9`, `0x100`, `0x12F`, `0x19B`, `0x1A1`, `0x3EC`, `0x3F9`.
- **Physical sanity:** `0x0A9` decoded `EngineState = Off_Standby`, `EngineSpeed = 0.0 rpm`, `ActualTorque = 0.0 Nm`; `0x100` decoded `0 rpm`; `0x2CA` decoded `+7.0 °C`; `0x2C0` decoded `CoolantTemp = +6 °C`, `SpeedLimit = 8160 rpm`; `0x19B` decoded `No_Crash_Normal`; `0x330` decoded `110,217 km`.


---

## 7. Pass 2 Deep Audit Addenda (FiM Table, Discrete GPIOs & Fuel Pump) `[C]`

- **AUTOSAR FiM Table (`swfl_00001623` `cal+0x946A` / `0xB3AA`, 3,420 entries):**
  - `FiM 0x11A`, `0x11B`, `0x155`, `0x156` (checked in `0xb8cb8` mode state machine) and `FiM 0x122`, `0x123`, `0x168` (torque path) have **0 inhibiting DEM events** in the ECE calibration — always permitted.
  - `FiM 0x10E` / `0x10F` (safety cutoff `r13[0x9c7]` in `0xba660`) are inhibited **only** by internal ETB/torque-monitoring DEMs (`0x120–0x124, 0x17E–0x185`) — **zero CAN DEMs**.
  - `0x2E7` (pressurised fuel tank / FTIV) timeout sets `r13[0x981]` -> `0xfb998` -> `0xfb724`, which **only emits Check-Control fault `0x243` on `0x589`** and falls back to cal `0x8000` in `0x10b5b8` — **not a start/fuel blocker**.
- **Fuel Pump Relay (`0xe8448` -> MPC5xxx SIU GPDO `0xC3F9068C`, active-low):** Primes on KL15 rising edge (`RPM < 700`), runs when `RPM > 900` or cranking flag `r13[0xab1]` is set, cuts immediately on CAN crash `0x19B` (`B3[0:3] == 0xA`, latched until KL15 off) or internal safety flag `cRam40017b25`.
- **All Discrete Digital Input Pins (SIU GPDI `0xC3F908xx`):** Only 3 pins exist in the entire application: `0xC3F9088B` (KL15/`15WUP`), `0xC3F9085A` (`0xf1988` active-low debounced switch, likely oil pressure `[I]`), and `0xC3F90879` (`0xfb538` checked only while running). **No discrete crash input pin exists.**
