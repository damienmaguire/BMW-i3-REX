# REME 1232 8662295 — Pass 5

Labels: `[C]` confirmed in firmware/logs, `[I]` inferred, `[H]` hypothesis, `[X]` external or still open.

Addresses: `a0 = 0xD0008200`, `a1 = 0x8002E6CC`, `a9 = 0x80094AC0`. Program flash `pst.bin` at `0x80020000`, calibration `dst.bin` at `0x801C0000`.

## 1. CRASH+ / CRASH- (ISTA `A274*1B` pins 4 and 5)

Damien's diagram: pin 4 `CRASH+`, pin 5 `CRASH-`, both to ACSM `A11`. At the ACSM, `CRASH-` is tied to ground (`31`), and `CRASH+` is driven by an NPN with a pull-up `R`. So the pair is a single-ended line referenced to ground: normally pulled high, pulled low when the ACSM transistor turns on. `[X]` diagram, as reported by the parent.

### 1.1 Which MCU pin is the crash input?

**Not identified.** `[X]`

- No string `crash` / `CRASH` / `ACSM` exists in `pst.bin` or `dst.bin`.
- Firmware has no connector pin numbers.
- Several digital inputs are monitored (below). None can be tied to connector pins 4/5 from firmware alone.

### 1.2 How discrete inputs are read

Port init table at `0x80028348` (written by `0x8005FD6A`…). Inputs with **no internal pull** (`PC = 0000`): `P2.10`, `P2.13`, `P2.14`, `P2.15`, `P3.0`, `P3.1`, `P3.2`, `P3.6`, `P3.8`, `P3.9`, `P3.11`, `P3.14`, `P4.0`, `P4.2`, `P4.4`, `P4.8`, `P4.10`, `P4.13`, `P7.1`, `P8.1`, `P8.2`, `P8.3`, `P8.4`, `P9.0`, `P9.2`, `P9.3`, `P9.7`. `[C]`
An open pin therefore floats unless the board has an external resistor. `[C]` for the MCU pull setting; board resistors `[X]`.

GPTA input mux (FIFO tables, GPTA0 written from `a1-0x5A5C`, first write = FIFO position 54) routes these pins into **falling-edge capture** cells. `[C]`

| MCU pin | Capture cell | Sticky flag | Fault flag | DEM event | Fault when |
|---|---|---|---|---|---|
| P4.13 | GPTA0 GTC00, falling | SRSC1 bit 0 | `a0-0x3DBC` | 283 | flag set **or** pin low |
| P2.10 | GPTA0 GTC02, falling | SRSC1 bit 2 | `a0-0x3DC6` | 220 | flag set **or** pin low |
| P2.13 | GPTA0 GTC03, falling | SRSC1 bit 3 | `a0-0x3DC8` | 253 | flag set **or** pin low |
| P3.0 | GPTA0 GTC09, falling | SRSC1 bit 9 | `a0-0x3DBE` | 213 | flag set **or** pin low |
| P8.1 | GPTA1 GTC11, falling | GPTA1 SRSC1 bit 11 | `a0-0x3DBD` | 257 | flag set **or** pin low |
| P3.1 | level only | — | `a0-0x3DC3` | 221 | pin low |
| P3.2 | level only | — | `a0-0x3DC4` | 215 | pin low |
| P7.1 | level only | — | `a0-0x3DC9` | 210 | pin low |
| P9.0 | level only | — | `a0-0x3DCA` | 209 | pin low |
| P1.13 | level only | — | `a0-0x3DC5` | 212 | pin low |
| P8.3 | level only | — | `a0-0x3DC2` = pin level | 167 | pin low, only in states `a0-0x3D75` = 10..13 |

Sampling is `FUN_80055DEC` / `FUN_80056040`. Polarity is from the assembly, e.g. `0x80055E2A`: fault if `SRSC1` bit 2 is set, otherwise fault only if `P2.10` is **not** set. So the healthy level is **high**. `[C]`

