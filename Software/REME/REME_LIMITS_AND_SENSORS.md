# BMW i3 (I01) REx REME — Pass 2: limits, temperature sensors, resolver/interlocks, RX requirements

Sources: PST application + DST calibration (0x801C0000–0x801FFFFF), Ghidra project /workspace/ian_reme/gh,
PT-CAN2 logs (ptcan2_startup.csv, ptcan2_startcharge.csv), I01 HV training doc (i01_hv.txt, REME chapter),
and a community pinout thread (openinverter forum t=736) — see caveat in §3.
Labels: **[C]** confirmed from code/cal/log, **[I]** inferred, **[H]** hypothesis, **[X]** from docs/external.
Scope: functional inverter/cal/hardware only. No diagnostic security analysis.
Internal units used below: temperatures are stored as 1/64 °C [I, from 5 °C curve steps and round thresholds];
voltages appear to be stored as 32 counts per volt [I, from TX scaling and the 2688 = 420 V calibration value].

## 1. Operating limits and protection thresholds

### 1.1 HV DC-link
- Doc [X]: active + passive discharge of the link capacitors to below 60 V; up to ~420 V AC output; ~23.3 kW DC at 4300 rpm.
- Calibration block a9+0x123c (0x801CA6EC) contains **2688** (= 84 V × 32, or 420 V if ×6.4) twice [C value].
  2688 → transmitted on 0x29C bits 0–11 as 2688×5/32 = **420**, and the log shows 418–420 after activation [C].
  So 0x29C @0 is very likely the HV DC-link voltage (or its limit) in **volts, 1 V/bit** [I].
- Candidate DC-link measurement: a0−0x17de, copied from filtered a0−0x4d44 [C copy]. 0x0A8 bits 56–63 = value >> 6,
  negative → 0, > 0x3F00 → 0xFC [C]. Log value 0xC3 (195) → internal ≈ 12480–12543.
  If the internal scale is 32/V that is ≈ 390 V [H]; the scale is not proven.
- Discharge logic [C code, I interpretation]: FUN_8004e620 arms only when state d00043f1 == **0x0E** (and cal a9+0xb7c = 1).
  Two timers: a9+0xb74 = **500** and a9+0xb78 = **6000** (tick length not established; if 1 ms → 0.5 s / 6 s [H]).
  FUN_8004e69c compares a0−0x17de with a9+0x5ec = **1344**: when 0x17de ≤ 1344 the discharge is treated as finished.
  1344/32 = **42 V**, consistent with the doc's "below 60 V" [H].
- Separate check at 0x80056492: a0−0x4cfa ≥ a9+0x6b8 = 4946, then a counter vs a9+0x6b4 = 250 and a write to 0xF0001004.
  Purpose not identified [H: possibly an HV/precharge-related step].
- HV over/undervoltage fault thresholds: **not conclusively identified**. Voltage-monitor candidates (scaled ADC channels,
  hysteresis monitor FUN_80052e5e) [C values, H identity]:
  - a0−0x4cfa (ADC0+0x188, full-scale ≈ 14542): plausibility window 1024–14336 (a9+0xa14/0xa10); high monitor 8755 / 8858 (a9+0x9f0/0x9f4).
  - a0−0x4cfc (ADC1+0x190, full-scale ≈ 5224): high monitor 7680 / 7936 (a9+0x9e8/0x9ec, above full scale, so never trips high);
    low monitors 4045 / 4291 (a9+0xa00/0xa04) and 4000 / 4096 (a9+0x9f8/0x9fc).
  - a0−0x4cf6 (ADC2+0x188, full-scale ≈ 18431): plausibility window 12960–18224 (a9+0xa20/0xa1c).
  - a0−0x4cf2 / a0−0x4cf4 (ADC0+0x184 / ADC1+0x184, full-scale ≈ 5134): narrow windows 2429–2699 and 2427–2693 — look like
    internal supply rails (e.g. 5 V references), not HV [H].
