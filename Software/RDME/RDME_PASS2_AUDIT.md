# BMW i3 (I01) Range Extender DME (RDME-01) — Pass 2 Deep Audit

**Scope:** Exhaustive bench-readiness audit of `swfl_00001606.249_040_001` and ECE calibration `swfl_00001623.249_040_002` before handing the verified CAN spec and DBC to Sam for `/workspace/reme-bench-tool/`. Owned hardware only; strictly no `0x27`/crypto/unlock analysis.  
**Labels:** `[C]` confirmed in code/cal/log; `[I]` inferred; `[H]` hypothesis; `[X]` external/open.

---

## 1. Key New Findings & Pass 1 Corrections (Bench Gotchas)

### 1.1 GOTCHA #1 (CRITICAL): `0x0AA` Byte 3 is the Primary Engine Torque/Throttle Demand — NOT Optional! `[C]`
- **Pass 1 assumed** RDME was purely speed-controlled via `0x2E3` `SpeedSetpoint`.
- **Pass 2 proved** that `0x2E3` `SpeedSetpoint` (`0xb22e8` -> `0xb20b4`) **only runs below 1500 rpm** (`cal[r2-0x70e2] = 1500`), i.e., idle / low-speed control!
- Above idle, **`0x0AA` Byte 3** (PT-CAN2, 10 ms, no CRC) is the **live torque/throttle demand from EME to RDME**:
  - `0xd00fc`: `r13[-0x344e] = (B3 - 126) * 32` (**`1.0 Nm/bit, offset -126 Nm`**, `0x7E` = 0 Nm, SNA `>=0xFD`).
  - `0xbc888`: normalizes `(r13[-0x344e] - TorqueMin) / (TorqueMax - TorqueMin)` and maps vs RPM (`0x8001388e`) -> `r13[-0x128b]` -> `0xc1368` -> `r13[-0x4504]` (consumed by 9 main engine/throttle/fuel functions including `0xb39f4`, `0xba12c`, `0xb9f0c`).
  - **Bench impact:** If the bench script leaves `0x0AA` B3 at `0x7E` (0 Nm) or omits `0x0AA`, the engine will fire/idle under `0x2E3` mode `2/3`, **but will not make positive power**. Raise `0x0AA` B3 above `0x7E` (e.g., `0x7E + 30 = 0x9C` for +30 Nm; max ~`0xB8` = +58 Nm) to command power generation while REME holds speed.