The capture cells are continuous (one-shot bit clear), falling-edge only, and software only tests whether the sticky flag is set. No code reads a captured timestamp for these pins, and no period or duty is computed from them. `[C]`

**Consequence for a PWM heartbeat:** a repeating falling edge would keep setting the sticky flag, and the flag is treated as a fault. A normal condition that is a continuous PWM would therefore look like a fault on these inputs. Normal is a **steady high**; a fall, or a low level, is the fault. `[I]`

`FUN_80047506` re-arms the latch: if the sticky bit is already set, or `P2.13` is low, it copies the current high level of `P2.10`, `P8.1`, `P3.0`, `P4.13` into the sticky bits, then programs LTC cells. This is a latch/reset of edge faults, not a duty measurement. `[C]` code, `[I]` purpose.

### 1.3 The one timed input: P8.2

`P8.2` feeds GPTA0 **LTC10**, capture on the **rising** edge. LTC09 is a reset timer clocked from clock-bus CLK0. `FUN_800566D6` reads `LTC10` capture register `0xF0001A54`, adds 1, and classifies the interval:

| Class | Window of (capture + 1) | Meaning in the monitors |
|---|---|---|
| 0 | capture was `0xFFFF` (no capture) | not the accepted window |
| 1 | set A: 381..822, or set B: 80..182 | not the accepted window |
| 2 | set A: 137..148, or set B: 56..62 | accepted window |
| 3 | anything else | not the accepted window |

Window set is chosen once at startup by `FUN_80056C28` from ADC2 result register 5 (`0xF0101994`), which is classified as 1 (191 < value < 1970) or 2 (2201 < value < 3929). `[C]`

This is an **interval / period classification**, not a duty-cycle measurement. The duty-cycle measurement cells are left at 0 (`DCMCTR` writes in `0x80060218`… are zero) and are never read later. `[C]`

Accepted class 2, held for the debounce in `FUN_80056840` (limit `cal a9+0x6A4` = 30) sets `a0-0x3DB3` and `a0-0x3DB4`. Those are copied to `a0-0x1856` / `a0-0x1857` and become state-machine inputs `a0-0x1A9B` and `a0-0x1A9F`. `FUN_8004D3B8` sets its lockout byte if `a0-0x1A9B != 0` **and** `a0-0x1A9F == 0`, i.e. the accepted window was latched and is no longer present. `[C]` code. Whether P8.2 is the crash line is **not established**. `[H]`

Clock of CLK0 is the GPTA PLL clock, and the PLL registers are initialised to 0, so the interval cannot yet be converted to microseconds or hertz. `[X]`

### 1.4 Answers to the three crash questions

1. **Static GPIO, PWM duty, or ADC?**
   - The level-monitored inputs are static GPIO levels, several with a falling-edge latch. `[C]`
   - P8.2 is a rising-edge interval classification. `[C]`
   - ADC2 result 5 is used once to choose which interval windows apply. It is not a crash-level decoder by itself. `[C]` use, `[H]` role.
   - No duty-cycle (20 % / 80 %) decoder was found. `[C]` DCM unused.
   - Which of these, if any, is connector `CRASH+` is unknown. `[X]`

2. **Normal vs crash vs open/short?**
   - For the level/edge inputs, healthy = pin **high** and no latched falling edge. Fault = pin **low**, or a falling edge since the latch was armed. There is no separate "crash" code versus "open" code in these monitors: both a driven low and a low caused by an open line look the same. `[C]` polarity, `[I]` that open and crash are not distinguished.
   - No firmware evidence of a 50 Hz / 20 % versus 80 % coding. `[C]` absence of duty decode.
   - Diagram polarity matches an active-low line: pull-up keeps `CRASH+` high, the NPN pulls it low. `[I]`