- Precharge: no precharge handling identified in the REME code examined; community note says no precharge resistor was found
  in the i3 inverter [X, unconfirmed, and may refer to the traction inverter]. Treat HV connection as needing an external precharge [H].

### 1.2 12 V supply (KL30B / KL15)
- **Not identified** in this pass. No channel could be tied to KL30B or KL15 voltage, and no 12 V UV/OV thresholds were extracted. Open.

### 1.3 Current, torque, speed, power
- Doc [X]: phase currents up to 200 A, continuous ≈ 130 A; ~23.3 kW at 4300 rpm.
- Three on-chip ADC channels a0−0x4c00/−0x4bfe/−0x4bfc (ADC0+0x1BC, ADC1+0x1BC, ADC2+0x1B8) are offset-corrected against a
  stored reference and multiplied by a gain (0x8005383c–0x800538f6) [C]. Their diagnostic limits sit around mid-scale
  (32287) with bounds 32767 / 33247 [C]. These are **most likely the three phase-current sensors** [I] (the doc says all three
  phases are measured [X]). Current limits in amps were not extracted.
- Speed thresholds on |speed| a0−0x1aaa [C values; unit assumed rpm, I]:
  a9+0xee8 = 20, 0xeec = 10, 0xefc = 640, 0xf00 = 1280, 0xec0 = 2240;
  FUN_8004d2d4 uses 5600 / 3500 (a9+0xed4/0xed8) or 6000 / 4000 (a9+0xee0/0xee4) depending on mode request == 3.
  5600/6000 are plausible overspeed limits, 3500/4000 their release levels [H]. A separate comparison uses 2240 (a9+0xd78) against a0−0x17de [C].
- Torque / power ceilings: not extracted numerically. Open.

### 1.4 TX / RX field units
| Field | Encoding [C code] | Log | Meaning |
|---|---|---|---|
| 0x0AA bits 48–59 (torque-like) | value = raw×3.2 − 6400; raw ≥ 0xFFD invalid | 0x7D0 = 0 | unit not proven; if 0.01 Nm the span is ±64 Nm, consistent with ~52 Nm at 23.3 kW / 4300 rpm [H] |
| 0x0AA byte 1 | value = byte×8 − 0x7E0; ≥ 0xFD invalid | FC = 0, 88 = −928 | role unknown [I: enable/limit] |
| 0x0AA bits 20–23 mode | table a9+0x11c8: 0 → mode 0, 5 → mode 4, else invalid | 0 | [C] |
| 0x0AA bits 32–47 | speed setpoint = raw − 24000 rpm | 0x5DC0 = 0 | [C] |
| 0x0A8 bits 24–39 | speed = raw − 24000 rpm, clamp ±24000; invalid −3..−1 | ≈ 0 | [C] |
| 0x0A8 bits 0–11 | constant 0x2D1 (721) | 721 | constant, meaning unknown |
| 0x0A8 bits 40–51 | raw = value/2 + 1000 | 1000 (= 0), sometimes 0xFFD | signed quantity, zero at rest — current or torque [I] |
| 0x0A8 bits 52–55 | enum | 0xD | invalid/unavailable marker likely [H] |
| 0x0A8 bits 56–63 | raw = value >> 6 | 0xC3 (195) | candidate HV voltage / 2 if 32 counts/V [H] |
| 0x0CD bits 16–27 | raw = value×5/16 + 2000 | ≈ 2000 | signed, zero at rest [I] |
| 0x29B bits 28–39 | 12-bit | 1332–1335 after activation, 0 before | unknown |
| 0x29C bits 0–11 | raw = value×5/32 | 418–420 | HV DC voltage in V [I] |
| 0x29C bits 12–23 | raw = value×5/32 | 290 (startup), 207–231 (charge) | voltage-scaled limit or measurement [H] |
| 0x29C bits 24–35 | 12-bit, raw = value×0.4 in one path | 12–16 | unknown |
| 0x29D bits 0–7 | raw = (value >> 6) + 0x30 | 0x30 → 0x37 | small integer 0 → 7; status/mode [I] |
| 0x29D bits 12–23 | raw = value×5/16 + 0x800 | ≈ 0x800 | signed, zero [I] |
| 0x29D bits 24–31 | raw = (value >> 6) + 0x30, i.e. °C + 48 if 1/64 °C | 56–59 → 8–11 °C | temperature [I] |
| 0x29D bits 32–43 | raw = value×5/32 + 0x7D0 | 0x7D0 | signed, zero [I] |
| 0x3C4 | alive nibble + ten 6-bit fields | startup log only | meaning not decoded |

