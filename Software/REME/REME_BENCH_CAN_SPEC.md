# BMW i3 (I01) REx REME — bench CAN spec (first pass)

Source: REME firmware in /workspace/ian_reme/i01_fw (Ghidra /workspace/ian_reme/gh), checked against PT-CAN2 logs
logs/ptcan2_startup.csv and logs/ptcan2_startcharge.csv (read-only copies of Damien's logs), plus I01 training docs (i01_hv.txt, i01_electronics.txt).

Labels: **[C]** confirmed from firmware code/tables and/or log; **[I]** inferred; **[H]** hypothesis; **[X]** from training docs/external.
Scope: functional inverter/CAN behaviour only. No diagnostic security-access, seed/key or signature analysis.

## 1. Bus and hardware basics
- PT-CAN2, 500 kbit/s, 11-bit IDs (+ 4 extended RX IDs 0x1BFFE601–0x1BFFE604, purpose unknown) **[C table / X bitrate]**.
- REME diagnostic address 0x0A: TX 0x60A, 0x7BD; RX 0x6F0–0x6FF, 0x7BE. NM TX 0x50A (log payload \`00 00 00 00 00 00 00 0a\`, ~640 ms) **[C]**.
- LV connector (training doc) **[X]**: KL30B + ground, PT-CAN2 H/L, two ACSM crash lines, wake-up line, HVIL in/out (REME does not evaluate HVIL itself), rotor position sensor, stator temperature sensor.
- Doc statements **[X]**: BDC sends terminal status; EME sends setpoint and engine speed; ACSM can request quick shutdown; SME sends HV battery SOC. Active + passive discharge of DC-link capacitors to below 60 V. ~23.3 kW DC at 4300 rpm. Overtemperature reduces power (derate).
- Pin numbers are NOT extracted here (need connector drawings) — open item.

## 2. CAN message table
Hardware message-object table at PST 0x8002B510 (54 × 0x18; +0xD dir 2=RX/1=TX, +0xE DLC) **[C]**.
COM PDU table at PST **0x8002D918** (43 × 0x30) — note: an earlier pass used 0x8002D920, which was 8 bytes off **[C]**.
All operational PDUs are **Intel (little-endian)**; start bit = LSB bit index (bit 0 = byte 0 bit 0) **[C descriptors]**.
"min DLC" = shortest accepted length.

### 2.1 TX (REME -> bus)
| ID | min DLC | log period | Signals (start/len) |
|---|---|---|---|
| 0x50A | 8 | ~640 ms | NM, payload constant \`00 .. 0a\` |
| 0x60A, 0x7BD | 8 | — | diagnostics |
| 0x0A8 | 8 | 10 ms | s0 12-bit @0; s12 12-bit @12 = const 0xFFF; **speed @24 len16, raw = rpm + 24000 (0x5DC0)** [C code, log 5DC0 = 0 rpm]; s40 12-bit; s52 4-bit; s56 8-bit |
| 0x0CD | 8 | 10 ms | 12-bit @16 (bytes 2–3 low/high; log byte2 CD–D2, byte3 F7); other fields constant FF |
| 0x29B | 8 | 100 ms | 16-bit @0; 12-bit @16; 12-bit @28; u8 @40; 16-bit @48. Log: zeros before activation, then byte3 40/50 (e0/f0/b0 briefly), byte4 52/53 |
| 0x29C | 8 | 100 ms | 12-bit @0; 12-bit @12; 12-bit @24; rest constant. Log before: \`00 00 00 00 f0 ff ff ff\`; after: \`a2/a3/a4 21 12 0c/0f f0 ff ff ff\` |
| 0x29D | 8 | 100 ms | u8 @0 (**status: 0x30 standby/pre, 0x37 after activation** [I]); 4-bit @8; 12-bit @12; u8 @24; 12-bit @32; 2-bit @44; **alive 4-bit @48 (high nibble byte 6)**; const 2-bit @46; **CRC-8 @56 (byte 7), data-ID 0x8F** |
| 0x3C4 | 8 | ~960 ms | alive 4-bit @0; ten 6-bit fields @4,10,16,22,28,34,40,46,52,58. Seen only in startup log (108 frames), starts ~2474252 ms, after activation |
| 0x58A | 8 | not seen | u8 @0, 16-bit @8 |

Physical meaning/units of most TX fields other than speed are **not yet assigned** [open].

### 2.2 RX (bus -> REME)
| ID | min DLC | log period | CRC/alive | Signals |
|---|---|---|---|---|
| 0x500–0x57F | 8 | ~640 | — | network management (mask 0x780) |
| **0x0AA** | 8 | 10 ms | none | **EME command** [I]: byte0 u8 (=00 in logs); **byte1 u8** = FC before, 88 after activation — decoded as value*8 − 0x7E0, so 0xFC = 0, ≥0xFD invalid [C decode]; low nibble byte2 (bits16–19) 4-bit; **high nibble byte2 (bits20–23) 4-bit = mode request** [I, see §4] (always 0 in logs); **bits32–47 16-bit speed setpoint, raw − 24000** (log 0x5DC0 = 0 rpm) [C]; bits48–59 12-bit torque-like, ≈ raw*3.2 − 6400 (log 0x7D0 = 0) [C formula, unit I]. Typical log frame \`00 fc 00 7d c0 5d d0 f7\` / \`00 88 00 7d c0 5d d0 f7\` |
| **0x12F** | 8 | 100 ms | CRC byte0 DID 0x13, alive low nibble byte1 | **Terminal status (BDC)** [I/X]: bits16–19 (low nibble byte2) 4-bit; **bits32–35 (low nibble byte4) 4-bit, log F1 -> F2 -> F4 around activation**; bits40–41 2-bit. Has a dedicated RX callback 0x80071460 |
| 0x100 | 8 | 10 ms | CRC byte0 DID 0x53, alive low nibble byte1 | 12-bit @40, 12-bit @52 |
| 0x1A1 | 5 | 20 ms | CRC byte0 DID 0x0C, alive low nibble byte1 (steps +2 per frame in log) | 16-bit @16, 4-bit @32 |
| 0x1D0 | 8 | 1000 ms | CRC byte0 DID 0x07, alive low nibble byte1 | 2-bit @18, 2-bit @20 |
| 0x2E3 | 8 | 100 ms | CRC byte0 DID 0x7E, alive low nibble byte1 | 2-bit @12, 2-bit @14 (log often "invalid": \`fe 00 0f 00 ff ff ff ff\`, CRC still valid) |
| 0x192 | 8 | 1000 ms | CRC byte0 DID 0xE9, alive | 2-bit @42, 2-bit @44 — log carries all-FF "unavailable" |
| 0x0A6 | 8 | absent | CRC byte0 DID 0x0A, alive | — |
| 0x1AC | 8 | absent | CRC **byte7** DID 0x5C, alive bits48–51 | 6-bit @16, 4-bit @0 |
| 0x112 | 8 | 10 ms | none | 16-bit @0, 16-bit @16 |
| 0x2E2 | 8 | ~700 ms (seen) | none | 4 × 12-bit @0/12/24/36, u8 @48, u8 @56 |
| 0x19E | 8 | 500 ms | none | 16-bit @0, 32-bit @16 |
| 0x2F5 | 8 | 100 | none | 4 × 16-bit |
| 0x2E8 | 8 | 100 | none | 2-bit @20 |
| 0x418 | 6 | 1000 | none | 2-bit @14 |
| 0x32F | 8 | 200 | none | u8 bytes 0,1,2,4 |
| 0x2CA | 2 | 1000 | none | byte0 |
| 0x3F9 | 8 | 1000 | none | u8 @byte4 |
| 0x10E | 8 | 20 | none | u8 @byte3 |
| 0x1FA | 8 | 1000 | none | 2-bit @8, 2-bit @12 |
| 0x10B | 3 | 20 | none | 2-bit @12 |
| 0x19B | 8 | 200 | none | 4-bit @24 |
| 0x3E8 | 2 | 1000 | none | 2-bit @2 |
| 0x150 | 8 | 10 | none | 12-bit @40 |
| 0x108 | 8 | 100 | none | 12-bit @24 |
| 0x429 | 3 | 50 | none | 12-bit @0 |
| 0x432 | 8 | 200 | none | 12-bit @4 |
| 0x330 | 8 | 10000 | none | 24-bit @0 |
| 0x328 | 6 | 1000 | none | 32-bit @0, 16-bit @32 |
| 0x3E5 | 3 | 10000 | none | 2-bit @0 |
| 0x430 | 8 | 1000 | none | 2 × 16-bit |
| 0x2EC | 2 | 2000 | none | 12-bit @0 |
| 0x3A0 | 8 | 5000 | none | 2-bit @56, 4-bit @16 |
| 0x3E4 | 6 | 10000 | none | u8 @byte1 |
| 0x37B | 6 | ~10000 | none | u8 @byte5 |
| 0x102 | 2 | — | none | 2-bit @12 |
| 0x682 | 8 | — | — | unknown |

Timing: table at 0x80028E20 holds a byte that equals cycle/10 ms for many frames, but not all (e.g. 0x12F byte=5 vs log 100 ms), so treat it as [I]. **RX timeout limits and "misses before fault" counts are not yet extracted** — second pass.
Which RX frames are hard requirements vs optional is **not yet proven**. In both logs all frames above that are "present" are on the bus; the REME starts transmitting 0x0A8/0x29B/0x29C/0x29D/0x0CD at ~2466138 ms, before 0x0AA (2466291) and 0x12F (2466295) appear [C log].

## 3. E2E CRC-8 and alive counters
Routine 0x80074278, table at 0x8002D680, **CRC-8 polynomial 0x1D** (SAE J1850 style) **[C disassembly]**:

    crc = T[dataID_low]
    crc = crc XOR dataID_high          (high byte is 0 for all IDs here)
    crc = T[crc]                       <-- extra table step (easy to miss)
    for each byte i = 0 .. minDLC-1, skipping the CRC byte position:
        crc = T[crc XOR data[i]]
    result = crc                       (NO final XOR)

Python:
    def reme_crc(data, crc_pos, did, length):
        c = T[did & 0xFF] ^ (did >> 8); c = T[c]
        for i in range(length):
            if i != crc_pos: c = T[c ^ data[i]]
        return c

| ID | dir | data-ID | CRC byte | length | startup log | charge log |
|---|---|---|---|---|---|---|
| 0x1D0 | RX | 0x07 | 0 | 8 | 97/97 | 82/82 |
| 0x0A6 | RX | 0x0A | 0 | 8 | absent | absent |
| 0x1A1 | RX | 0x0C | 0 | **5** | 4688/4688 | 4059/4059 |
| 0x12F | RX | 0x13 | 0 | 8 | 968/968 | 820/820 |
| 0x100 | RX | 0x53 | 0 | 8 | 9377/9377 | 8120/8120 |
| 0x1AC | RX | 0x5C | **7** | 8 | absent | absent |
| 0x2E3 | RX | 0x7E | 0 | 8 | 938/938 | 812/812 |
| 0x29D | TX | 0x8F | **7** | 8 | 940/940 | 814/814 |
| 0x192 | RX | 0xE9 | 0 | 8 | not verifiable (all frames "unavailable", CRC byte FF) | same |

So **there is no final XOR**: with the routine exactly as disassembled, every checkable frame in both logs matches (100%). If the extra \`crc = T[crc]\` step is left out, each ID shows a constant offset instead (0x100: EF, 0x1A1: CD, 0x12F: C9, 0x1D0: A6, 0x2E3: E3, 0x29D: 27) — that offset is an artefact, not a final XOR.

Worked example, 0x100 \`d6 f1 7f c0 5d 00 00 00\`: start T[0x53], then T[that], then feed f1 7f c0 5d 00 00 00 -> d6 = byte0. OK.

Alive counters: 4-bit, low nibble of byte 1 when CRC is byte 0; high nibble of byte 6 on TX 0x29D; bits 48–51 on 0x1AC. Range 0..14 **[C log]**. Checker FUN_80074352: a repeated counter is flagged (returns 0x0E); 0xF is accepted as "no counter" **[C code]**. CRC mismatch is reported by FUN_800742dc (status 0xC) unless suppressed by a diagnostic/timeout condition **[C code]**. Debounce/fault-count thresholds: not extracted yet.

## 4. State machine and enable path
- State variable d00043f1, written by state machine **FUN_8004c836**; state copied into TX buffers **[C]**.
- Reported-state mapping FUN_8005bfc4 **[C code]**: internal 0 -> 0x13/0x14; 1,2,0xF,0x11 -> 1; 6 -> 6; 0xD -> 0xD; 0xE -> 0xE; others -> 3. Names of these states (standby/ready/active/discharge) are **not assigned yet** [open].
- Mode request d0004478, mapped by FUN_8004ce76 **[C code]**: req 1->8, 2->7, 3->0xA, 4->6, 6->5 or 4 (depends on d000440a =1 or 2), 9->9, 0xA->0xE, 0xB->0xC, 0xC->0x12, other->3. Req 8 -> FUN_8004d29a -> internal 0x10 if a condition holds.
- Mode request source **[C code, I interpretation]**: d0004478 = lookup table indexed by d00044d0 (a0−0x3d69 <- a0−0x3d30, 4-bit, values ≥0xD treated as invalid), and d00044d0 <- d00040d9 = **0x0AA bits 20–23 (high nibble of byte 2)**. Index value 0xFF in the table = invalid -> fault path; timeouts reset mode to 0. In both logs this nibble is always 0, so the logs do not show a mode change on that nibble.
- 0x0AA byte 1 **[C log + C decode]**: FC (=0) before, 88 after the activation point; the REME outputs change ~60 ms later (0x29D byte0 30->37, 0x29B/0x29C leave idle values). Role (enable/limit) is [I].
- Preconditions computed by helpers (decompiled, struct at d0006752) [C structure, meaning I/H]:
  - FUN_8004d002: compares |speed| (a0−0x1aae) with calibration threshold *(a9+0xec0); result 0/1/2 -> speed-window check.
  - FUN_8004d028: requires a flag set, (|speed| below *(a9+0xeec)), and state-related flags — standstill-type check [I].
  - FUN_8004d3f6 / FUN_8004d3b8: fault-table checks against 0x801CA204 (fault manager) with calibration enables at a9+0xf14 / +0xf30.
  - FUN_8004ce76: builds flags, including checks on status values a0−0x17d0 / −0x17cf (2..3) and flag a0−0x3d68 == 2.
  - Thresholds live in calibration (DST) through a pointer table; **numeric DC-link, 12 V, temperature inhibit/derate and discharge thresholds are NOT extracted yet** — planned second pass.
- Observed startup timeline (startup log, ms) [C log]:
  - 2466138 REME TX begins: 0x0A8 \`d1 f2 ff c0 5d fd df fd\`, 0x29B \`00 00 00 00 00 00 00 00\`, 0x29C \`00 00 00 fd ff ff ff ff\`, 0x29D \`30 fd 7f fd d0 c7 ..\`, 0x0CD.
  - 2466168 NM 0x50A.
  - 2466291 0x0AA \`00 fc 00 7d c0 5d d0 f7\`; 2466295 0x12F \`a1 2a 86 1c f1 31 30 03\`.
  - 2473455–2473695 0x12F byte4 low nibble 1 -> 2 -> 4 (byte2 low nibble 6 -> 9 -> A).
  - 2473741 0x0AA byte1 FC -> 88.
  - 2473802 0x29B \`00 00 00 b0 ..\`, 0x29D byte0 30 -> 37; 2474002 0x29C \`a2 21 12 0c f0 ff ff ff\`, 0x29B \`.. 50 30\`; 2474102 0x29B \`.. e0 52\`; 2474202 0x29C \`a3 ..\`; 2474252 0x3C4 starts.
  - Interpretation [I]: terminal-status change in 0x12F, then 0x0AA byte1 FC->88, then REME leaves standby and goes active. Whether 0x12F is a hard gate is unproven.

## 5. Bench bring-up sequence (proposed — NOT yet validated on hardware)
1. Power KL30B + ground, PT-CAN2 500 kbit/s with 120 Ω termination; keep crash lines inactive and HVIL loop closed per wiring **[X doc; pinout open]**.
2. Start cyclic traffic, copying the car's idle values:
   - 0x0AA every 10 ms: \`00 FC 00 7D C0 5D D0 F7\` (speed 0, torque-like 0, byte1 = FC).
   - 0x12F every 100 ms with correct CRC + alive counter, e.g. pre-start payloads (CRC computed):
     - \`ee 20 86 1c f1 31 30 00\`, \`b3 21 86 1c f1 31 30 00\`, \`54 22 86 1c f1 31 30 00\` (counter 0,1,2; byte4 = F1)
     - \`54 20 86 1c f2 31 30 00\`, \`09 21 86 1c f2 31 30 00\`, \`ee 22 86 1c f2 31 30 00\` (byte4 = F2)
     - \`3d 20 86 1c f4 31 30 00\`, \`60 21 86 1c f4 31 30 00\`, \`87 22 86 1c f4 31 30 00\` (byte4 = F4)
     (counter continues 0..14, wrapping 14 -> 0.)
   - 0x100 every 10 ms with valid CRC/alive, e.g. car frame \`d6 f1 7f c0 5d 00 00 00\` then increment alive nibble and recompute CRC.
   - 0x1A1 every 20 ms, DLC 5, valid CRC, e.g. \`2e c4 00 00 88\`.
   - 0x112 every 10 ms, e.g. \`00 20 41 0f 02 73 85 01\` (idle) — requirement unknown.
   - Also present in car logs: 0x2E3, 0x1D0, 0x192, NM 0x5xx. Whether the REME needs them is unknown; safest is to replay them from the log.
3. Wait for REME TX: expect 0x0A8 (10 ms), 0x0CD (10 ms), 0x29B/0x29C/0x29D (100 ms), 0x50A. Check 0x29D CRC (byte7, DID 0x8F) and alive (byte6 high nibble).
4. Apply HV to the DC link within the allowed window (window values: second pass).
5. Move toward active as the car did: 0x12F byte4 nibble 1 -> 2 -> 4, then 0x0AA byte1 FC -> 88. Watch 0x29D byte0 30 -> 37 and 0x29B/0x29C leaving idle values.
6. Command speed/torque only via 0x0AA: speed raw = rpm + 24000 at bits 32–47; torque-like raw at bits 48–59 (≈ (value + 6400)/3.2) [unit I]. Start small.
7. Shutdown: return setpoints to 0 (speed raw 24000, torque-like raw 2000), 0x0AA byte1 back to FC, remove HV; DC link is discharged below 60 V by the REME [X]. Active-discharge command path not identified yet.

Safety: HV present on the bench — treat as live; the sequence above is reconstructed from logs and code, not proven sufficient.

## 6. Open items for second pass
- Numeric limits: DC-link window, 12 V window, temperature inhibit vs derate, speed limits, discharge conditions (calibration in DST).
- RX timeout values, alive/CRC debounce counts.
- Meaning of TX status fields (0x29B/0x29C/0x29D/0x3C4) and state names.
- Which RX frames are mandatory on the bench; role of 0x0AA byte1 and 0x12F nibbles.
- Connector pinout.