### 1.2 GOTCHA #2 (DBC Correction): `0x2C0` TorqueMax / TorqueMin Scaling `[C]`
- Internal torque (`r13[-0x37ae]`, `r13[-0x37ac]`, `r13[-0x37b2]`, `r13[-0x344e]`) is **`1/32 Nm/LSB`** (32 counts = 1.0 Nm):
  - `0x0AA` B3 (`0xd00fc`): `(raw - 126) * 32` -> **`1.0 Nm/bit, -126 Nm`** (Pass 1 exact).
  - `0x0A9` B0..1 (`0xd04e4`): `internal * 5 / 16 + 2000` -> **`0.1 Nm/bit, -200.0 Nm`** (Pass 1 exact; log `0x776` = `-9.0 Nm` drag torque).
  - `0x2C0` B0..1 & B1..2 (`0xd01c8` / `0xd0240`): `internal / 16 + 2047` -> **`0.5 Nm/bit, -1023.5 Nm`** (**corrected from Pass 1's `(0.1, -204.7)`**). Live log `ptcan2_startup.csv` after activation: `TorqueMax = 0x879` (2169) -> **`+61.0 Nm`** (matches the 647 cc W20K06U0 55–61 Nm peak envelope!), `TorqueMin = 0x800` (2048) -> **`+0.5 Nm`**.

### 1.3 GOTCHA #3: `0x0D9` ModeNibble `== 0x0C` Zeros Out `0x0AA` Torque Demand `[C]`
- In `0xc1368`, if `0x0D9` ModeNibble (`r13[-0x8c9]`) == `0x0C`, RDME forces `r13[-0x4504] = 0`, killing `0x0AA` torque demand.
- If `0x0D9` is **omitted** on the bench, `r13[-0x8c9]` stays `0` (`!= 0x0C`), so `0x0AA` works cleanly. If `0x0D9` is sent, set ModeNibble = `0x6` (not `0xC`).

---

## 2. Exhaustive Audit of All 23 RX CAN IDs & AUTOSAR FiM Table `[C]`

Decoded the entire 3,420-entry AUTOSAR FiM table in `swfl_00001623` (`cal+0xB3AA` event index, `cal+0x946A` entries, `cal+0xB444` groups) and all 21 CAN RX fault descriptors (`0x68718`, stride `0x54`):

| Slot | CAN ID | Bus | TO/CRC/ALV DEMs | Inhibited FiM FIDs | Start/Run Blocker if Absent? |
|---|---|---|---|---|---|
| 0 | `0x2CA` | PT-CAN | `0x0EF` | `0x95`, `0x157` | **No** (ambient temp fallback) |
| 1 | `0x330` | PT-CAN | `0x0E7` | `0x29` | **No** (odometer/fuel level) |
| 2 | `0x19D` | PT-CAN | `0x0E6` | `0x2A`, `0x171–0x174` | **No** (emissions/energy counters) |
| 3 | `0x328` | PT-CAN | `0x0F0` | `0xE4–0xE6` | **No** (relative time) |
| 4 | `0x19B` | PT-CAN | `0x0E5/E3/E4` | None | **No if absent** (`r13[-0x8c5]` defaults 0), **YES if B3[0:3]==0xA** (cuts fuel pump `0xe8448`) |
| 5 | `0x12F` | PT-CAN | `0x0DF/DD/DE` | `0xFA` | **No if discrete `15WUP` is high** (`0xb8ef8` falls back to `15WUP` + Vbat > ~5.5 V); **recommended** to avoid DTC `0x10/0x11` |
| 6 | `0x2E7` | PT-CAN | `0x0EE/EC/ED` | `0x2B` (+ `r13[0x981]`) | **No** (`0x7f8f0` -> `0xfb998` -> `0xfb724` ONLY sends Check-Control `0x243` on `0x589`; `0x10b5b8` uses cal fallback `0x8000`) |
| 7 | `0x1F9` | PT-CAN | `0x0E8` | None | **No** (keep-awake OR flag) |
| 8 | `0x1A1` | PT-CAN | `0x0F3/F1/F2` | None | **No** |
| 9 | `0x3F9` | PT-CAN | `0x0E2/E0/E1` | None | **No** |
| 10 | `0x0D9` | PT-CAN | `0x0EB/E9/EA` | None | **No** (do NOT send ModeNibble=`0xC`) |
| 11 | `0x1D0` | PT-CAN2 | `0x104/102/103` | `0x14B` | **No** |
| 12 | `0x2E3` | PT-CAN2 | `0x100/FE/FF` | None | **YES — REQUIRED** (primary mode `2/3` command; without it `r13[-0x8cf]` stays `0` = Off) |
| 13 | `0x0AA` | PT-CAN2 | `0x101` | None | **REQUIRED for torque > idle** (B3 = torque demand; fallback `cal[-0x55f2]` only applies if FiM `0x168` inhibited, which has 0 inhibitors) |
| 14 | `0x3A0` | PT-CAN2 | `0x106` | None | **No** |
| 15 | `0x3D0` | PT-CAN2 | `0x0FD` | None | **No** |
| 16 | `0x3E8` | PT-CAN2 | `0x0FC` | `0x171–0x174` | **No** |
| 17 | `0x100` | PT-CAN2 | `0x0F7/F5/F6` | None | **No** (used for engine-stopped plausibility `<=5 rpm` in `0xb42e0`; REME sends natively) |
| 18 | `0x3EC` | PT-CAN2 | `0x0FA/F8/F9` | `0x171–0x174` | **No** |
| 19 | `0x112` | PT-CAN2 | `0x0FB` | `0x171–0x174` | **No** |
| 20 | `0x2B3` | PT-CAN2 | `0x105` | `0x171–0x174` | **No** |
| — | `0x380`, `0x3CD` | PT-CAN | Unmonitored | None | **No** |

- **FiM `0x11A`, `0x11B`, `0x155`, `0x156` (checked in `0xb8cb8`), plus `0x122`, `0x123`, `0x168`:** Confirmed **0 inhibiting DEM events** in `swfl_00001623` (always permitted = `1`) `[C]`.
- **FiM `0x10E` / `0x10F` (safety cutoff `r13[0x9c7]` in `0xba660` -> `0xba5a8`):** Inhibited ONLY by internal ETB/torque-monitoring DEMs `0x120–0x124, 0x17E–0x185` — **zero CAN DEMs** `[C]`.
- **Verdict:** Unlike REME (which required `0x1FA`), RDME has **NO hidden auxiliary CAN frame** that blocks start/run.

---

## 3. State Machine, Fuel Pump & Discrete Hardware Interlocks `[C]`

- **`0x2E3` State Transitions (`0xb8cb8`):** RDME does **not** require `0 -> 1 -> 2 -> 3`. Sending `EngineModeReq = 2` (Start) or `3` (Run) directly sets `TX 0x0A9` state = `2` or `3`, clears `r13[-0x1296] = 0` (enabling 2-cylinder injection/ignition), and clears `r13[0x9c4] = 0` (enabling hardware power stages). Using `1 -> 2 -> 3` is still clean practice.
- **Fuel Pump Relay (`0xe8448` -> MPC5xxx SIU GPDO `0xC3F9068C`, active-low):**
  - Primes on rising edge of KL15 while `RPM < 700`.
  - Runs continuously when `RPM > 900` or cranking flag `r13[0xab1] != 0`.
  - Cuts immediately on CAN crash `0x19B` (`B3[0:3] == 0xA`, latched until KL15 off) or internal safety flag `cRam40017b25`.
- **All Discrete Digital Input Pins (SIU GPDI `0xC3F908xx` scan across entire app):** Only **3** discrete digital input pins exist:
  1. `0xC3F9088B` (`0x848e4`): **KL15 / `15WUP`**.
  2. `0xC3F9085A` (`0x8449c` -> `0xf1988`): Active-low debounced switch (`r13[0x5a4]`, oil pressure switch `[I]`).
  3. `0xC3F90879` (`0xfb538`): Monitored only while running (`KL15 && r13[0x5b3] && RPM > cal`).
  - **No discrete crash input pin exists on RDME** `[C]` (crash cutoff is via CAN `0x19B` only).
- **Pressurised Fuel Tank / FTIV / EVAP:** `0x2E7` (tank pressure/level) timeout only raises Check-Control `0x243` on `0x589` and falls back to `0x8000` in `0x10b5b8` — **not a start-blocker** `[C]`.