3. **Does leaving CRASH+/CRASH- open inhibit PWM or force discharge?**
   - Not proven for the crash pins specifically, because the MCU pin is unknown. `[X]`
   - If the crash input is one of the active-low inputs, an open pin has no MCU pull and may float low. A low level, or a falling edge, sets that input's DEM event. `[I]`
   - `P7.1` low is the only discrete flag traced into the shutdown path: `FUN_8005642E` sets `a0-0x3DB8`, and `FUN_8004DA02` ORs `a0-0x3DB8` into `a0-0x4EA9`, which sets `a0-0x3E05`, a state-machine input. That is a shutdown-type request. It is **not** shown to be the crash pin, and it is **not** shown to be the active-discharge request specifically. `[C]` path, `[I]` meaning, `[H]` that P7.1 is crash.
   - The P8.2 interval monitor locks out only after the accepted window has been seen and then lost (`3DB3` set and `3DB4` clear). If the accepted window is never seen, that particular clause does not lock out. `[C]`
   - Bench wiring that is supported: `CRASH-` to ground, as in the car. Do **not** assume a PWM generator is required. Holding `CRASH+` high is consistent with "normal" only if the crash input is one of the active-high-healthy inputs. Confirm by measuring `CRASH+` on a running car, or by reading DTCs with UDS `0x19` while the pins are open versus tied high. `[I]`

### 1.5 Gate-driver self-test is not the crash decoder

`0x80042DCC` samples `P2.10/13/15`, `P3.0/1/2`, `P8.1` only inside the pre-enable gate-driver self-test (inverter state `a0-0x3E0F == 15`). Packed result `d000783C` has no control consumer, only a diagnostic descriptor. `[C]`

### 1.6 Wake / KL15 correction

- `d0000084` bit 0 is set when a fresh valid `0x12F` arrives and the terminal state is not `0xF`. It is CAN-derived, not a discrete wake pin. This corrects Pass 4. `[C]`
- `d00000F9` bit 0 is bit 0 of SPI companion status word 0 (`FUN_80062196`). `[C]`
- `FUN_800492CE`: if a fresh valid `0x12F` is present, CAN KL15 (`0xA..0xD`) is required. If `0x12F` is absent, the debounced SPI bit can assert the ready/wake flag instead. OR, not AND. `[C]`

## 2. `0x29B` bits and DTC table

`0x29B` bitfields were 0 in both car logs (`ptcan2_startup.csv`, `ptcan2_startcharge.csv`). `[C]`

### 2.1 Bits 0–15, `a0-0x4BA8`

A set bit means the queried DEM target is inhibited (status query returns 0, and bit 5 of the target status is the healthy bit). `[C]`

| Bit | Condition |
|---|---|
| 0 | (state `a0-0x3E0F == 13` and `a0-0x3DFD == 0`) or target `0x1A` inhibited |
| 1 | state == 13 and `a0-0x3DFD != 1` |
| 2 | target `0x1F` inhibited |
| 3 | target `0x16` inhibited |
| 4 | target `0x11` inhibited |
| 5 | target `0x1E` inhibited |
| 6 | target `0x1C` inhibited |
| 7 | target `0x17` inhibited |
| 8 | target `0x14` inhibited |
| 9 | target `0x18` inhibited |
| 10 | target `0x13` inhibited |
| 11 | target `0x15` inhibited |
| 12 | `a0-0x17C7 == 0x12` |
| 13 | target `0x12` inhibited |
| 14 | target `0x1D` inhibited |
| 15 | not observed set |

Targets `0x11` and `0x1F` are not driven by any event in the event map. `[C]`

### 2.2 Bits 48–63, `a0-0x4BA6`

| Bit | Condition |
|---|---|
| 0, 1 | positive or negative torque-limit reason == 5 |
| 2 | forced 0 by calibration |
| 3 | reason == `0x13` |
| 4 | `a0-0x17C7 == 0x14` or `a0-0x17C8 == 0x15` |
| 5 | reason == `0x0A` |
| 6 | positive reason == 6 or negative reason == 7 |
| 7 | forced 0 |
| 8 | bridge mode `a0-0x3E0E == 0` and `P3.2 == 1` |
| 9 | bridge mode == 0 and `P3.1 == 1` |
| 10 | bridge mode == 1 |
| 11 | bridge mode == 2 |
| 12, 13 | forced 0 |