## 2. Temperature sensors

Correction to an earlier working note: the three on-chip ADC channels (a0−0x4c00..) are current-like, **not** temperatures (see §1.3).

- **Three temperature channels** arrive through a serial/DMA buffer (d0003e6e, unpacked at 0x800633a4/0x80057158) into
  a0−0x4bfa/−0x4bf8/−0x4bf6, then are converted with curve **a9+0x9a4 (0x801C9222, 51 points)** into a0−0x4ce8/−0x4ce6/−0x4ce4 [C].
  They are most likely the **three NTCs built into the IGBT module** (community teardown: IGBT module has 3 NTCs) [I/X].
  They are internal to the inverter, not on the harness [I].
  Curve 9a4 (12-bit ADC : °C): 39–76:170(clamp), 84:165, 93:160, 103:155, 114:150, 127:145, 142:140, 158:135, 177:130, 198:125,
  223:120, 250:115, 282:110, 319:105, 361:100, 409:95, 464:90, 527:85, 600:80, 682:75, 776:70, 882:65, 1002:60, 1136:55,
  1284:50, 1447:45, 1624:40, 1813:35, 2012:30, 2217:25, 2425:20, 2631:15, 2830:10, 3019:5, 3194:0, 3352:−5, 3491:−10,
  3612:−15, 3714:−20, 3799:−25, 3868:−30, 3924:−35, 3967:−40, 4001:−45, 4027:−50, 4047:−55, 4061:−60.
- **Plausibility** FUN_800532fa [C]: each of the three is accepted only between a9+0x9d4 = −3520 (−55 °C) and a9+0x9d0 = 10752 (168 °C).
  Outside that range the **previous good value is kept** and a fault counter increments (counters a0−0x3de3..0x3dde).
  So an open/shorted sensor is substituted first; the later fault reaction (derate or inhibit) was not traced. Downstream effect open.
- A sensor-spread check (0x80051400) compares the three temperatures with each other against a temperature-dependent tolerance
  from curve a9+0xb6c (x −60..160 °C) and reports per-sensor deviations [C code, I purpose].
- **Fourth channel: stator/winding temperature**, raw a0−0x4bf4 from **ADC2 result +0x198** [C], converted to a0−0x4ce2 and
  copied to a0−0x4d04, which is exported for diagnostics [C]. This is the external sensor on the LV/signal harness [I; doc lists
  a stator-coil temperature sensor signal on the LV connector [X]].
  - Default curve **a9+0x9a8 (0x801C92F0, 64 points)**, 12-bit ADC : °C:
    0:512, 61:373.7, 122:304.7, 183:270.3, 244:247.9, 306:231.3, 367:218.4, 428:207.9, 489:198.9, 550:191.2, 611:184.3,
    672:178.2, 733:172.6, 795:167.4, 856:162.7, 917:158.3, 978:154.2, 1039:150.4, 1100:146.7, 1161:143.3, 1222:140.0,
    1284:136.7, 1345:133.7, 1406:130.8, 1467:127.9, 1528:125.2, 1589:122.5, 1650:119.9, 1711:117.4, 1773:114.9, 1834:112.4,
    1895:110.1, 1956:107.7, 2017:105.4, 2078:103.1, 2139:100.8, 2200:98.6, 2262:96.3, 2323:94.1, 2384:91.9, 2445:89.7,
    2506:87.5, 2567:85.2, 2628:83.0, 2689:80.8, 2750:78.5, 2812:76.2, 2873:73.9, 2934:71.5, 2995:69.1, 3056:66.6, 3117:64.1,
    3178:61.5, 3239:58.8, 3301:56.0, 3362:53.0, 3423:50.0, 3484:46.8, 3545:43.3, 3606:39.6, 3667:35.5, 3728:31.1, 3790:25.9, 3851:20.0.
  - Alternate curve **a9+0x9ac (0x801C93F2, 64 points)**: 224:70.5, 408:50.6, 592:38.7, 777:30.1, 900:25.4, 1084:19.3,
    1268:14.0, 1453:9.3, 1637:5.0, 1821:1.0, then falling to 4034:−72.7, 4095:−119.4. Selected when flag a0−0x3dea is set [C].
  - Flag logic FUN_80053106 [C]: flag set when the stored stator temperature < 30 °C (a9+0x9d8 = 1920), cleared when > 60 °C
    (a9+0x9e4 = 3840). With the default curve, a reading above a9+0x9dc = 17082 (≈ 267 °C) is rejected and the previous value kept,
    counter incremented. The two-curve scheme looks like a range/fault strategy [H]; which physical curve applies at bench ambient is not settled.
  - Bench spoof [I]: the curves fall as ADC rises (NTC with pull-up). On the default curve, ~25 °C ≈ ADC 3790 (≈ 92 % of full scale),
    ~20 °C ≈ 3851. On the alternate curve ~25 °C ≈ ADC 900. Because the divider pull-up value is unknown, **use the real stator sensor
    if possible**; if spoofing, start with a resistor that reads a plausible room temperature on 0x29D bits 24–31 (raw − 48 = °C) [I]
    and adjust. Open circuit (ADC near full scale) reads very cold; short (ADC near 0) reads extremely hot on the default curve [I].
- **Derating / shutdown temperatures:** not extracted as explicit thresholds. Doc [X]: overtemperature of the power semiconductors,
  or machine temperature outside its permitted range, causes **power reduction plus a Check Control message**. Thermal-model
  calibration contains floats 150.0, 300.0, 50.0, 76.0 (a9+0xa6c..0xa7c) [C values], but they are not referenced directly and their role is [H].
  Stator plausibility ceiling ≈ 267 °C and module plausibility ceiling 168 °C are sensor-validity limits, not derate points [I].
- Coolant temperature: no coolant sensor channel identified.

## 3. Resolver, interlocks, pinout

- Doc [X]: LV multipole connector carries KL30B + ground, PT-CAN2, two ACSM crash / quick-shutdown lines, a wake-up line,
  HVIL in/out (**REME does not evaluate HVIL itself**), rotor-position sensor (supply + signals), stator-coil temperature sensor.
- Community pinout [X, openinverter t=736, "BMW I3 Project"] — 12-pin signal connector, top view left to right:
  1–2 N/C; 3–4 winding thermistor #1; 5–6 winding thermistor #2; 7–8 resolver sin or cos; 9–10 resolver excitation;
  11–12 resolver sin or cos. Wire colours: yellow+green (16 Ω) excitation; red+white and blue+brown (26 Ω) sin/cos;
  blue+grey and red+grey winding NTCs ("look like 10K"). **Caveat:** the thread discusses the i3 inverter and may be the traction
  EME rather than the REx REME; verify against the actual REME connector before wiring.
- Resolver type: sin/cos resolver with excitation [X community]. Pole pairs, excitation frequency: **not found** in firmware or docs.
- Resolver data path: samples arrive in buffer d0003e6e (unpacked from a serial/DMA source) [C path, H device].
  Fault reaction / whether a missing resolver blocks enable: **not traced**. Open.
- Crash lines: two ACSM lines can request quick shutdown [X]; firmware handling not traced.
- Wake-up line: present [X]; not traced in firmware.
- Cooling: REME is liquid-cooled in the motor cooling circuit [X]; no pump/fan output from the REME identified.
- Connector pin numbers for the LV multipole: not available in the docs on the box.

## 4. Pass 1 open items