Physical names of the torque-limit reason codes are not identified. `[X]`

### 2.3 Derating field, `a0-0x4BA2` / DID `0xDDFC`

Source select `cal(0x1264)+0x12` = 1, so the value comes from `a0-0x2174`, not the constant at `cal(0x125C)+8` (which is 0). Bit 8 follows `a0-0x4BB0[1]`; bit 10 is set when `a0-0x3DD2 == 0`. `[C]`

### 2.4 DTC numbers

UDS `0x19` uses the 16-bit DTC at `a9+0xF0` and the failure-type byte at `a9+0x10C`. Count 303. `[C]`

Discrete-input events and the targets they drive (class not 7), selected:

- P7.1 event 210: `CBC3-FD`, `CB95-00`, `CB94-9B`, `CB95-17`, `21DD-7E`
- P9.0 event 209: `CB94-08`, `CB94-0B`, `CB94-15`, `21DD-57`, …
- P3.2 event 215: `CB94-08`, `CB94-5A`, `CB95-17`, `21DD-0E`, `21DD-10`, `21DD-7E`, `21DD-D5`
- P3.1 event 221: `CB94-08`, `CB95-17`, `21DD-0E`, `21DD-10`, `21DD-7E`, `21DE-0E`
- P2.13 event 253: `CB94-08`, `CB94-1C`, `21DD-0E`, `21DD-0F`, `21DD-1D`, `21DD-10`
- P8.2 interval events 207, 208, 214 include `CB94-08`, `CB94-15`, `CB94-05`

No DTC text is in the firmware, so these numbers are not named as crash, HV, resolver, or CAN timeout. `[X]`

## 3. `0x0AA` speed setpoint and resolver limits

### 3.1 Speed setpoint

- In both logs, every `0x0AA` speed field is raw `24000` = 0 rpm, mode nibble 0, torque 0. `[C]`
- Decode: raw `>= 0xFFFC` invalid; raw `> 0xBB80` replaced by `0x5DC0`; stored value is `raw - 24000`. `[C]`
- The value is doubled to 0.5 rpm units and clamped to ±6000 rpm. `[C]`
- Speed PI `FUN_8009365C` runs only when `a0-0x2226 == 3`, which is set when FOC mode `a0-0x2527 == 6`. `[C]`
- Reported mode `a0-0x3D56` is 6 only for internal operating state 6. Pass 4 calls internal state 6 active torque control. That this equals CAN mode 5 is `[I]`.
- The PI output is added to the torque command, and its authority is limited by the `0x0AA` torque limits and by calibration clamps +2688 / −2560 (about +84 Nm / −80 Nm if the doubled unit is 1/32 Nm). `[C]` path, `[I]` scaling.
- If the speed setpoint stays at 0 rpm while torque is commanded in that mode, the speed loop tries to hold 0 rpm and adds opposing torque, up to that authority, once the shaft is turning. `[I]`

### 3.2 Resolver monitor calibration

`FUN_800522D6` checks each sample against pointers at `param_2+0x0C` (low) and `param_2+0x08` (high). In range is low ≤ sample ≤ high. Debounce limit is the byte at `+0x10`. `[C]`

All three blocks (`a9+0x964`, `a9+0x978`, `a9+0x98C`) use:

- low = 32287
- high = 33247
- debounce count = 100

The window is centred near 32767, half-width 480, which matches the constant 480 stored at the start of each block. If the stored sample is a 12-bit ADC result shifted left by 4, 32768 is mid-scale. `[I]`

Result codes: 2 = above high, 3 = below low. The in-range average is taken after 32 accepted samples. `[C]`

## 4. Still open

- MCU pin and connector mapping for `CRASH+` / `CRASH-`. `[X]`
- Whether an open crash line inhibits enable, and whether it requests active discharge. `[X]`
- DTC text names. `[X]`
- Time base of the P8.2 interval windows. `[X]`