### 4.1 RX frames: timeouts
Timing table 0x80028E20 (per PDU: +0 pointer to period byte, +8 pointer to a second byte "b2", +0xC event list) [C].
The period byte is 1 for every RX PDU. b2 differs per frame [C values]:

| b2 | RX IDs |
|---|---|
| 1 | 0x0AA, 0x0A6, 0x100, 0x112, 0x150, 0x1A1, 0x2E3 |
| 2 | 0x10E, 0x10B |
| 5 | 0x1D0, 0x429, 0x12F, 0x1AC |
| 10 | 0x2F5, 0x2E8, 0x108, 0x432, 0x328, 0x430 |
| 20 | 0x32F, 0x19B, 0x2EC |
| 50 | 0x19E, 0x3A0 |
| 100 | 0x2E2, 0x192, 0x418, 0x2CA, 0x3F9, 0x1FA, 0x3E8, 0x330, 0x3E5, 0x3E4, 0x37B |
| 255 | 0x102 |

The timeout monitor (FUN_80071e0c) decrements a per-PDU counter and, on expiry, marks the PDU timed out (state 2) and can
raise events from the 3-entry list [C structure]. The counter reload (FUN_80071bf8) reads a RAM pointer table, so the exact
timeout in ms and the debounce count are **not established**. b2 is a candidate timeout/debounce parameter [H].
Which frames strictly inhibit enable is **still not proven**. Observations:
- The REME starts transmitting before 0x0AA and 0x12F appear on the bus [C log], so neither is needed just to wake/transmit.
- 0x12F (terminal status) and 0x0AA (EME command, byte1 FC→88) are the frames whose changes coincide with activation [C log, I role].
  Treat both as required for bench activation until proven otherwise [I].
- Frames absent from the logs but configured in the REME: 0x0A6, 0x1AC, 0x102 — probably optional [H].

### 4.2 State machine and status bits
- FUN_8004c836 maintains an internal phase a0−0x1ab2 (0–10) and an operating state a0−0x1ab1; **d00043f1** is the state copied
  and used by other functions [C]. Values seen: 0, 1, 2, 3, 4, 5, 6, 0xA, 0xD, 0xE, 0xF, 0x10, 0x11.
- Reported state (FUN_8005bfc4 → d00044aa) [C]: 0 → 0x13 or 0x14 (depends on d00044b8); 1, 2, 0xF, 0x11 → 1; 6 → 6;
  0xD → 0xD; 0xE → 0xE; everything else → 3.
- **0x0E is the state in which the discharge logic is armed** [C], so 0xE ≈ discharge [I].
- **State names: not present** (firmware has no state-name strings). Names remain open.
- 0x29D byte 0: 0x30 before activation, 0x37 after [C log]; encodes integer 0 → 7 [C encoding]. Bit-level fault flags in
  0x29B/0x29C/0x0A8/0x0CD/0x3C4 are **not decoded**. Invalid markers seen: 0xFFD/0xFFE/0xFFF on 12-bit fields, 0xFD on 8-bit fields [C code].

## 5. Bench checklist derived from the above
1. Connect the real stator temperature sensor, or spoof it and confirm 0x29D bits 24–31 reads a sane room temperature (raw − 48) [I].
2. Keep the resolver connected; its fault behaviour is unknown.
3. Provide KL30B, ground, wake-up as in the car; HVIL is not evaluated by the REME [X] but the loop may matter to other modules.
4. Precharge HV externally; expect ~420 V on 0x29C bits 0–11 when active [I].
5. Send 0x12F and 0x0AA cyclically as the car did; watch 0x29D byte 0 go 0x30 → 0x37.
6. After HV removal, discharge runs in state 0xE down to roughly 42 V (candidate) [H]; wait for it before touching HV.

## Open items
- 12 V UV/OV thresholds; numeric HV UV/OV thresholds; current/torque/power ceilings.
- Thermal derate start and shutdown temperatures; sensor-fault reaction beyond substitution.
- Resolver pole pairs, excitation, fault reaction.
- RX timeout in ms, debounce counts, and which frames inhibit enable.
- State names and TX fault-bit meanings.
