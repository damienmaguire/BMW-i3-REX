#!/usr/bin/env python3
"""
reme_bench.py - PC bench-test tool for the BMW i3 (I01) Range Extender Motor
Electronics (REME), talking over PT-CAN2 at 500 kbit/s.

WHERE THE NUMBERS COME FROM
---------------------------
Every CAN ID, period, CRC data-ID, bit position and scaling in this file is
taken from Ian's reverse-engineering notes (read-only copies in
/workspace/ian_reme/):
    REME_BENCH_CAN_SPEC.md          (pass 1: CAN table, CRC, state machine)
    REME_LIMITS_AND_SENSORS.md      (pass 2: limits, temperatures, TX units)
    REME_LIMITS_PASS3.md            (pass 3: temperatures, HV scaling, bench window)
    REME_LIMITS_PASS4.md            (pass 4: 0x1FA, KL15, 0x0AA units, live state)
    FINDINGS_immo_check.md          (no immobiliser release found [I])
and cross-checked against Damien's two PT-CAN2 car logs
(logs/ptcan2_startup.csv and logs/ptcan2_startcharge.csv).

Confidence labels used in comments and on screen (same as Ian's notes):
    [C] confirmed from firmware code/tables and/or the car logs
    [I] inferred
    [H] hypothesis
    [X] from BMW training docs / external sources
    [BENCH] a choice made by this tool for bench safety, NOT a firmware value

SAFETY
------
* The default mode is LISTEN ONLY. Nothing is transmitted unless you pick
  --wake or --interactive on purpose.
* Transmit modes start with the car's idle values: 0 rpm, 0.0 Nm torque,
  0x0AA byte 0 = 0x00 and byte 1 = 0xFC (both limits 0 Nm), mode request 0.
* Ctrl-C / quit always sends the safe-stop values (byte 0 = 0x00,
  byte 1 = 0xFC, torque 0.0 Nm, speed 0 rpm, mode 0) for a short hold window before the bus is closed, and keeps
  showing the HV DC-link reading from 0x29C so you can watch it discharge.
* HV is dangerous. The bench sequence is reconstructed from logs and code and
  has NOT been validated on a real REME yet.
"""

import argparse
import csv
import os
import select
import signal
import sys
import threading
import time
from collections import Counter, OrderedDict, deque

# ---------------------------------------------------------------------------
# 1. CRC-8 lookup table (SAE J1850, polynomial 0x1D) [C disassembly]
# ---------------------------------------------------------------------------
# The REME keeps this 256-byte table at PST address 0x8002D680. Instead of
# copying the bytes out of the firmware image we generate the same table from
# the polynomial; the unit tests check that the generated table is identical
# to the one stored in Ian's pst.bin copy.

def _make_crc8_table(poly=0x1D):
    table = []
    for i in range(256):
        c = i
        for _ in range(8):
            # Shift left; if the top bit was set, XOR with the polynomial.
            c = ((c << 1) ^ poly) & 0xFF if (c & 0x80) else (c << 1) & 0xFF
        table.append(c)
    return table


CRC8_TABLE = _make_crc8_table()


def reme_crc(data, crc_pos, data_id, length=None):
    """REME E2E CRC-8, routine 0x80074278 [C].

    Steps (exactly as disassembled, note the EXTRA table lookup and NO final XOR):
        c = T[data_id low byte] XOR data_id high byte   (high byte is 0 here)
        c = T[c]                                        <-- easy to miss
        for each byte i = 0 .. length-1, skipping the CRC byte position:
            c = T[c XOR data[i]]
        result = c
    'length' is the minimum DLC of the message (8 for most, but 5 for 0x1A1).
    """
    if length is None:
        length = len(data)
    c = CRC8_TABLE[data_id & 0xFF] ^ (data_id >> 8)
    c = CRC8_TABLE[c]
    for i in range(length):
        if i != crc_pos:
            c = CRC8_TABLE[c ^ data[i]]
    return c


def put_crc(frame, crc_pos, data_id, length):
    """Return a copy of 'frame' with its CRC byte filled in."""
    f = bytearray(frame)
    f[crc_pos] = reme_crc(f, crc_pos, data_id, length)
    return bytes(f)


def check_crc(frame, crc_pos, data_id, length):
    """True if the CRC byte inside 'frame' matches the calculated CRC."""
    if len(frame) < length:
        return False
    return reme_crc(frame, crc_pos, data_id, length) == frame[crc_pos]


# ---------------------------------------------------------------------------
# 2. Alive counters [C log + C code FUN_80074352]
# ---------------------------------------------------------------------------
# 4-bit counters run 0..14 and wrap 14 -> 0. The value 15 (0xF) means
# "no counter" to the REME, and a REPEATED value is flagged (returns 0x0E),
# so a transmitter must never send 15 and never repeat a value.

ALIVE_MAX = 14          # highest normal counter value [C]
ALIVE_NONE = 0x0F       # 0xF = "no counter" marker [C]


class AliveCounter:
    """Counts 0,1,2,...,14,0,1,... optionally stepping by 2 (0x1A1 in the car)."""

    def __init__(self, step=1, start=0):
        if step < 1:
            raise ValueError("alive step must be >= 1")
        self.step = step
        self.value = start % (ALIVE_MAX + 1)

    def next(self):
        """Return the current value, then advance (wrapping 14 -> 0)."""
        v = self.value
        self.value = (self.value + self.step) % (ALIVE_MAX + 1)
        return v


class AliveChecker:
    """Receiver-side check of a 4-bit alive counter, modelled on FUN_80074352.

    Reports 'repeat' when the same value arrives twice in a row, 'jump' when
    it does not advance by the expected step, and notes 0xF ("no counter").
    """

    def __init__(self, step=1):
        self.step = step
        self.last = None
        self.ok = 0
        self.repeat = 0
        self.jump = 0
        self.none = 0

    def update(self, value):
        if value == ALIVE_NONE:
            self.none += 1
            return "no-counter(0xF)"
        if self.last is None:
            self.last = value
            return "first"
        expected = (self.last + self.step) % (ALIVE_MAX + 1)
        result = "ok"
        if value == self.last:
            self.repeat += 1
            result = "repeat"
        elif value != expected:
            self.jump += 1
            result = "jump"
        else:
            self.ok += 1
        self.last = value
        return result


# ---------------------------------------------------------------------------
# 3. Little-endian (Intel) bit helpers [C descriptors: start bit = LSB index]
# ---------------------------------------------------------------------------

def get_bits(data, start, length):
    """Read 'length' bits starting at bit 'start' (bit 0 = byte 0 bit 0)."""
    value = int.from_bytes(bytes(data), "little")
    return (value >> start) & ((1 << length) - 1)


def set_bits(data, start, length, value):
    """Return a copy of 'data' with 'length' bits at 'start' set to 'value'."""
    if value < 0 or value >= (1 << length):
        raise ValueError("value %r does not fit in %d bits" % (value, length))
    buf = int.from_bytes(bytes(data), "little")
    mask = ((1 << length) - 1) << start
    buf = (buf & ~mask) | (value << start)
    return buf.to_bytes(len(data), "little")


def hexstr(data):
    return " ".join("%02x" % b for b in data)


# ---------------------------------------------------------------------------
# 4. Frames the PC sends TO the REME (REME RX)  -- data-driven table
# ---------------------------------------------------------------------------
# Ian's pass 3 may add or change entries here; keep everything in this table
# so updates are a one-line edit.
#
# Fields:
#   period_ms : log period from REME_BENCH_CAN_SPEC.md section 2.2 [C log]
#   dlc       : bytes sent on the wire
#   crc       : (crc_byte_position, data_id, crc_length) or None
#   alive     : ("low1" = low nibble of byte 1, "bits48" = bits 48-51, None)
#   step      : alive increment per frame (1, or 2 for 0x1A1 [C log])
#   template  : payload copied from the car logs BEFORE activation
#   core      : True for the frames required for enable: 0x0AA, 0x12F and 0x1FA
#               (Pass 4 sections 0 and 7, state-machine preconditions) [C]
#   default   : sent by default in TX modes

# Frames required for enable [C Pass 4]: 0x0AA, 0x12F (KL15 ON), 0x1FA (contactors closed)
CORE_IDS = (0x0AA, 0x12F, 0x1FA)

TX_FRAMES = OrderedDict([
    (0x0AA, dict(name="EME command [I]", period_ms=10, dlc=8, crc=None,
                 alive=None, step=1,
                 template=bytes.fromhex("00fc007dc05dd0f7"),
                 core=True, default=True)),
    # 0x1FA = HV contactor status, REQUIRED for enable [C Pass 4]: bits 12-13
    # (byte 1 bits 4-5) must be 2 = contactors closed. No CRC / alive counter
    # (Pass 1 RX table: "none"). Payload as given by Pass 4. The car sends it
    # about every 1000 ms; we send it every 200 ms, inside the 100-500 ms
    # bench window and well inside the ~1000 ms RX timeout [I].
    (0x1FA, dict(name="HV contactor status, bits 12-13 = 2 closed [C Pass 4]",
                 period_ms=200, dlc=8, crc=None, alive=None, step=1,
                 template=bytes.fromhex("41650000000000 00".replace(" ", "")),
                 core=True, default=True)),
    (0x12F, dict(name="Terminal status (BDC), byte 2 low nibble = KL15 [C Pass 4]", period_ms=100, dlc=8,
                 crc=(0, 0x13, 8), alive="low1", step=1,
                 template=bytes.fromhex("0020861cf1313000"),
                 core=True, default=True)),
    (0x100, dict(name="RX 0x100 (meaning open)", period_ms=10, dlc=8,
                 crc=(0, 0x53, 8), alive="low1", step=1,
                 template=bytes.fromhex("00f17fc05d000000"),
                 core=False, default=True)),
    (0x1A1, dict(name="RX 0x1A1 (meaning open)", period_ms=20, dlc=5,
                 crc=(0, 0x0C, 5), alive="low1", step=2,
                 template=bytes.fromhex("00c4000088"),
                 core=False, default=True)),
    (0x112, dict(name="RX 0x112 (requirement unknown)", period_ms=10, dlc=8,
                 crc=None, alive=None, step=1,
                 template=bytes.fromhex("0020410f027385 01".replace(" ", "")),
                 core=False, default=True)),
    (0x2E3, dict(name="RX 0x2E3 (log mostly 'invalid' payload, CRC valid)",
                 period_ms=100, dlc=8, crc=(0, 0x7E, 8), alive="low1", step=1,
                 template=bytes.fromhex("00000f00ffffffff"),
                 core=False, default=True)),
    (0x1D0, dict(name="RX 0x1D0 (meaning open)", period_ms=1000, dlc=8,
                 crc=(0, 0x07, 8), alive="low1", step=1,
                 template=bytes.fromhex("00f39df8ffffffff"),
                 core=False, default=True)),
    # 0x192 in both car logs is the all-"unavailable" payload with CRC byte FF
    # and alive nibble F, so it is NOT a valid E2E frame [C log]. We replay it
    # exactly as the car sent it, but leave it OFF by default.
    (0x192, dict(name="RX 0x192 (car log: 'unavailable', CRC FF) [C log]",
                 period_ms=1000, dlc=8, crc=None, alive=None, step=1,
                 template=bytes.fromhex("ffffa38f93ffffff"),
                 core=False, default=False)),
])

# Network management frames seen in the logs, ~640 ms period [C log].
# Whether the REME needs them is unknown [open]; OFF by default.
NM_FRAMES = OrderedDict([
    (0x509, bytes.fromhex("000000006e320009")),
    (0x512, bytes.fromhex("0000000000000012")),
    (0x51A, bytes.fromhex("000000005000001a")),
])
NM_PERIOD_MS = 640

# Frames the REME itself never receives but that carry E2E protection, kept
# here so decoders/tests know their CRC layout (absent from the car logs).
OTHER_E2E = {
    0x0A6: (0, 0x0A, 8),
    0x1AC: (7, 0x5C, 8),   # CRC in byte 7, alive in bits 48-51 [C]
}

# ---------------------------------------------------------------------------
# 5. 0x0AA command encoding (Pass 4 section 1.2) [C]
# ---------------------------------------------------------------------------
#   byte 0        positive (motoring) torque limit,   Nm = raw * 0.5
#                 (0..252 = 0..+126.0 Nm; >= 0xFD fault)
#   byte 1        negative (generating) torque limit, Nm = (raw - 252) * 0.5
#                 (0..252 = -126.0..0 Nm; >= 0xFD fault; 0xFC = 0 Nm, 0x88 = -58 Nm)
#   bits 20-23    mode request: 0 = standby/freewheel, 5 = active torque control
#   bits 32-47    speed setpoint, rpm = raw - 24000 (firmware clamps +/-6000 rpm)
#   bits 48-59    signed torque request, Nm = (raw - 2000) * 0.2 (0x7D0 = 0 Nm)

SPEED_OFFSET = 24000          # raw = rpm + 24000 [C]
SPEED_FW_CLAMP_RPM = 6000     # FOC clamps the speed setpoint to +/-6000 rpm [C]
TORQUE_ZERO_RAW = 0x7D0       # 2000 -> 0.0 Nm [C]
TORQUE_NM_PER_BIT = 0.2       # Nm = (raw - 2000) * 0.2 [C]
TORQUE_INVALID_RAW = 0xFFD    # raw >= 0xFFD invalid [C]
POS_LIMIT_ZERO = 0x00         # byte 0: 0 Nm motoring limit (car log value) [C]
NEG_LIMIT_ZERO = 0xFC         # byte 1: 0 Nm generating limit (idle) [C]
NEG_LIMIT_CAR_ACTIVE = 0x88   # byte 1: -58.0 Nm generating limit (car, active) [C]
LIMIT_INVALID_MIN = 0xFD      # byte 0 and byte 1: >= 0xFD fault [C]
BYTE1_INVALID_MIN = LIMIT_INVALID_MIN   # old name kept for readability
MODE_REQ_VALID = (0, 5)       # table a9+0x11c8: 0 -> standby, 5 -> active torque [C]
MODE_REQ_INVALID_MIN = 0x0D   # >= 0xD treated as invalid [C]

# Internal firmware torque ceilings (for information; the bench clamps are lower)
FOC_MAX_MOTORING_NM = 84.0    # cal(0x123c)+0x00 = +2688 Q5 [C]
FOC_MAX_GENERATING_NM = -80.0 # cal(0x123c)+0x3e = -2560 Q5 [C]
DERATE_CEILING_NM = 85.0      # +/-1360 Q4 = +/-85.0 Nm [C]

# 0x12F byte 2 low nibble = ST_CON_VEH (KL15) [C Pass 4 section 4.2]:
#   0xA..0xD = KL15 ON (0x8A in the startup log); 1..9 = KL15 OFF (0x86 charge log)
# Wake [C Pass 5 section 1.6, corrects Pass 4]: CAN 0x12F KL15 and the hardware
# 15WUP wake input (A274*1B pin 10) are OR'ed. While a fresh valid 0x12F is on
# the bus, CAN KL15 decides; if 0x12F is absent, 15WUP alone can assert wake.
KL15_ON_NIBBLE = 0x0A
KL15_OFF_NIBBLE = 0x06

# Conservative bench clamps [BENCH]
DEFAULT_MAX_SPEED_RPM = 500
DEFAULT_MAX_TORQUE_NM = 10.0          # |torque request| limit
DEFAULT_MAX_POS_LIMIT_NM = 10.0       # motoring limit (byte 0) ceiling
DEFAULT_MAX_NEG_LIMIT_NM = 10.0       # generating limit (byte 1) magnitude ceiling


def torque_raw_to_nm(raw):
    """0x0AA bits 48-59 / 0x0CD / 0x29D bits 32-43: Nm = (raw - 2000) * 0.2 [C]."""
    return (raw - TORQUE_ZERO_RAW) * TORQUE_NM_PER_BIT


def torque_nm_to_raw(nm):
    return int(round(TORQUE_ZERO_RAW + nm / TORQUE_NM_PER_BIT))


def torque_raw_to_value(raw):
    """Old name kept for compatibility: returns Nm."""
    return torque_raw_to_nm(raw)


def torque_value_to_raw(value):
    return torque_nm_to_raw(value)


def pos_limit_raw_to_nm(raw):
    """0x0AA byte 0: Nm = raw * 0.5 [C]."""
    return raw * 0.5


def neg_limit_raw_to_nm(raw):
    """0x0AA byte 1: Nm = (raw - 252) * 0.5 [C]."""
    return (raw - 252) * 0.5


class CommandError(ValueError):
    """Raised when a requested command would break a safety rule."""


class CommandState:
    """The values that go into the periodic 0x0AA, 0x12F and 0x1FA frames."""

    def __init__(self, max_speed_rpm=DEFAULT_MAX_SPEED_RPM,
                 max_torque_nm=DEFAULT_MAX_TORQUE_NM,
                 allow_mode_req=False,
                 max_pos_limit_nm=DEFAULT_MAX_POS_LIMIT_NM,
                 max_neg_limit_nm=DEFAULT_MAX_NEG_LIMIT_NM,
                 kl15_on=True):
        self.max_speed_rpm = abs(int(max_speed_rpm))
        self.max_torque_nm = abs(float(max_torque_nm))
        self.max_pos_limit_nm = abs(float(max_pos_limit_nm))
        self.max_neg_limit_nm = abs(float(max_neg_limit_nm))
        self.allow_mode_req = allow_mode_req
        self.reset_safe()
        # RDME reads 0x0AA byte 3 as engine torque demand (Nm = raw - 126) [C].
        # None = leave the REME template byte (0x7D) untouched, so --target reme
        # sends exactly the same 0x0AA as before. RDME targets set 0x7E (0 Nm).
        self.rdme_b3 = None
        self.terminal_nibble = 1     # 0x12F bits 32-35 (byte 4 low nibble), car pre-start value [C log]
        # KL15 via 0x12F byte 2 low nibble. ON (0xA) by default so the REME can
        # leave State 1 [C Pass 4]; --kl15-off keeps the car's 0x6 (KL15 OFF).
        self.veh_nibble = KL15_ON_NIBBLE if kl15_on else KL15_OFF_NIBBLE

    def reset_safe(self):
        """Safe state: speed 0, torque 0 Nm, byte 0 = 00 (0 Nm), byte 1 = FC (0 Nm), mode 0."""
        self.speed_rpm = 0
        self.torque_raw = TORQUE_ZERO_RAW
        self.pos_limit_raw = POS_LIMIT_ZERO
        self.neg_limit_raw = NEG_LIMIT_ZERO
        self.mode_req = 0

    @property
    def torque_nm(self):
        return torque_raw_to_nm(self.torque_raw)

    # -- setters with safety checks -------------------------------------
    def set_speed(self, rpm):
        rpm = int(rpm)
        if abs(rpm) > self.max_speed_rpm:
            raise CommandError("speed %d rpm is outside the bench clamp +/-%d rpm [BENCH] "
                               "(firmware clamps at +/-%d rpm [C])"
                               % (rpm, self.max_speed_rpm, SPEED_FW_CLAMP_RPM))
        self.speed_rpm = rpm

    def set_torque_nm(self, nm):
        nm = float(nm)
        if abs(nm) > self.max_torque_nm + 1e-9:
            raise CommandError("torque %+.1f Nm is outside the bench clamp +/-%.1f Nm [BENCH]"
                               % (nm, self.max_torque_nm))
        raw = torque_nm_to_raw(nm)
        if raw < 0 or raw >= TORQUE_INVALID_RAW:
            raise CommandError("torque raw %d out of range (0..0x%X)" % (raw, TORQUE_INVALID_RAW - 1))
        self.torque_raw = raw

    def set_torque_raw(self, raw):
        """Set the torque request by raw value (kept for tests / raw use)."""
        raw = int(raw)
        if raw < 0 or raw >= TORQUE_INVALID_RAW:
            raise CommandError("torque raw %d out of range (0..0x%X)" % (raw, TORQUE_INVALID_RAW - 1))
        self.set_torque_nm(torque_raw_to_nm(raw))

    def set_pos_limit_nm(self, nm):
        """Byte 0: positive (motoring) torque limit in Nm (>= 0)."""
        nm = float(nm)
        if nm < 0:
            raise CommandError("poslim must be 0 or positive (motoring limit)")
        if nm > self.max_pos_limit_nm + 1e-9:
            raise CommandError("poslim %.1f Nm is above the bench clamp %.1f Nm [BENCH]"
                               % (nm, self.max_pos_limit_nm))
        raw = int(round(nm / 0.5))
        if raw >= LIMIT_INVALID_MIN:
            raise CommandError("0x0AA byte 0 raw 0x%X is a fault value (>= 0xFD) [C]" % raw)
        self.pos_limit_raw = raw

    def set_neg_limit_nm(self, nm):
        """Byte 1: negative (generating) torque limit in Nm (<= 0)."""
        nm = float(nm)
        if nm > 0:
            raise CommandError("neglim must be 0 or negative (generating limit), e.g. neglim -10")
        if -nm > self.max_neg_limit_nm + 1e-9:
            raise CommandError("neglim %.1f Nm is beyond the bench clamp -%.1f Nm [BENCH]"
                               % (nm, self.max_neg_limit_nm))
        raw = int(round(252 + nm / 0.5))
        if raw < 0 or raw >= LIMIT_INVALID_MIN:
            raise CommandError("0x0AA byte 1 raw 0x%X is a fault value (>= 0xFD) [C]" % raw)
        self.neg_limit_raw = raw

    def set_byte0(self, value):
        """Raw setter for byte 0 (rejects >= 0xFD)."""
        value = int(value)
        if value < 0 or value >= LIMIT_INVALID_MIN:
            raise CommandError("0x0AA byte 0 0x%X is invalid (>= 0xFD) [C]" % value)
        self.set_pos_limit_nm(pos_limit_raw_to_nm(value))

    def set_byte1(self, value):
        """Raw setter for byte 1 (rejects >= 0xFD)."""
        value = int(value)
        if value < 0 or value >= LIMIT_INVALID_MIN:
            raise CommandError("0x0AA byte 1 0x%X is invalid (>= 0xFD) [C]" % value)
        self.set_neg_limit_nm(neg_limit_raw_to_nm(value))

    def set_mode_req(self, nibble):
        nibble = int(nibble)
        if nibble < 0 or nibble > 0x0F:
            raise CommandError("mode request must be a 4-bit value")
        if nibble != 0 and not self.allow_mode_req:
            raise CommandError("non-zero mode request needs --allow-mode-req")
        if nibble >= MODE_REQ_INVALID_MIN:
            raise CommandError("mode request %d is invalid (>= 0xD) [C]" % nibble)
        if nibble not in MODE_REQ_VALID:
            raise CommandError("mode request %d maps to 'invalid' in table a9+0x11c8 "
                               "(only 0 and 5 are valid) [C]" % nibble)
        self.mode_req = nibble

    def set_terminal(self, nibble):
        """0x12F bits 32-35 (byte 4 low nibble): car used 1 (pre), 2, 4 [C log].
        Pass 4: this is NOT the KL15 bit; KL15 is byte 2 low nibble."""
        nibble = int(nibble)
        if nibble not in (1, 2, 4):
            raise CommandError("0x12F byte 4 nibble: only the car values 1, 2, 4 are allowed [BENCH]")
        self.terminal_nibble = nibble

    def set_kl15(self, on):
        self.veh_nibble = KL15_ON_NIBBLE if on else KL15_OFF_NIBBLE

    # -- frame builders ---------------------------------------------------
    def build_0aa(self):
        """Pack 0x0AA [C Pass 4]: byte0 motoring limit, byte1 generating limit,
        bits20-23 mode, bits32-47 speed raw, bits48-59 torque raw."""
        f = bytearray(TX_FRAMES[0x0AA]["template"])
        f[0] = self.pos_limit_raw
        f[1] = self.neg_limit_raw
        f = bytearray(set_bits(f, 20, 4, self.mode_req))
        f = bytearray(set_bits(f, 32, 16, self.speed_rpm + SPEED_OFFSET))
        f = bytearray(set_bits(f, 48, 12, self.torque_raw))
        if self.rdme_b3 is not None:
            f[3] = self.rdme_b3 & 0xFF
        return bytes(f)

    def build_12f(self, counter):
        info = TX_FRAMES[0x12F]
        f = bytearray(info["template"])
        f[1] = (f[1] & 0xF0) | (counter & 0x0F)
        f[2] = (f[2] & 0xF0) | (self.veh_nibble & 0x0F)   # KL15 / ST_CON_VEH [C Pass 4]
        f = bytearray(set_bits(f, 32, 4, self.terminal_nibble))
        pos, did, length = info["crc"]
        return put_crc(f, pos, did, length)


def build_periodic(can_id, counter):
    """Build one of the secondary periodic frames with alive counter + CRC."""
    info = TX_FRAMES[can_id]
    f = bytearray(info["template"])
    if info["alive"] == "low1":
        f[1] = (f[1] & 0xF0) | (counter & 0x0F)
    elif info["alive"] == "bits48":
        f = bytearray(set_bits(f, 48, 4, counter & 0x0F))
    if info["crc"] is not None:
        pos, did, length = info["crc"]
        f = put_crc(f, pos, did, length)
    return bytes(f[: info["dlc"]])


class TxScheduler:
    """Keeps the alive counters and builds the frames that are due."""

    def __init__(self, state, enabled_ids, nm_enabled=False):
        self.state = state
        self.enabled = list(enabled_ids)
        self.nm_enabled = nm_enabled
        self.counters = {i: AliveCounter(step=TX_FRAMES[i]["step"]) for i in TX_FRAMES}
        self.next_due = {}

    def frames_for(self, can_id):
        if can_id == 0x0AA:
            return [(0x0AA, self.state.build_0aa())]
        c = self.counters[can_id].next()
        if can_id == 0x12F:
            return [(0x12F, self.state.build_12f(c))]
        return [(can_id, build_periodic(can_id, c))]

    def due(self, now_ms):
        """Return list of (id, payload) whose period has elapsed at now_ms."""
        out = []
        schedule = [(i, TX_FRAMES[i]["period_ms"]) for i in self.enabled]
        if self.nm_enabled:
            schedule += [(i, NM_PERIOD_MS) for i in NM_FRAMES]
        for can_id, period in schedule:
            t = self.next_due.get(can_id)
            if t is None or now_ms >= t:
                if can_id in NM_FRAMES:
                    out.append((can_id, NM_FRAMES[can_id]))
                else:
                    out.extend(self.frames_for(can_id))
                # Schedule the next one from the planned time to avoid drift,
                # but never try to "catch up" a burst after a long stall.
                if t is None or now_ms - t > period:
                    self.next_due[can_id] = now_ms + period
                else:
                    self.next_due[can_id] = t + period
        return out


# ---------------------------------------------------------------------------
# 6. Decoding frames the REME sends (REME TX) -- data-driven, Pass 3 friendly
# ---------------------------------------------------------------------------

REME_TX_IDS = {
    0x0A8: "REME 0x0A8 (10 ms)",
    0x0CD: "REME 0x0CD (10 ms)",
    0x29B: "REME 0x29B (100 ms)",
    0x29C: "REME 0x29C (100 ms)",
    0x29D: "REME 0x29D (100 ms, E2E)",
    0x3C4: "REME 0x3C4 (~960 ms)",
    0x50A: "REME NM 0x50A (~640 ms)",
    0x58A: "REME 0x58A (not seen in logs)",
    0x60A: "REME diag 0x60A",
    0x7BD: "REME diag 0x7BD",
}

# 0x29D E2E layout [C]
ID_29D_CRC = (7, 0x8F, 8)

# Status / fault fields confirmed in Pass 3 (REME_LIMITS_PASS3.md section 5) [C].
# Each entry: (can_id, start_bit, length, "name", {value: "meaning"}, sentinel_min)
# sentinel_min: values >= this are fault/invalid markers (or None).
FAULT_BITS = [
    # 0x29D bits 48-51 = byte 6 LOW nibble (byte 6 HIGH nibble is the alive counter)
    (0x29D, 48, 4, "status_nibble",
     {0: "OK", 1: "fault (calla 0x360e == 0)", 2: "0x8005e24c() == 0"}, None),
    # 0x29D bits 8-11: LIVE 4-bit inverter operating state [C Pass 4 section 2.2]
    (0x29D, 8, 4, "inv_state",
     {0x0: "Ready/Standby-Freewheel (or Hard Shutdown 0xE if fault flag set)",
      0x5: "Active Torque Control",
      0xA: "ASC (active short-circuit)",
      0xC: "Active Discharge",
      0xD: "Init/Off/Fault-Lockout",
      0xF: "Invalid"}, None),
    # NOTE: 0x0A8 bits 52-55 is hardcoded 0xD in this calibration [C Pass 4],
    # NOT the live state, so it is not treated as a fault here.
]

HV_SAFE_VOLTS = 60        # doc: DC link discharged below 60 V [X]
HV_DISCHARGE_DONE_V = 42  # active-discharge done at <= 42.0 V (a9+0x5ec = 1344, Q5 V) [C]
HV_ENABLE_ON_V = 180      # HV-OK flag on at >= 180.0 V [C]
HV_ENABLE_OFF_V = 165     # HV-OK flag off at <= 165.0 V [C]

# Bench supply window printed in the banners (Pass 3 section 1) [C]
BENCH_WINDOW_LINES = [
    "Bench window [C]: KL30B 12.0-14.4 V (UV faults 7.90/7.81 V, soft OV 15.50 V, hard OV 17.30 V)",
    "                  HV DC-link enable >= 180.0 V ON / <= 165.0 V OFF; discharge done <= 42.0 V",
]


def temp_text(raw):
    """8-bit temperature field coded as degC + 48 [C]. 0xFD..0xFF are the
    8-bit invalid markers (Pass 2: invalid markers 0xFD on 8-bit fields) [C]."""
    if raw >= 0xFD:
        return "0x%02X invalid marker" % raw
    return "%d C (raw 0x%02X)" % (raw - 48, raw)


def val12(v, text):
    """12-bit field: 0xFFD/0xFFE/0xFFF are fault/invalid sentinels [C]."""
    return "0x%03X invalid/fault sentinel" % v if v >= 0xFFD else text


def decode_faults(can_id, data):
    out = []
    for cid, start, length, name, meanings, sentinel_min in FAULT_BITS:
        if cid == can_id and len(data) * 8 >= start + length:
            v = get_bits(data, start, length)
            if sentinel_min is not None and v >= sentinel_min:
                out.append("%s=0x%X (fault/invalid sentinel)" % (name, v))
            else:
                out.append("%s=%d%s" % (name, v, (" (%s)" % meanings[v]) if v in meanings else ""))
    return out


def _invalid12(v):
    return v >= 0xFFD


def diff_without_e2e(can_id, old, new):
    """List changed bytes between two frames, ignoring the CRC byte and the
    alive-counter nibble (those change on every frame and are not interesting)."""
    crc_pos = None
    alive_byte = None
    alive_mask = 0
    if can_id == 0x29D:
        crc_pos, alive_byte, alive_mask = 7, 6, 0xF0
    elif can_id in TX_FRAMES and TX_FRAMES[can_id]["crc"]:
        crc_pos = TX_FRAMES[can_id]["crc"][0]
        if TX_FRAMES[can_id]["alive"] == "low1":
            alive_byte, alive_mask = 1, 0x0F
    out = []
    for i, (a, b) in enumerate(zip(old, new)):
        if a == b or i == crc_pos:
            continue
        if i == alive_byte and (a & ~alive_mask) == (b & ~alive_mask):
            continue
        out.append("b%d %02x>%02x" % (i, a, b))
    if len(old) != len(new):
        out.append("len %d>%d" % (len(old), len(new)))
    return out


# Frames sent to the REME that we decode in detail when listening.
BUS_TO_REME_SHOW = [0x0AA, 0x12F, 0x1FA, 0x100, 0x1A1, 0x112, 0x2E3, 0x1D0, 0x192,
                    0x509, 0x512, 0x51A]


def decode_reme_frame(can_id, data):
    """Return an OrderedDict of decoded fields for one REME TX frame.

    Unknown fields are shown as raw values so changes can be spotted live.
    """
    d = OrderedDict()
    d["raw"] = hexstr(data)
    n = len(data)
    if can_id == 0x0A8 and n >= 8:
        raw = get_bits(data, 24, 16)
        spd = raw - SPEED_OFFSET
        if -3 <= spd <= -1:
            d["speed_rpm"] = "invalid(%d)" % spd          # -3..-1 invalid [C]
        else:
            d["speed_rpm"] = max(-SPEED_OFFSET, min(SPEED_OFFSET, spd))  # clamp +/-24000 [C]
        s0 = get_bits(data, 0, 12)
        d["s0_12bit"] = "%d%s" % (s0, "" if s0 == 0x2D1 else " (log const 721)")
        s40 = get_bits(data, 40, 12)
        # bits 40-51: HV DC-link electrical power, kW = (raw - 1000) * 0.1 [C Pass 4]
        d["hv_power_kW[C]"] = val12(s40, "%.1f kW" % ((s40 - 1000) * 0.1))
        # bits 52-55: hardcoded constant 0xD in this calibration [C Pass 4], not live state
        c = get_bits(data, 52, 4)
        d["const_52[C]"] = "0x%X%s" % (c, " (hardcoded)" if c == 0xD else " (expected hardcoded 0xD!)")
        b7 = data[7]
        # byte 7: HV DC-link, 2 V/LSB [C]; 0xFD..0xFF = 8-bit invalid markers [C Pass 2]
        if b7 >= 0xFD:
            d["hv_dc_2V[C]"] = "0x%02X invalid marker" % b7
        else:
            d["hv_dc_2V[C]"] = "%d V" % (b7 * 2)
    elif can_id == 0x0CD and n >= 4:
        v = get_bits(data, 16, 12)
        # bits 16-27: actual/estimated motor torque, Nm = (raw - 2000) * 0.2 [C Pass 4]
        d["actual_torque_Nm[C]"] = val12(v, "%+.1f Nm" % torque_raw_to_nm(v))
    elif can_id == 0x29B and n >= 8:
        # bits 0-15: fault/inhibit bitfield 1; 0xFFFF/E/D invalid [C Pass 4]
        f1 = get_bits(data, 0, 16)
        d["fault_inhibit_1[C]"] = "0x%04X invalid" % f1 if f1 >= 0xFFFD else "0x%04X%s" % (f1, "" if f1 == 0 else " SET")
        # bits 16-27: 12-bit derating/status bitfield (also UDS DID 0xDDFC) [C Pass 4]
        dr = get_bits(data, 16, 12)
        d["derating_bits[C]"] = val12(dr, "0x%03X%s" % (dr, "" if dr == 0 else " SET"))
        v = get_bits(data, 28, 12)   # positive FOC telemetry [C math, I role]
        d["s28_foc[I]"] = val12(v, "%d" % v)
        d["b5"] = "0x%02X" % data[5]
        # bits 48-63: fault/warning bitfield 2; 0xFFFF/E/D invalid [C Pass 4]
        f2 = get_bits(data, 48, 16)
        d["fault_warn_2[C]"] = "0x%04X invalid" % f2 if f2 >= 0xFFFD else "0x%04X%s" % (f2, "" if f2 == 0 else " SET")
    elif can_id == 0x29C and n >= 5:
        v = get_bits(data, 0, 12)
        d["hv_dc_V[C]"] = val12(v, "%d" % v)                           # 1 V/LSB [C]
        v2 = get_bits(data, 12, 12)   # capability telemetry [C sentinel, I role]
        d["s12_cap[I]"] = val12(v2, "%d" % v2)
        v3 = get_bits(data, 24, 12)   # capability telemetry [C sentinel, I role]
        d["s24_cap[I]"] = val12(v3, "%d" % v3)
        d["b4"] = "0x%02X" % data[4]
    elif can_id == 0x29D and n >= 8:
        pos, did, length = ID_29D_CRC
        d["crc"] = "OK" if check_crc(data, pos, did, length) else \
            "BAD(got %02x want %02x)" % (data[7], reme_crc(data, pos, did, length))
        d["alive"] = "%d" % (data[6] >> 4)
        # byte 0: stator / machine temperature, degC + 48 [C Pass 3]
        # (0x30 = 0 C startup/uninitialised estimator, NOT a standby status)
        d["stator_temp[C]"] = temp_text(data[0])
        # bits 8-11: live inverter operating state (decoded in faults via FAULT_BITS) [C Pass 4]
        # bits 12-23: HV DC-link current, A = (raw - 2048) * 0.2 [C Pass 4]
        ic = get_bits(data, 12, 12)
        d["hv_current_A[C]"] = val12(ic, "%+.1f A" % ((ic - 2048) * 0.2))
        # byte 3: IGBT power-module junction temperature Tj1, degC + 48 [C Pass 3]
        d["igbt_tj1[C]"] = temp_text(data[3])
        # bits 32-43: FOC torque / ramp reference, Nm = (raw - 2000) * 0.2 [C Pass 4]
        tr = get_bits(data, 32, 12)
        d["foc_torque_ref_Nm[C]"] = val12(tr, "%+.1f Nm" % torque_raw_to_nm(tr))
        # bits 44-45: 2-bit diagnostic/limiter flag, 0 normal, 1 active [C Pass 4]
        d["limiter_flag[C]"] = "%d" % get_bits(data, 44, 2)
    elif can_id == 0x3C4 and n >= 8:
        # alive + ten 6-bit diagnostic/status fields [C layout, I diag]
        d["alive"] = "%d" % (data[0] & 0x0F)
        d["6bit_diag[I]"] = " ".join(str(get_bits(data, 4 + 6 * k, 6)) for k in range(10))
    faults = decode_faults(can_id, data)
    if faults:
        d["faults"] = ", ".join(faults)
    return d


def decode_bus_to_reme(can_id, data):
    """Decode the command frames other modules send to the REME (for listen mode)."""
    d = OrderedDict()
    d["raw"] = hexstr(data)
    if can_id == 0x0AA and len(data) >= 8:
        b0, b1 = data[0], data[1]
        # byte 0 motoring limit, byte 1 generating limit [C Pass 4]
        d["pos_lim"] = "0x%02X INVALID(>=FD)" % b0 if b0 >= LIMIT_INVALID_MIN else "%+.1f Nm" % pos_limit_raw_to_nm(b0)
        d["neg_lim"] = "0x%02X INVALID(>=FD)" % b1 if b1 >= LIMIT_INVALID_MIN else "%+.1f Nm" % neg_limit_raw_to_nm(b1)
        d["mode_req"] = "%d" % get_bits(data, 20, 4)
        d["speed_sp_rpm"] = "%d" % (get_bits(data, 32, 16) - SPEED_OFFSET)
        tr = get_bits(data, 48, 12)
        d["torque_req"] = "INVALID" if tr >= TORQUE_INVALID_RAW else "%+.1f Nm (raw %d)" % (torque_raw_to_nm(tr), tr)
    elif can_id == 0x1FA and len(data) >= 2:
        # bits 12-13 = HV contactor status: 0 open, 1 precharge, 2 closed [C Pass 4]
        c = get_bits(data, 12, 2)
        d["hv_contactor[C]"] = "%d (%s)" % (c, {0: "open", 1: "precharge", 2: "closed", 3: "invalid"}[c])
    elif can_id in TX_FRAMES and TX_FRAMES[can_id]["crc"] and len(data) >= TX_FRAMES[can_id]["crc"][2]:
        pos, did, length = TX_FRAMES[can_id]["crc"]
        d["crc"] = "OK" if check_crc(data, pos, did, length) else "BAD"
        if TX_FRAMES[can_id]["alive"] == "low1":
            d["alive"] = "%d" % (data[1] & 0x0F)
        if can_id == 0x12F:
            d["b4_lo"] = "%d" % get_bits(data, 32, 4)
            k = get_bits(data, 16, 4)   # ST_CON_VEH / KL15 [C Pass 4]
            d["kl15_b2_lo[C]"] = "0x%X (%s)" % (k, "KL15 ON" if 0xA <= k <= 0xD else "KL15 OFF/invalid")
    return d


# ---------------------------------------------------------------------------
# 7. Log reading (python-can CSV or Damien's SavvyCAN-style export)
# ---------------------------------------------------------------------------

EXCEL_FIX = {'2.00E+02': '2e2', '2.00E+03': '2e3', '2.00E+08': '2e8',
             '3.00E+04': '3e4', '3.00E+05': '3e5', '3.00E+08': '3e8', '3.00E+09': '3e9'}


def read_can_csv(path):
    """Yield (time_s, can_id, data) from a CSV log.

    Understands Damien's export (Time Stamp,ID,Extended,Bus,DLC,D1..D8, ID in hex,
    timestamp in ms) and this tool's own --log format.
    """
    with open(path, newline="", encoding="utf-8-sig") as fh:
        rd = csv.reader(fh)
        header = next(rd)
        cols = [h.strip().lower() for h in header]
        if "time stamp" in cols:
            for r in rd:
                if len(r) < 6:
                    continue
                s = EXCEL_FIX.get(r[1].strip(), r[1].strip())
                try:
                    cid = int(s, 16)
                    t = float(r[0]) / 1000.0
                except ValueError:
                    continue
                data = bytes(int(x, 16) for x in r[5:13] if x.strip() != "")
                yield t, cid, data
        else:
            ti = cols.index("time_s") if "time_s" in cols else 0
            ii = cols.index("id")
            di = cols.index("data")
            for r in rd:
                try:
                    yield float(r[ti]), int(r[ii], 16), bytes.fromhex(r[di].replace(" ", ""))
                except (ValueError, IndexError):
                    continue


# ---------------------------------------------------------------------------
# 8. Live status + CSV logger
# ---------------------------------------------------------------------------

class Status:
    """Keeps the latest decoded frame per ID plus counters for the display."""

    def __init__(self):
        self.latest = OrderedDict()     # id -> (time, data, decoded, direction)
        self.counts = Counter()
        self.crc_ok = Counter()
        self.crc_bad = Counter()
        self.alive = {}
        self.changes = deque(maxlen=12)  # recent byte changes, newest last
        self.hv_volts = None
        self.hv_time = None
        self.hv_0a8 = None
        self.hv_0a8_time = None
        self.rdme_latest = OrderedDict()   # RDME TX frames (decoded separately)
        self.lock = threading.Lock()

    def observe(self, t, can_id, data, direction):
        with self.lock:
            self.counts[(direction, can_id)] += 1
            if can_id in REME_TX_IDS:
                dec = decode_reme_frame(can_id, data)
            else:
                dec = decode_bus_to_reme(can_id, data)
            prev = self.latest.get(can_id)
            if prev is not None and prev[1] != data:
                diffs = diff_without_e2e(can_id, prev[1], data)
                if diffs and (can_id in REME_TX_IDS or can_id in (0x0AA, 0x12F)):
                    self.changes.append("%.3f %s %03X %s" % (t, direction, can_id, " ".join(diffs)))
            self.latest[can_id] = (t, bytes(data), dec, direction)
            if can_id in RDME_TX_IDS and can_id != 0x509:
                self.rdme_latest[can_id] = (t, bytes(data), decode_rdme_frame(can_id, data))
            # E2E checks on received frames
            crc_info = None
            alive = None
            if can_id == 0x29D and len(data) >= 8:
                crc_info = ID_29D_CRC
                alive = (data[6] >> 4, 1)
            elif can_id in RDME_RX_E2E and direction == "RX" and can_id not in TX_FRAMES:
                crc_info = RDME_RX_E2E[can_id]
                if len(data) >= 2:
                    alive = (data[1] & 0x0F, 1)
            elif can_id in TX_FRAMES and TX_FRAMES[can_id]["crc"] and direction == "RX":
                crc_info = TX_FRAMES[can_id]["crc"]
                if TX_FRAMES[can_id]["alive"] == "low1" and len(data) >= 2:
                    alive = (data[1] & 0x0F, TX_FRAMES[can_id]["step"])
            if crc_info and len(data) >= crc_info[2]:
                if check_crc(data, *crc_info):
                    self.crc_ok[can_id] += 1
                else:
                    self.crc_bad[can_id] += 1
            if alive is not None:
                chk = self.alive.get(can_id)
                if chk is None:
                    chk = self.alive[can_id] = AliveChecker(step=alive[1])
                chk.update(alive[0])
            if can_id == 0x0A8 and len(data) >= 8:
                self.hv_0a8 = None if data[7] >= 0xFD else data[7] * 2
                self.hv_0a8_time = t
            if can_id == 0x29C and len(data) >= 2:
                v = get_bits(data, 0, 12)
                self.hv_volts = None if _invalid12(v) else v
                self.hv_time = t
            return dec

    def hv_line(self):
        """HV DC-link summary from 0x29C bits 0-11 (1 V/LSB [C]), with the
        0x0A8 byte 7 reading (2 V/LSB [C]) alongside when available."""
        extra = ""
        if self.hv_0a8_time is not None:
            extra = "   | 0x0A8 byte7 (2 V/LSB [C]): %s" % (
                "invalid" if self.hv_0a8 is None else "%d V" % self.hv_0a8)
        label = "HV DC-link (0x29C bits0-11, 1 V/LSB [C])"
        if self.hv_time is None:
            return label + ": no 0x29C received yet" + extra
        if self.hv_volts is None:
            return label + ": invalid/fault sentinel" + extra
        v = self.hv_volts
        if v <= HV_DISCHARGE_DONE_V:
            flag = "<= 42 V discharge done [C] and < 60 V safe-touch [X]"
        elif v < HV_SAFE_VOLTS:
            flag = "< 60 V safe-touch [X], discharge-done level is <= 42 V [C]"
        elif v < HV_ENABLE_OFF_V:
            flag = "ABOVE 60 V - HV LIVE; below HV-OK window (< 165 V)"
        elif v < HV_ENABLE_ON_V:
            flag = "HV LIVE; in 165-180 V hysteresis band of HV-OK flag [C]"
        else:
            flag = "HV LIVE; >= 180 V HV-OK enable window [C]"
        return "%s: %d V  -> %s%s" % (label, v, flag, extra)


class CsvLogger:
    """Writes every frame (raw + decoded) to a CSV file."""

    HEADER = ["time_s", "wall_time", "dir", "id", "dlc", "data", "decoded"]

    def __init__(self, path):
        self.fh = open(path, "w", newline="")
        self.w = csv.writer(self.fh)
        self.w.writerow(self.HEADER)
        self.t0 = time.monotonic()

    def write(self, direction, can_id, data, decoded):
        self.w.writerow(["%.6f" % (time.monotonic() - self.t0),
                         time.strftime("%Y-%m-%d %H:%M:%S"),
                         direction, "%03X" % can_id, len(data), hexstr(data),
                         "; ".join("%s=%s" % kv for kv in decoded.items() if kv[0] != "raw")])

    def close(self):
        self.fh.close()


def render_status(status, title, tx_info=None):
    lines = [title, status.hv_line()]
    with status.lock:
        lines.append("")
        lines.append("REME -> bus:")
        for cid in sorted(REME_TX_IDS):
            if cid in status.latest:
                t, data, dec, _ = status.latest[cid]
                extra = ""
                if cid in status.crc_ok or cid in status.crc_bad:
                    extra = "  crc ok/bad=%d/%d" % (status.crc_ok[cid], status.crc_bad[cid])
                if cid in status.alive:
                    a = status.alive[cid]
                    extra += "  alive ok/repeat/jump=%d/%d/%d" % (a.ok, a.repeat, a.jump)
                lines.append("  %03X n=%-6d %s%s" % (cid, status.counts[("RX", cid)],
                                                   "  ".join("%s=%s" % kv for kv in dec.items()), extra))
        others = sorted(set(c for (dr, c) in status.counts if c not in REME_TX_IDS))
        if others:
            lines.append("")
            lines.append("Other frames on the bus (bus -> REME or other modules):")
            for cid in others:
                n_rx = status.counts[("RX", cid)]
                n_tx = status.counts[("TX", cid)]
                t, data, dec, dr = status.latest[cid]
                extra = ""
                if cid in status.crc_ok or cid in status.crc_bad:
                    extra = "  crc ok/bad=%d/%d" % (status.crc_ok[cid], status.crc_bad[cid])
                if cid in BUS_TO_REME_SHOW:
                    lines.append("  %03X rx=%-6d tx=%-6d %s%s" % (cid, n_rx, n_tx,
                                                                "  ".join("%s=%s" % kv for kv in dec.items()), extra))
            rest = [c for c in others if c not in BUS_TO_REME_SHOW]
            if rest:
                lines.append("  other IDs seen: " + " ".join(
                    "%03X(%d)" % (c, status.counts[("RX", c)] + status.counts[("TX", c)]) for c in rest))
        if status.changes:
            lines.append("")
            lines.append("Recent byte changes:")
            for c in status.changes:
                lines.append("  " + c)
    if tx_info:
        lines.append("")
        lines.append(tx_info)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 9. Bus helpers
# ---------------------------------------------------------------------------

class DryBus:
    """Pretend CAN bus for --dry-run: records what would have been sent."""

    def __init__(self, replay=None, speed=1.0):
        self.sent = []
        self.replay = list(replay) if replay else []
        self.speed = speed
        self.start = time.monotonic()
        self.replay_t0 = self.replay[0][0] if self.replay else 0.0
        self.idx = 0

    def send(self, msg):
        self.sent.append(msg)

    def recv(self, timeout=0.0):
        # In dry-run, optionally play back a log file as if it were the bus.
        deadline = time.monotonic() + (timeout or 0)
        while True:
            if self.idx < len(self.replay):
                t, cid, data = self.replay[self.idx]
                due = self.start + (t - self.replay_t0) / self.speed
                if time.monotonic() >= due:
                    self.idx += 1
                    return SimpleMsg(cid, data)
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.001)

    def shutdown(self):
        pass


class SimpleMsg:
    def __init__(self, can_id, data):
        self.arbitration_id = can_id
        self.data = bytearray(data)
        self.is_extended_id = can_id > 0x7FF


def open_bus(args, listen_only):
    if args.dry_run:
        replay = list(read_can_csv(args.replay)) if args.replay else None
        return DryBus(replay, args.replay_speed), None
    try:
        import can
    except ImportError:
        sys.exit("python-can is not installed. Try:  pip install python-can   "
                 "(or use the oi-dash venv: ~/GitHub/oi-dash/.venv/bin/python)")
    kwargs = dict(interface=args.interface, channel=args.channel)
    if args.interface == "socketcan":
        kwargs["bitrate"] = args.bitrate
        if listen_only:
            # Ask the driver for listen-only mode as a second safety net.
            kwargs["listen_only"] = True
    try:
        bus = can.Bus(**kwargs)
    except Exception as e:  # noqa: BLE001 - report any driver problem plainly
        if listen_only and "listen_only" in kwargs:
            kwargs.pop("listen_only")
            try:
                bus = can.Bus(**kwargs)
                print("Note: adapter did not accept listen-only mode; the tool still sends nothing.")
                return bus, can
            except Exception as e2:  # noqa: BLE001
                e = e2
        sys.exit("Could not open CAN %s %s: %s\n"
                 "Check the interface is up, e.g.:  ip -details link show %s\n"
                 "Bring it up with:  sudo ip link set %s up type can bitrate %d\n"
                 "Or use --dry-run to try the tool without hardware."
                 % (args.interface, args.channel, e, args.channel, args.channel, args.bitrate))
    return bus, can


def bus_send(bus, can_mod, can_id, data):
    if can_mod is None:
        bus.send(SimpleMsg(can_id, data))
    else:
        bus.send(can_mod.Message(arbitration_id=can_id, data=data, is_extended_id=False))


# ---------------------------------------------------------------------------
# 10. Frame selection
# ---------------------------------------------------------------------------

def parse_id(text):
    text = text.strip().lower()
    if text in ("nm",):
        return "nm"
    return int(text, 16)


def select_frames(args):
    enabled = [i for i, info in TX_FRAMES.items() if info["default"]]
    nm = False
    if getattr(args, "minimal", False):
        # Only the three hard preconditions for enable [C Pass 4]: 0x0AA, 0x12F, 0x1FA
        return [i for i in TX_FRAMES if i in CORE_IDS], False
    if args.frames:
        enabled = []
        nm = False
        for tok in args.frames.split(","):
            v = parse_id(tok)
            if v == "nm":
                nm = True
            elif v in TX_FRAMES:
                enabled.append(v)
            else:
                raise CommandError("--frames: unknown frame %s" % tok)
        # The core command frames are always part of a TX session.
        for core in CORE_IDS:
            if core not in enabled:
                enabled.append(core)
    for tok in (args.disable_frame or []):
        for part in tok.split(","):
            v = parse_id(part)
            if v == "nm":
                nm = False
            elif v in CORE_IDS:
                raise CommandError("0x%03X is a core frame (required for enable [C]); refusing to disable" % v)
            elif v in TX_FRAMES:
                if v in enabled:
                    enabled.remove(v)
            else:
                raise CommandError("--disable-frame: unknown frame %s" % part)
    for tok in (args.enable_frame or []):
        for part in tok.split(","):
            v = parse_id(part)
            if v == "nm":
                nm = True
            elif v in TX_FRAMES and v not in enabled:
                enabled.append(v)
            elif v not in TX_FRAMES:
                raise CommandError("--enable-frame: unknown frame %s" % part)
    if args.nm:
        nm = True
    order = [i for i in TX_FRAMES if i in enabled]
    return order, nm


# ---------------------------------------------------------------------------
# 11. Modes
# ---------------------------------------------------------------------------

STOP = threading.Event()


def _install_signal_handlers():
    def handler(signum, frame):
        STOP.set()
    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)


class Receiver(threading.Thread):
    """Background thread: reads the bus and feeds Status + logger."""

    def __init__(self, bus, status, logger):
        super().__init__(daemon=True)
        self.bus = bus
        self.status = status
        self.logger = logger
        self.running = True

    def run(self):
        while self.running:
            try:
                msg = self.bus.recv(timeout=0.05)
            except Exception:  # noqa: BLE001
                time.sleep(0.05)
                continue
            if msg is None:
                continue
            data = bytes(msg.data)
            dec = self.status.observe(time.monotonic(), msg.arbitration_id, data, "RX")
            if self.logger:
                self.logger.write("RX", msg.arbitration_id, data, dec)


def print_screen(text, clear=True):
    if clear and sys.stdout.isatty():
        sys.stdout.write("\033[H\033[J")
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def run_listen(args):
    bus, can_mod = open_bus(args, listen_only=True)
    status = Status()
    logger = CsvLogger(args.log) if args.log else None
    rx = Receiver(bus, status, logger)
    rx.start()
    t_end = time.monotonic() + args.duration if args.duration else None
    try:
        last = 0
        while not STOP.is_set() and (t_end is None or time.monotonic() < t_end):
            if isinstance(bus, DryBus) and bus.replay and bus.idx >= len(bus.replay):
                time.sleep(0.05)
                break
            if time.monotonic() - last >= args.refresh:
                print_screen(render_status(status, "REME bench tool - LISTEN ONLY (nothing transmitted)\n"
                                           + "\n".join(BENCH_WINDOW_LINES)))
                last = time.monotonic()
            time.sleep(0.02)
    finally:
        rx.running = False
        rx.join(timeout=1)
        bus.shutdown()
        if logger:
            logger.close()
    print_screen(render_status(status, "REME bench tool - LISTEN finished"), clear=False)


HELP_INTERACTIVE = """Commands (type then Enter):
  status                 show state
  activate               KL15 ON: 0x12F byte 2 low nibble = 0xA (0x8A) [C Pass 4].
                         Then use 'mode 5' (needs --allow-mode-req) for active torque control.
  kl15 <on|off>          0x12F byte 2 low nibble 0xA (KL15 ON) or 0x6 (KL15 OFF)
  terminal <1|2|4>       set 0x12F byte 4 low nibble (car values; NOT the KL15 bit [C Pass 4])
  standby                safe state: limits 0 Nm, torque 0 Nm, speed 0, mode 0
  poslim <Nm>            0x0AA byte 0 motoring torque limit, Nm = raw*0.5 (bench clamp)
  neglim <Nm>            0x0AA byte 1 generating torque limit, Nm = (raw-252)*0.5,
                         give 0 or a negative value, e.g. neglim -10 (bench clamp)
  byte0 <hex> / byte1 <hex>  raw limit bytes (both reject >= 0xFD [C])
  speed <rpm>            speed setpoint (bench clamp)
  torque <Nm>            signed torque request in Nm, e.g. torque 5.0 (bench clamp)
  torqueraw <raw>        torque request by raw value (2000 = 0 Nm)
  mode <0|5>             mode request: 0 = standby/freewheel, 5 = active torque
                         control [C]; non-zero needs --allow-mode-req
  zero                   limits 0 Nm, torque 0 Nm, speed 0, mode 0
  quit                   safe stop and exit
"""


class Activation:
    """'activate' = switch KL15 ON in 0x12F (byte 2 low nibble 0xA, e.g. 0x8A) [C Pass 4].

    The old car replay (0x12F byte 4 nibble 1->2->4, then 0x0AA byte 1 FC->88) is no
    longer used: Pass 4 showed KL15 comes from 0x12F byte 2, and 0x0AA byte 1 is the
    generating torque limit (-58 Nm for 0x88), which should not be opened automatically.
    """

    def __init__(self):
        self.steps = deque()

    def start(self, state, now):
        self.steps.clear()
        state.set_kl15(True)

    def tick(self, now):
        pass


SPEED_ZERO_REMINDER = (
    "REMINDER: speed setpoint is 0 rpm - in the speed-controlled mode the FOC speed loop "
    "may oppose shaft rotation; set 'speed <rpm>' in the direction of rotation [I Pass 5].")


def torque_at_zero_speed_reminder(state):
    """Return the reminder line if a non-zero torque is set while speed == 0 rpm."""
    if state.torque_raw != TORQUE_ZERO_RAW and state.speed_rpm == 0:
        return SPEED_ZERO_REMINDER
    return None


def handle_command(line, state, activation, messages):
    parts = line.strip().lower().split()
    if not parts:
        return True
    cmd = parts[0]
    try:
        if cmd in ("quit", "exit", "q", "stop"):
            return False
        elif cmd in ("help", "?"):
            messages.append(HELP_INTERACTIVE)
        elif cmd == "status":
            pass
        elif cmd == "activate":
            activation.start(state, time.monotonic())
            messages.append("KL15 ON: 0x12F byte 2 low nibble = 0xA (0x8A). Use 'mode 5' for active torque.")
        elif cmd == "kl15" and len(parts) == 2 and parts[1] in ("on", "off"):
            state.set_kl15(parts[1] == "on")
            messages.append("KL15 %s (0x12F byte 2 low nibble 0x%X)" % (parts[1], state.veh_nibble))
        elif cmd == "standby":
            state.reset_safe()
            messages.append("standby: limits 0 Nm, torque 0 Nm, speed 0, mode 0")
        elif cmd == "zero":
            state.speed_rpm = 0
            state.torque_raw = TORQUE_ZERO_RAW
            state.pos_limit_raw = POS_LIMIT_ZERO
            state.neg_limit_raw = NEG_LIMIT_ZERO
            state.mode_req = 0
            messages.append("zeroed: limits 0 Nm (byte0 00, byte1 FC), torque 0 Nm, speed 0, mode 0")
        elif cmd == "terminal" and len(parts) == 2:
            state.set_terminal(int(parts[1], 0))
        elif cmd == "poslim" and len(parts) == 2:
            state.set_pos_limit_nm(float(parts[1]))
        elif cmd == "neglim" and len(parts) == 2:
            state.set_neg_limit_nm(float(parts[1]))
        elif cmd == "byte0" and len(parts) == 2:
            state.set_byte0(int(parts[1], 16))
        elif cmd == "byte1" and len(parts) == 2:
            state.set_byte1(int(parts[1], 16))
        elif cmd == "speed" and len(parts) == 2:
            state.set_speed(int(parts[1], 0))
        elif cmd in ("torque", "torqueraw") and len(parts) == 2:
            if cmd == "torque":
                state.set_torque_nm(float(parts[1]))
            else:
                state.set_torque_raw(int(parts[1], 0))
            # Pass 5 section 3.1 [I]: with speed setpoint 0 rpm the FOC speed
            # loop may fight rotation up to the 0x0AA torque limits.
            rem = torque_at_zero_speed_reminder(state)
            if rem:
                messages.append(rem)
        elif cmd == "mode" and len(parts) == 2:
            state.set_mode_req(int(parts[1], 0))
        else:
            messages.append("unknown command: %s (type 'help')" % line.strip())
    except CommandError as e:
        messages.append("REFUSED: %s" % e)
    except ValueError:
        messages.append("bad number in: %s" % line.strip())
    return True


def tx_summary(state, enabled, nm):
    return ("TX state: poslim(b0)=0x%02X (%+.1f Nm)  neglim(b1)=0x%02X (%+.1f Nm)  mode_req=%d  "
            "speed=%d rpm  torque=%+.1f Nm (raw %d)\n"
            "          0x12F KL15 nibble=0x%X (%s)  byte4 nibble=%d  0x1FA contactors=closed(2)\n"
            "TX frames: %s%s   clamps[BENCH]: |speed|<=%d rpm, |torque|<=%.1f Nm, "
            "poslim<=%.1f Nm, neglim>=-%.1f Nm"
            % (state.pos_limit_raw, pos_limit_raw_to_nm(state.pos_limit_raw),
               state.neg_limit_raw, neg_limit_raw_to_nm(state.neg_limit_raw),
               state.mode_req, state.speed_rpm, state.torque_nm, state.torque_raw,
               state.veh_nibble, "ON" if 0xA <= state.veh_nibble <= 0xD else "OFF",
               state.terminal_nibble,
               " ".join("%03X" % i for i in enabled), " +NM" if nm else "",
               state.max_speed_rpm, state.max_torque_nm,
               state.max_pos_limit_nm, state.max_neg_limit_nm))


def safe_shutdown(bus, can_mod, sched, status, logger, args, activation):
    """Zero the setpoints, return byte 1 to FC, keep sending for the hold window."""
    activation.steps.clear()
    st = sched.state
    st.speed_rpm = 0
    st.torque_raw = TORQUE_ZERO_RAW
    st.reset_safe()
    st.mode_req = 0
    print("\nSAFE STOP: 0x0AA byte0 -> 00 (0 Nm), byte1 -> FC (0 Nm), torque -> 0.0 Nm, "
          "speed -> 0 rpm, mode -> 0. "
          "Holding for %.1f s..." % args.shutdown_hold)
    end = time.monotonic() + args.shutdown_hold
    last = 0
    while time.monotonic() < end:
        now_ms = time.monotonic() * 1000.0
        for cid, data in sched.due(now_ms):
            try:
                bus_send(bus, can_mod, cid, data)
            except Exception as e:  # noqa: BLE001
                print("send error during safe stop:", e)
            dec = status.observe(time.monotonic(), cid, data, "TX")
            if logger:
                logger.write("TX", cid, data, dec)
        if time.monotonic() - last > 0.5:
            print("  " + status.hv_line())
            last = time.monotonic()
        time.sleep(0.001)
    print("Safe stop finished. " + status.hv_line())
    print("Wait until the DC link is <= 42 V (discharge done [C]), and in any case below 60 V [X],")
    print("before touching HV parts.")


def run_tx(args, interactive):
    enabled, nm = select_frames(args)
    state = CommandState(args.max_speed, args.max_torque_nm, args.allow_mode_req,
                         args.max_pos_limit_nm, args.max_neg_limit_nm,
                         kl15_on=not args.kl15_off)
    # --speed-rpm: same clamp as the interactive 'speed' command [BENCH]
    state.set_speed(args.speed_rpm)
    sched = TxScheduler(state, enabled, nm)
    activation = Activation()

    print("=" * 72)
    print("REME bench tool - TRANSMIT mode (%s)%s" % ("interactive" if interactive else "wake",
                                                    "  [DRY RUN]" if args.dry_run else ""))
    print("Starting: %d rpm (--speed-rpm), torque 0.0 Nm, byte0 00 (0 Nm motoring limit), "
          "byte1 FC (0 Nm generating limit), mode 0." % state.speed_rpm)
    # Pass 5 section 1.6 corrects Pass 4: CAN 0x12F KL15 and the hardware wake
    # input are OR'ed, not AND'ed. While a fresh valid 0x12F is on the bus, CAN
    # KL15 (0xA..0xD) decides; if 0x12F is absent, the hardware wake can assert it.
    print("KL15 via 0x12F byte 2 low nibble: %s. Wake: CAN 0x12F and the 15WUP pin are OR'ed [C Pass 5]."
          % ("OFF (--kl15-off)" if args.kl15_off else "ON (0xA, e.g. 0x8A)"))
    print("HV may be present on the bench - treat as live. Sequence not yet validated on hardware.")
    print("TX set: %s%s" % (" ".join("%03X" % i for i in enabled), " +NM" if nm else ""))
    print("Minimal required RX set for enable [C Pass 4]: 0x0AA (10 ms) + 0x12F (100 ms, valid CRC/alive,")
    print("byte 2 low nibble 0xA..0xD = KL15 ON) + 0x1FA (200 ms, bits 12-13 = 2, HV contactors closed).")
    print("Secondary frames are kept on by default to avoid secondary DTCs [I];")
    print("use --minimal to send only 0x0AA + 0x12F + 0x1FA.")
    for line in BENCH_WINDOW_LINES:
        print(line)
    print("=" * 72)
    if interactive:
        print(HELP_INTERACTIVE)

    bus, can_mod = open_bus(args, listen_only=False)
    status = Status()
    logger = CsvLogger(args.log) if args.log else None
    rx = Receiver(bus, status, logger)
    rx.start()
    messages = deque(maxlen=6)
    t_end = time.monotonic() + args.duration if args.duration else None
    last_draw = 0
    stdin_ok = interactive and not args.dry_run or (interactive and args.dry_run and sys.stdin.isatty())
    keep_running = True
    try:
        while keep_running and not STOP.is_set() and (t_end is None or time.monotonic() < t_end):
            now = time.monotonic()
            activation.tick(now)
            for cid, data in sched.due(now * 1000.0):
                try:
                    bus_send(bus, can_mod, cid, data)
                except Exception as e:  # noqa: BLE001
                    messages.append("send error: %s" % e)
                dec = status.observe(now, cid, data, "TX")
                if logger:
                    logger.write("TX", cid, data, dec)
            if interactive and stdin_ok:
                r, _, _ = select.select([sys.stdin], [], [], 0)
                if r:
                    line = sys.stdin.readline()
                    if line == "":
                        keep_running = False
                    elif not handle_command(line, state, activation, messages):
                        keep_running = False
            if now - last_draw >= args.refresh:
                title = "REME bench tool - %s%s" % ("INTERACTIVE TX" if interactive else "WAKE TX (idle only)",
                                                   "  [DRY RUN]" if args.dry_run else "")
                info = tx_summary(state, enabled, nm)
                if interactive:
                    info += "\nType 'help' for commands."
                if messages:
                    info += "\n" + "\n".join(messages)
                if args.dry_run and isinstance(bus, DryBus):
                    info += "\nDry run: %d frames would have been sent." % len(bus.sent)
                print_screen(render_status(status, title, info))
                last_draw = now
            time.sleep(0.001)
    finally:
        safe_shutdown(bus, can_mod, sched, status, logger, args, activation)
        rx.running = False
        rx.join(timeout=1)
        bus.shutdown()
        if logger:
            logger.close()
        if args.dry_run and isinstance(bus, DryBus):
            print("Dry run finished: %d frames generated in total." % len(bus.sent))


# ---------------------------------------------------------------------------
# 12. Offline helpers: --verify-log and --self-check
# ---------------------------------------------------------------------------

def verify_log(path):
    """Check CRCs and alive counters of every E2E frame in a log file."""
    status = Status()
    n = 0
    for t, cid, data in read_can_csv(path):
        status.observe(t, cid, data, "RX")
        n += 1
    print("Checked %d frames from %s" % (n, path))
    ids = sorted(set(status.crc_ok) | set(status.crc_bad))
    all_ok = True
    for cid in ids:
        ok, bad = status.crc_ok[cid], status.crc_bad[cid]
        a = status.alive.get(cid)
        aline = ""
        if a:
            aline = "  alive ok/repeat/jump/0xF = %d/%d/%d/%d" % (a.ok, a.repeat, a.jump, a.none)
        print("  %03X CRC ok %d  bad %d%s" % (cid, ok, bad, aline))
        if bad:
            all_ok = False
    print(status.hv_line())
    return all_ok


def self_check():
    """Build a few frames and check them, without any hardware."""
    ok = True
    ex = bytes.fromhex("d6f17fc05d000000")
    good = reme_crc(ex, 0, 0x53, 8) == 0xD6
    print("CRC worked example 0x100 d6 f1 7f c0 5d 00 00 00 (DID 0x53): %s" % ("OK" if good else "FAIL"))
    ok &= good
    st = CommandState()
    st.veh_nibble = KL15_OFF_NIBBLE   # spec section 5 examples use byte 2 = 0x86
    f = st.build_0aa()
    good = f == bytes.fromhex("00fc007dc05dd0f7")
    print("Idle 0x0AA = %s (expect 00 fc 00 7d c0 5d d0 f7): %s" % (hexstr(f), "OK" if good else "FAIL"))
    ok &= good
    for c, nib, want in [(0, 1, "ee20861cf1313000"), (1, 1, "b321861cf1313000"), (2, 1, "5422861cf1313000"),
                         (0, 2, "5420861cf2313000"), (0, 4, "3d20861cf4313000")]:
        st.terminal_nibble = nib
        f = st.build_12f(c)
        good = f == bytes.fromhex(want)
        ok &= good
        print("0x12F counter %d nibble %d = %s (expect %s): %s" % (c, nib, hexstr(f),
                                                                 " ".join(want[i:i + 2] for i in range(0, 16, 2)),
                                                                 "OK" if good else "FAIL"))
    st2 = CommandState()
    f = st2.build_12f(0)
    print("Default 0x12F (KL15 ON, byte 2 = 0x8A) counter 0 = %s, CRC %s"
          % (hexstr(f), "OK" if check_crc(f, 0, 0x13, 8) else "FAIL"))
    ok &= check_crc(f, 0, 0x13, 8) and f[2] == 0x8A
    f = build_periodic(0x1FA, 0)
    good = f == bytes.fromhex("4165000000000000")
    print("0x1FA = %s (expect 41 65 00 00 00 00 00 00): %s" % (hexstr(f), "OK" if good else "FAIL"))
    ok &= good
    return ok


# ---------------------------------------------------------------------------
# 13. Command line
# ---------------------------------------------------------------------------

def build_parser():
    p = argparse.ArgumentParser(
        description="BMW i3 REME bench tool. Default = LISTEN ONLY (no transmit).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--listen", action="store_true", help="listen-only telemetry display (default)")
    mode.add_argument("--wake", action="store_true", help="TRANSMIT the cyclic idle frames (no activation)")
    mode.add_argument("--interactive", action="store_true", help="TRANSMIT idle frames and accept bench commands")
    mode.add_argument("--verify-log", metavar="CSV", help="offline: check CRCs/alive counters in a log file")
    mode.add_argument("--self-check", action="store_true", help="offline: check CRC and frame packing")
    p.add_argument("--interface", default="socketcan", help="python-can interface")
    p.add_argument("--channel", default="can0", help="CAN channel")
    p.add_argument("--bitrate", type=int, default=500000, help="bit rate (socketcan)")
    p.add_argument("--dry-run", action="store_true", help="do not open hardware; print/verify frames only")
    p.add_argument("--replay", metavar="CSV", help="dry-run: play a log file back as received traffic")
    p.add_argument("--replay-speed", type=float, default=1.0, help="replay speed factor")
    p.add_argument("--log", metavar="CSV", help="record all frames (raw + decoded) to this CSV")
    p.add_argument("--duration", type=float, default=0, help="stop after N seconds (0 = until Ctrl-C)")
    p.add_argument("--refresh", type=float, default=0.5, help="screen refresh period in seconds")
    p.add_argument("--frames", help="comma list of frames to send, e.g. 0x100,0x1A1,0x112,nm (0x0AA/0x12F/0x1FA always on)")
    p.add_argument("--disable-frame", action="append", help="turn off one frame, e.g. --disable-frame 0x112 (repeatable)")
    p.add_argument("--enable-frame", action="append", help="turn on an optional frame, e.g. 0x192 or nm (repeatable)")
    p.add_argument("--minimal", action="store_true",
                   help="TX modes: send ONLY 0x0AA + 0x12F + 0x1FA, the minimal required set [C Pass 4]")
    p.add_argument("--nm", action="store_true", help="also send network management 0x509/0x512/0x51A every 640 ms")
    p.add_argument("--allow-mode-req", action="store_true",
                   help="allow non-zero 0x0AA mode request nibble (only 5 is valid besides 0 [C])")
    p.add_argument("--max-speed", type=int, default=DEFAULT_MAX_SPEED_RPM,
                   help="bench clamp for |speed setpoint| in rpm [BENCH]")
    p.add_argument("--max-torque-nm", type=float, default=DEFAULT_MAX_TORQUE_NM,
                   help="bench clamp for |torque request| in Nm [BENCH]")
    p.add_argument("--max-pos-limit-nm", type=float, default=DEFAULT_MAX_POS_LIMIT_NM,
                   help="bench clamp for the motoring torque limit (0x0AA byte 0) in Nm [BENCH]")
    p.add_argument("--max-neg-limit-nm", type=float, default=DEFAULT_MAX_NEG_LIMIT_NM,
                   help="bench clamp for the generating torque limit magnitude (0x0AA byte 1) in Nm [BENCH]")
    p.add_argument("--speed-rpm", type=int, default=0,
                   help="initial 0x0AA speed setpoint in rpm (default 0; clamped to +/- --max-speed) [BENCH]")
    p.add_argument("--kl15-off", action="store_true",
                   help="send 0x12F byte 2 low nibble 0x6 (KL15 OFF, car 0x86) instead of 0xA (KL15 ON)")
    p.add_argument("--shutdown-hold", type=float, default=3.0,
                   help="seconds to keep sending safe-stop frames on exit [BENCH]")
    # ---- RDME options (only used with --target rdme or --target both) ----
    p.add_argument("--target", choices=("reme", "rdme", "both"), default="reme",
                   help="which ECU to bench: reme (default, unchanged behaviour), rdme, or both")
    p.add_argument("--ptcan-channel", metavar="CH",
                   help="second adapter for PT-CAN (PT-CAN2 stays on --channel); RDME targets only")
    p.add_argument("--allow-engine-start", action="store_true",
                   help="RDME: allow engmode 2 (start) and 3 (run), which enable fuel/ignition [BENCH]")
    p.add_argument("--max-eng-speed", type=int, default=DEFAULT_MAX_ENG_SPEED_RPM,
                   help="RDME: bench clamp for the 0x2E3 speed setpoint in rpm [BENCH]")
    p.add_argument("--max-eng-torque-nm", type=float, default=DEFAULT_MAX_ENG_TORQUE_NM,
                   help="RDME: bench clamp for the 0x0AA byte 3 torque demand in Nm (max 58) [BENCH]")
    p.add_argument("--eng-mode", default=None,
                   help="RDME: initial engine mode 0..5 or name (start/run need --allow-engine-start)")
    p.add_argument("--eng-speed", type=float, default=None,
                   help="RDME: initial 0x2E3 speed setpoint in rpm [BENCH]")
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    _install_signal_handlers()
    if args.verify_log:
        return 0 if verify_log(args.verify_log) else 1
    if args.self_check:
        return 0 if self_check() else 1
    if args.replay and not args.dry_run:
        print("--replay only works together with --dry-run")
        return 2
    try:
        if rdme_active(args):
            if args.wake or args.interactive:
                run_tx_rdme(args, interactive=args.interactive)
            else:
                run_listen_rdme(args)
        elif args.wake or args.interactive:
            if args.ptcan_channel:
                print("Note: --ptcan-channel is only used with --target rdme|both; ignored for REME.")
            run_tx(args, interactive=args.interactive)
        else:
            run_listen(args)
    except CommandError as e:
        print("Error:", e)
        return 2
    return 0



# ===========================================================================
# 14. BMW i3 Range Extender DME (RDME-01) support  --  --target rdme | both
# ===========================================================================
# Sources (read-only copies made by Ian):
#   /workspace/ian_i3_rdme/RDME_BENCH_CAN_SPEC.md     RX/TX tables, CRC, sequence
#   /workspace/ian_i3_rdme/RDME_LIMITS_AND_SENSORS.md limits, sensors, interlocks
#   /workspace/ian_i3_rdme/RDME_PASS2_AUDIT.md        0x0AA byte 3, 0x0D9 gotcha
#   /workspace/ian_i3_rdme/bmw_i3_rdme.dbc            signal layouts / scalings
# cross-checked against the i3 car logs in /workspace/ian_i3_edme/logs/.
#
# The RDME sits on TWO buses, both 500 kbit/s [C]:
#   PT-CAN  (vehicle bus): 0x12F (KL15), 0x19B (crash), 0x2CA (ambient),
#                          optional 0x0D9 / 0x1A1; RDME sends 0x0A9, 0x2B0, ...
#   PT-CAN2 (REx bus):     0x2E3 (engine command), 0x0AA (torque demand),
#                          0x100 (REME generator speed); RDME sends 0x2C0, 0x2EC
#
# CRC-8 [C]: the RDME uses the same AUTOSAR E2E Profile 1 CRC-8 as the REME
# (poly 0x1D, init 0x00, no final XOR, 16-bit DataID fed low byte first, CRC in
# byte 0, alive counter in the low nibble of byte 1, 0..14). So reme_crc() is
# reused unchanged; the unit tests check it against the i3 car logs.

RDME_PTCAN = "PT-CAN"
RDME_PTCAN2 = "PT-CAN2"

# ---- frames the PC sends TO the RDME --------------------------------------
# period_ms from the log periods in RDME_BENCH_CAN_SPEC.md section 4 [C log].
RDME_TX_FRAMES = OrderedDict([
    # PT-CAN2, primary engine command. Template = bench example shape
    # "CRC 00 30 3C FF FF FF FF" with mode 0 (Off) and speed 0 [C spec section 7].
    (0x2E3, dict(name="EME->RDME engine command [C]", bus=RDME_PTCAN2, period_ms=100, dlc=8,
                 crc=(0, 0x7E, 8), template=bytes.fromhex("00000000ffffffff"))),
    # PT-CAN, ACSM crash status. Normal = B3 low nibble 5 (log "20 40 40 55 fd ff ff ff") [C]
    (0x19B, dict(name="ACSM crash status, B3[0:3]=5 normal [C]", bus=RDME_PTCAN, period_ms=200, dlc=8,
                 crc=(0, 0xFB, 8), template=bytes.fromhex("00404055fdffffff"))),
    # PT-CAN, ambient temperature, 0.5 degC/bit -40: 0x78 = +20.0 degC [C spec section 7]
    (0x2CA, dict(name="Ambient temperature +20 C [C]", bus=RDME_PTCAN, period_ms=1000, dlc=2,
                 crc=None, template=bytes.fromhex("7878"))),
    # PT-CAN, optional vehicle load request, mode nibble 6, 0 % load [C spec section 7]
    (0x0D9, dict(name="Vehicle load request, mode 6, 0 % [C]", bus=RDME_PTCAN, period_ms=20, dlc=8,
                 crc=(0, 0x43, 8), template=bytes.fromhex("00000060ffffffff"))),
    # PT-CAN, optional vehicle speed = 0 [C spec section 7]
    (0x1A1, dict(name="Vehicle speed 0 [C]", bus=RDME_PTCAN, period_ms=20, dlc=5,
                 crc=(0, 0x0C, 5), template=bytes.fromhex("0000000088"))),
])

# 0x12F template for --target rdme only: RDME bench example "CRC 20 8A 1A F1 31 30 00" [C].
# (--target both keeps the REME 0x12F bytes, which also carry 0x8A = KL15 ON.)
RDME_12F_TEMPLATE = bytes.fromhex("00208a1af1313000")

# Frames the RDME target sends by default / in --minimal.
RDME_DEFAULT_IDS = (0x0AA, 0x12F, 0x2E3, 0x19B, 0x100, 0x2CA)
RDME_MINIMAL_IDS = (0x0AA, 0x12F, 0x2E3, 0x19B)     # required set [C spec section 7]
RDME_OPTIONAL_IDS = (0x1A1, 0x0D9)
RDME_ALL_IDS = RDME_DEFAULT_IDS + RDME_OPTIONAL_IDS

# Which bus each frame the PC sends belongs on [C spec sections 2 and 7].
RDME_FRAME_BUS = {
    0x2E3: RDME_PTCAN2, 0x0AA: RDME_PTCAN2, 0x100: RDME_PTCAN2,
    0x12F: RDME_PTCAN, 0x19B: RDME_PTCAN, 0x2CA: RDME_PTCAN, 0x0D9: RDME_PTCAN, 0x1A1: RDME_PTCAN,
}
# 0x12F and 0x19B are also seen in the PT-CAN2 car log, so with two adapters and
# --target both they are sent on BOTH buses (the REME listens on PT-CAN2) [C log].
RDME_BOTH_BUS_IDS = (0x12F, 0x19B)

# ---- 0x2E3 EngineModeReq (B2[4:7]) [C] ---------------------------------------
RDME_ENG_MODES = OrderedDict([
    (0, "Off"), (1, "Standby"), (2, "Start/Crank"), (3, "Run"),
    (4, "Controlled Stop"), (5, "Emergency Stop"),
])
RDME_ENG_MODE_NAMES = {
    "off": 0, "standby": 1, "start": 2, "crank": 2, "run": 3,
    "stop": 4, "controlled": 4, "estop": 5, "emergency": 5,
}
RDME_ENG_START_MODES = (2, 3)       # enable fuel/ignition [C]; need --allow-engine-start
RDME_ENG_MODE_SNA = 0x0F

# ---- 0x2E3 SpeedSetpoint (B3), 40 rpm/bit [C] --------------------------------
RDME_ENG_SPEED_RPM_PER_BIT = 40
RDME_ENG_SPEED_SNA_MIN = 0xFB       # raw >= 0xFB = SNA [C]
RDME_ENG_SPEED_LOWBAND_RPM = 1500   # 0x2E3 setpoint only acts below 1500 rpm [C Pass 2]

# ---- 0x0AA byte 3, RDME engine torque/throttle demand [C Pass 2] --------------
# Nm = raw - 126; 0x7E = 0 Nm, 0x9C = +30 Nm, ~0xB8 = +58 Nm; raw >= 0xFD = SNA.
RDME_ENG_TORQUE_OFFSET = 126
RDME_ENG_TORQUE_ZERO_RAW = 0x7E
RDME_ENG_TORQUE_SNA_MIN = 0xFD
RDME_ENG_TORQUE_MAX_NM = 58.0       # spec "max ~0xB8 = +58 Nm" [C spec section 7]

# ---- 0x19B crash status (B3[0:3]) [C] ---------------------------------------
RDME_CRASH_OK = 0x5                # normal (car log B3 = 0x55)
RDME_CRASH_CUT = 0xA               # crash -> fuel/ignition cut, latched until KL15 off [C]

# ---- 0x0D9 mode nibble (B3[4:7]) [C Pass 2] ---------------------------------
RDME_D9_MODE_ZEROES_TORQUE = 0x0C   # if 0xC, RDME forces the 0x0AA torque demand to 0

# Conservative bench clamps [BENCH]
DEFAULT_MAX_ENG_SPEED_RPM = 2500
DEFAULT_MAX_ENG_TORQUE_NM = 20.0


def rdme_eng_torque_raw_to_nm(raw):
    """0x0AA byte 3 as the RDME reads it: Nm = raw - 126 [C Pass 2]."""
    return raw - RDME_ENG_TORQUE_OFFSET


class RdmeState:
    """The RDME command values: 0x2E3 mode + speed, 0x0AA byte 3 torque, 0x19B crash."""

    def __init__(self, max_eng_speed_rpm=DEFAULT_MAX_ENG_SPEED_RPM,
                 max_eng_torque_nm=DEFAULT_MAX_ENG_TORQUE_NM,
                 allow_engine_start=False):
        self.max_eng_speed_rpm = abs(int(max_eng_speed_rpm))
        self.max_eng_torque_nm = min(abs(float(max_eng_torque_nm)), RDME_ENG_TORQUE_MAX_NM)
        self.allow_engine_start = allow_engine_start
        self.reset_safe()

    def reset_safe(self):
        """Safe start: engine Off, speed setpoint 0 rpm, torque demand 0 Nm, no crash."""
        self.eng_mode = 0
        self.eng_speed_raw = 0
        self.eng_torque_raw = RDME_ENG_TORQUE_ZERO_RAW
        self.crash = RDME_CRASH_OK

    @property
    def eng_speed_rpm(self):
        return self.eng_speed_raw * RDME_ENG_SPEED_RPM_PER_BIT

    @property
    def eng_torque_nm(self):
        return rdme_eng_torque_raw_to_nm(self.eng_torque_raw)

    # -- setters with safety checks -------------------------------------
    def set_eng_mode(self, value):
        if isinstance(value, str) and not value.strip().isdigit():
            name = value.strip().lower()
            if name not in RDME_ENG_MODE_NAMES:
                raise CommandError("engmode: use 0..5 or off|standby|start|run|stop|estop")
            mode = RDME_ENG_MODE_NAMES[name]
        else:
            mode = int(value)
        if mode not in RDME_ENG_MODES:
            raise CommandError("engmode %d is not a valid EngineModeReq (0..5; 0xF = SNA) [C]" % mode)
        if mode in RDME_ENG_START_MODES and not self.allow_engine_start:
            raise CommandError("engmode %d (%s) enables fuel injection and ignition [C]; "
                               "add --allow-engine-start to allow it [BENCH]"
                               % (mode, RDME_ENG_MODES[mode]))
        self.eng_mode = mode
        return mode

    def set_eng_speed(self, rpm):
        rpm = float(rpm)
        if rpm < 0:
            raise CommandError("engspeed must be 0 or positive")
        if rpm > self.max_eng_speed_rpm + 1e-9:
            raise CommandError("engspeed %.0f rpm is above the bench clamp %d rpm [BENCH]"
                               % (rpm, self.max_eng_speed_rpm))
        raw = int(round(rpm / RDME_ENG_SPEED_RPM_PER_BIT))
        if raw >= RDME_ENG_SPEED_SNA_MIN:
            raise CommandError("engspeed raw 0x%X is SNA (>= 0xFB) [C]" % raw)
        self.eng_speed_raw = raw
        return raw * RDME_ENG_SPEED_RPM_PER_BIT

    def set_eng_torque(self, nm):
        nm = float(nm)
        if nm < 0:
            raise CommandError("engtorque must be 0 or positive (demand above idle)")
        if nm > self.max_eng_torque_nm + 1e-9:
            raise CommandError("engtorque %.1f Nm is above the bench clamp %.1f Nm [BENCH] "
                               "(spec maximum ~%.0f Nm [C])" % (nm, self.max_eng_torque_nm, RDME_ENG_TORQUE_MAX_NM))
        raw = int(round(RDME_ENG_TORQUE_OFFSET + nm))
        if raw >= RDME_ENG_TORQUE_SNA_MIN:
            raise CommandError("0x0AA byte 3 raw 0x%X is SNA (>= 0xFD) [C]" % raw)
        self.eng_torque_raw = raw

    def set_crash(self, value):
        v = str(value).strip().lower()
        if v in ("ok", "normal", "5"):
            self.crash = RDME_CRASH_OK
        elif v in ("cut", "crash", "a", "0xa"):
            self.crash = RDME_CRASH_CUT
        else:
            raise CommandError("crash: use ok or cut")
        return self.crash

    # -- frame builders ---------------------------------------------------
    def build_2e3(self, counter):
        info = RDME_TX_FRAMES[0x2E3]
        f = bytearray(info["template"])
        f[1] = (f[1] & 0xF0) | (counter & 0x0F)          # alive, low nibble byte 1
        f[2] = (f[2] & 0x0F) | ((self.eng_mode & 0x0F) << 4)   # EngineModeReq B2[4:7]
        f[3] = self.eng_speed_raw & 0xFF                 # SpeedSetpoint B3, 40 rpm/bit
        pos, did, length = info["crc"]
        return put_crc(f, pos, did, length)

    def build_19b(self, counter):
        info = RDME_TX_FRAMES[0x19B]
        f = bytearray(info["template"])
        f[1] = (f[1] & 0xF0) | (counter & 0x0F)
        f[3] = (f[3] & 0xF0) | (self.crash & 0x0F)       # CrashStatus B3[0:3]
        pos, did, length = info["crc"]
        return put_crc(f, pos, did, length)


def build_rdme_periodic(can_id, counter):
    """Build 0x2CA / 0x0D9 / 0x1A1 (fixed payloads, plus alive + CRC where used)."""
    info = RDME_TX_FRAMES[can_id]
    f = bytearray(info["template"])
    if info["crc"] is not None:
        f[1] = (f[1] & 0xF0) | (counter & 0x0F)
        pos, did, length = info["crc"]
        f = put_crc(f, pos, did, length)
    return bytes(f[: info["dlc"]])


def build_rdme_12f(state, counter):
    """0x12F for --target rdme: RDME example bytes, KL15 nibble from the state."""
    f = bytearray(RDME_12F_TEMPLATE)
    f[1] = (f[1] & 0xF0) | (counter & 0x0F)
    f[2] = (f[2] & 0xF0) | (state.veh_nibble & 0x0F)
    return put_crc(f, 0, 0x13, 8)


class RdmeScheduler:
    """Keeps the RDME alive counters and builds the RDME frames that are due."""

    def __init__(self, rdme, reme_state, enabled_ids, target):
        self.rdme = rdme
        self.reme_state = reme_state
        self.enabled = list(enabled_ids)
        self.target = target
        self.counters = {}
        for i in RDME_ALL_IDS:
            # 0x1A1 alive steps by 2 in the car logs (same as the REME tool) [C log]
            self.counters[i] = AliveCounter(step=2 if i == 0x1A1 else 1)
        self.next_due = {}

    def period(self, can_id):
        if can_id in RDME_TX_FRAMES:
            return RDME_TX_FRAMES[can_id]["period_ms"]
        return TX_FRAMES[can_id]["period_ms"]

    def frame(self, can_id):
        c = self.counters[can_id].next()
        if can_id == 0x2E3:
            return self.rdme.build_2e3(c)
        if can_id == 0x19B:
            return self.rdme.build_19b(c)
        if can_id == 0x12F and self.target == "rdme":
            return build_rdme_12f(self.reme_state, c)
        if can_id == 0x12F:
            return self.reme_state.build_12f(c)
        if can_id == 0x0AA:
            return self.reme_state.build_0aa()
        if can_id == 0x100:
            return build_periodic(0x100, c)
        return build_rdme_periodic(can_id, c)

    def due(self, now_ms):
        """Return list of (id, payload) whose period has elapsed at now_ms."""
        out = []
        for can_id in self.enabled:
            period = self.period(can_id)
            t = self.next_due.get(can_id)
            if t is None or now_ms >= t:
                out.append((can_id, self.frame(can_id)))
                if t is None or now_ms - t > period:
                    self.next_due[can_id] = now_ms + period
                else:
                    self.next_due[can_id] = t + period
        return out


# RDME command frames with CRC that are not already in the REME TX_FRAMES table,
# so --verify-log and the live screen also check them. (can_id -> crc tuple)
RDME_RX_E2E = {
    0x19B: (0, 0xFB, 8),   # ACSM crash status, DID 0xFB [C]
    0x0D9: (0, 0x43, 8),   # vehicle load request, DID 0x43 [C]
}

# ---- frames the RDME sends (RDME TX) ---------------------------------------
RDME_TX_IDS = OrderedDict([
    (0x0A9, "RDME 0x0A9 PT-CAN engine status (100 ms)"),
    (0x2B0, "RDME 0x2B0 PT-CAN temperatures (100 ms)"),
    (0x2A1, "RDME 0x2A1 PT-CAN diag/status (100 ms)"),
    (0x2C0, "RDME 0x2C0 PT-CAN2 torque/speed limits (100 ms)"),
    (0x2EC, "RDME 0x2EC PT-CAN2 status to REME (2000 ms)"),
    (0x102, "RDME 0x102 PT-CAN2 event ack"),
    (0x397, "RDME 0x397 PT-CAN fuel/emission (1000 ms)"),
    (0x3D2, "RDME 0x3D2 PT-CAN wake/after-run (1000 ms)"),
    (0x509, "RDME NM 0x509 (~640 ms)"),
    (0x589, "RDME 0x589 PT-CAN check-control"),
])

RDME_ENGINE_STATES = {0: "Off/Standby", 1: "PreStart/Ready", 2: "Start/Crank", 3: "Run/Generating",
                      4: "Controlled Stop", 5: "Fault Shutdown", 15: "SNA"}
RDME_CRASH_NAMES = {5: "No crash (normal)", 10: "CRASH - fuel cut", 15: "SNA"}
RDME_ST_CON_VEH = {0: "Init", 1: "Standby/Park", 6: "Wohnen", 8: "Pruefen", 10: "Fahren KL15 ON",
                   14: "Error", 15: "SNA"}


def _temp48(raw):
    return "0x%02X invalid" % raw if raw >= 0xFD else "%d C" % (raw - 48)


def decode_rdme_frame(can_id, data):
    """Decode one RDME TX frame (none of them carry a CRC [C])."""
    d = OrderedDict()
    d["raw"] = hexstr(data)
    n = len(data)
    if can_id == 0x0A9 and n >= 5:
        st = get_bits(data, 0, 4)
        d["engine_state[C]"] = "%d (%s)" % (st, RDME_ENGINE_STATES.get(st, "?"))
        tq = get_bits(data, 4, 12)
        # bits 4-15: actual torque, 0.1 Nm/bit -200 Nm (log 0x776 = -9.0 Nm) [C Pass 2]
        d["torque[C]"] = "invalid" if tq >= 0xFFD else "%+.1f Nm" % ((tq - 2000) * 0.1)
        d["b2_status"] = "0x%02X" % data[2]
        rpm = get_bits(data, 24, 12)
        # bits 24-35: engine speed, 2.5 rpm/bit -1000 rpm (log 0x190 = 0 rpm) [C]
        d["rpm[C]"] = "invalid" if rpm >= 0xFFD else "%.1f rpm" % (rpm * 2.5 - 1000)
        if n >= 7:
            w = get_bits(data, 40, 16)
            d["word56"] = "SNA" if w == 0xFFFF else "%d" % w
    elif can_id == 0x2C0 and n >= 7:
        # TorqueMax / TorqueMin 0.5 Nm/bit -1023.5 Nm [C Pass 2 correction]
        tmax = get_bits(data, 0, 12)
        tmin = get_bits(data, 12, 12)
        d["torque_max[C]"] = "%+.1f Nm" % (tmax * 0.5 - 1023.5)
        d["torque_min[C]"] = "%+.1f Nm" % (tmin * 0.5 - 1023.5)
        d["speed_limit[C]"] = "%d rpm" % (data[3] * 40)        # 40 rpm/bit [C]
        d["b4_status"] = "0x%02X" % data[4]
        d["coolant[C]"] = _temp48(data[6])                      # 1 degC/bit -48 [C]
    elif can_id == 0x2EC and n >= 2:
        v = get_bits(data, 0, 12)
        d["value12[C]"] = "0x%03X (clamped max 0xFFC)" % v
    elif can_id == 0x2B0 and n >= 4:
        d["engine_temp[C]"] = _temp48(data[0])
        d["coolant_or_oil[C/I]"] = _temp48(data[1])
        d["temp_b2"] = _temp48(data[2])
        d["b3_raw"] = "0x%02X" % data[3]
    elif can_id == 0x2A1 and n >= 5:
        d["flags"] = "%d/%d/%d/%d" % (get_bits(data, 0, 2), get_bits(data, 6, 2),
                                     get_bits(data, 32, 2), get_bits(data, 34, 2))
        d["field2_5"] = "%d" % get_bits(data, 2, 4)
        d["field8_19"] = "%d" % get_bits(data, 8, 12)
        d["field20_31"] = "%d" % get_bits(data, 20, 12)
    elif can_id == 0x102 and n >= 2:
        d["event_state"] = "%d" % get_bits(data, 12, 2)
    elif can_id == 0x3D2 and n >= 1:
        d["wake_status"] = "%d" % get_bits(data, 2, 2)
    return d


def decode_rdme_rx_command(can_id, data):
    """Extra RDME-side decoding of command frames (0x2E3, 0x19B, 0x0AA byte 3, 0x0D9, 0x12F)."""
    d = OrderedDict()
    if can_id == 0x2E3 and len(data) >= 4:
        d["crc"] = "OK" if check_crc(data, 0, 0x7E, 8) else "BAD"
        d["alive"] = "%d" % (data[1] & 0x0F)
        m = get_bits(data, 20, 4)
        d["eng_mode[C]"] = "%d (%s)" % (m, RDME_ENG_MODES.get(m, "SNA" if m == 0xF else "?"))
        sp = data[3]
        d["eng_speed_sp[C]"] = "SNA" if sp >= RDME_ENG_SPEED_SNA_MIN else "%d rpm" % (sp * 40)
    elif can_id == 0x19B and len(data) >= 4:
        d["crc"] = "OK" if check_crc(data, 0, 0xFB, 8) else "BAD"
        d["alive"] = "%d" % (data[1] & 0x0F)
        c = data[3] & 0x0F
        d["crash[C]"] = "0x%X (%s)" % (c, RDME_CRASH_NAMES.get(c, "?"))
    elif can_id == 0x0AA and len(data) >= 4:
        b3 = data[3]
        d["rdme_eng_torque_b3[C]"] = "SNA" if b3 >= RDME_ENG_TORQUE_SNA_MIN else \
            "%+d Nm (0x%02X)" % (rdme_eng_torque_raw_to_nm(b3), b3)
    elif can_id == 0x0D9 and len(data) >= 4:
        d["crc"] = "OK" if check_crc(data, 0, 0x43, 8) else "BAD"
        m = get_bits(data, 28, 4)
        d["mode_nibble[C]"] = "0x%X%s" % (m, " (ZEROES 0x0AA torque demand!)" if m == RDME_D9_MODE_ZEROES_TORQUE else "")
    return d


# ---- target / frame selection ------------------------------------------------

def target_of(args):
    return getattr(args, "target", "reme") or "reme"


def rdme_active(args):
    return target_of(args) in ("rdme", "both")


def select_rdme_frames(args):
    """Which RDME-side frames to send for --target rdme (returns a list of IDs)."""
    target = target_of(args)
    if target == "both":
        ids = set()
    else:
        ids = set(RDME_MINIMAL_IDS if getattr(args, "minimal", False) else RDME_DEFAULT_IDS)
    known = set(RDME_ALL_IDS)
    if args.frames and target == "rdme":
        ids = set(RDME_MINIMAL_IDS)
        for tok in args.frames.split(","):
            v = parse_id(tok)
            if v in known:
                ids.add(v)
            elif v != "nm":
                raise CommandError("--frames: unknown RDME frame %s" % tok)
    for tok in (args.disable_frame or []):
        for part in tok.split(","):
            v = parse_id(part)
            if v in RDME_MINIMAL_IDS and target == "rdme":
                raise CommandError("0x%03X is a required RDME frame [C]; refusing to disable" % v)
            ids.discard(v)
    for tok in (args.enable_frame or []):
        for part in tok.split(","):
            v = parse_id(part)
            if v in known:
                ids.add(v)
    if target == "both":
        # In 'both' the REME selection decides the shared frames; add the RDME-only ones.
        ids |= {0x19B} if getattr(args, "minimal", False) else {0x19B, 0x2CA}
        for tok in (args.disable_frame or []):
            for part in tok.split(","):
                ids.discard(parse_id(part))
        ids |= {0x2E3}     # the RDME engine command must always be present in 'both'
    return [i for i in RDME_ALL_IDS if i in ids]


# ---- buses: single adapter vs two adapters -----------------------------------

def ptcan_channel_of(args):
    return getattr(args, "ptcan_channel", None)


def open_ptcan_bus(args, listen_only):
    """Open the optional second adapter for PT-CAN (--ptcan-channel)."""
    if args.dry_run:
        return DryBus(None, 1.0)
    import can
    kwargs = dict(interface=args.interface, channel=args.ptcan_channel)
    if args.interface == "socketcan":
        kwargs["bitrate"] = args.bitrate
        if listen_only:
            kwargs["listen_only"] = True
    try:
        return can.Bus(**kwargs)
    except Exception as e:  # noqa: BLE001
        kwargs.pop("listen_only", None)
        try:
            return can.Bus(**kwargs)
        except Exception as e2:  # noqa: BLE001
            e = e2
        sys.exit("Could not open PT-CAN %s %s: %s" % (args.interface, args.ptcan_channel, e))


class BusLink:
    """One or two CAN buses.

    Single adapter (default): everything goes out on --channel (PT-CAN and
    PT-CAN2 bridged, or only one bus wired).
    Two adapters (--ptcan-channel): PT-CAN2 frames go out on --channel and
    PT-CAN frames on --ptcan-channel. REME frames always use --channel.
    """

    def __init__(self, main, can_mod, ptcan=None, target="reme"):
        self.main = main
        self.can_mod = can_mod
        self.ptcan = ptcan
        self.target = target

    def buses_for(self, can_id):
        if self.ptcan is None or self.target == "reme":
            return [self.main]
        if self.target == "both" and can_id in RDME_BOTH_BUS_IDS:
            return [self.main, self.ptcan]
        if RDME_FRAME_BUS.get(can_id) == RDME_PTCAN:
            return [self.ptcan]
        return [self.main]

    def send(self, can_id, data):
        for b in self.buses_for(can_id):
            bus_send(b, self.can_mod, can_id, data)

    def shutdown(self):
        self.main.shutdown()
        if self.ptcan is not None:
            self.ptcan.shutdown()


def open_link(args, listen_only):
    bus, can_mod = open_bus(args, listen_only)
    ptcan = None
    if ptcan_channel_of(args) and rdme_active(args):
        ptcan = open_ptcan_bus(args, listen_only)
    return BusLink(bus, can_mod, ptcan, target_of(args))


# ---- RDME interactive commands ----------------------------------------------

RDME_HELP = """RDME commands (--target rdme|both):
  engmode <0..5|off|standby|start|run|stop|estop>
                         0x2E3 EngineModeReq; 2=start and 3=run need --allow-engine-start
  engspeed <rpm>         0x2E3 speed setpoint, 40 rpm/bit (only acts below 1500 rpm [C])
  engtorque <Nm>         0x0AA byte 3 engine torque demand, Nm = raw - 126 (0x7E = 0 Nm)
  crash <ok|cut>         0x19B B3[0:3] = 5 normal / A fuel cut (latched until KL15 off)
  rdmezero               engine mode 4 (controlled stop), torque 0 Nm, speed 0 rpm
"""


def handle_rdme_command(line, rdme, messages):
    """Handle an RDME command. Returns True if the line was an RDME command."""
    parts = line.strip().lower().split()
    if not parts or parts[0] not in ("engmode", "engspeed", "engtorque", "crash", "rdmezero"):
        return False
    cmd = parts[0]
    try:
        if cmd == "engmode" and len(parts) == 2:
            m = rdme.set_eng_mode(parts[1])
            messages.append("RDME engine mode -> %d (%s)" % (m, RDME_ENG_MODES[m]))
            if m in RDME_ENG_START_MODES:
                messages.append("NOTE: fuel injection / ignition enabled by the RDME; REME must crank [C]")
        elif cmd == "engspeed" and len(parts) == 2:
            actual = rdme.set_eng_speed(float(parts[1]))
            messages.append("RDME speed setpoint -> %d rpm (raw %d, 40 rpm/bit)" % (actual, rdme.eng_speed_raw))
            if actual > RDME_ENG_SPEED_LOWBAND_RPM:
                messages.append("NOTE: the 0x2E3 speed setpoint only acts below 1500 rpm; above idle "
                                "power is commanded with engtorque (0x0AA byte 3) [C Pass 2]")
        elif cmd == "engtorque" and len(parts) == 2:
            rdme.set_eng_torque(float(parts[1]))
            messages.append("RDME torque demand -> %+d Nm (0x0AA byte 3 = 0x%02X)"
                            % (rdme.eng_torque_nm, rdme.eng_torque_raw))
        elif cmd == "crash" and len(parts) == 2:
            c = rdme.set_crash(parts[1])
            messages.append("0x19B crash status -> 0x%X (%s)" % (c, RDME_CRASH_NAMES[c]))
        elif cmd == "rdmezero":
            rdme.eng_mode = 4
            rdme.eng_speed_raw = 0
            rdme.eng_torque_raw = RDME_ENG_TORQUE_ZERO_RAW
            messages.append("RDME: engine mode 4 (controlled stop), torque 0 Nm, speed 0 rpm")
        else:
            messages.append("bad RDME command: %s (type 'help')" % line.strip())
    except CommandError as e:
        messages.append("REFUSED: %s" % e)
    except ValueError:
        messages.append("bad number in: %s" % line.strip())
    return True


def rdme_summary(rdme, ids, link):
    bus = "single adapter (--channel carries all frames)" if link.ptcan is None else \
        "two adapters (PT-CAN2 on --channel, PT-CAN on --ptcan-channel)"
    return ("RDME: engmode=%d (%s)  engspeed=%d rpm  engtorque=%+d Nm (0x0AA b3=0x%02X)  crash=0x%X (%s)\n"
            "      RDME frames: %s   %s   clamps[BENCH]: engspeed<=%d rpm, engtorque<=%.0f Nm%s"
            % (rdme.eng_mode, RDME_ENG_MODES[rdme.eng_mode], rdme.eng_speed_rpm, rdme.eng_torque_nm,
               rdme.eng_torque_raw, rdme.crash, RDME_CRASH_NAMES[rdme.crash],
               " ".join("%03X" % i for i in ids), bus,
               rdme.max_eng_speed_rpm, rdme.max_eng_torque_nm,
               "" if rdme.allow_engine_start else "  (start/run locked)"))


def render_rdme_status(status, title, tx_info=None, target="rdme"):
    """Status screen for --target rdme|both: REME screen plus RDME telemetry."""
    base = render_status(status, title, tx_info=None)
    lines = base.split("\n")
    extra = ["", "RDME -> bus (no CRC on RDME TX frames [C]):"]
    seen = False
    with status.lock:
        for cid in RDME_TX_IDS:
            if cid in status.rdme_latest:
                seen = True
                t, data, dec = status.rdme_latest[cid]
                extra.append("  %03X  %s" % (cid, "  ".join("%s=%s" % kv for kv in dec.items())))
        cmds = [(cid, status.latest[cid]) for cid in (0x2E3, 0x19B, 0x0AA, 0x0D9) if cid in status.latest]
    if not seen:
        extra.append("  (no RDME frames received yet)")
    if cmds:
        extra.append("RDME command frames seen:")
        for cid, (t, data, dec, dr) in cmds:
            x = decode_rdme_rx_command(cid, data)
            if x:
                extra.append("  %03X %s  %s" % (cid, dr, "  ".join("%s=%s" % kv for kv in x.items())))
    # Put the RDME block before the TX info block.
    out = "\n".join(lines + extra)
    if tx_info:
        out += "\n\n" + tx_info
    return out


# ---- RDME listen / transmit loops -------------------------------------------

def _start_receivers(link, status, logger):
    rxs = [Receiver(link.main, status, logger)]
    if link.ptcan is not None:
        rxs.append(Receiver(link.ptcan, status, logger))
    for r in rxs:
        r.start()
    return rxs


def _stop_receivers(rxs):
    for r in rxs:
        r.running = False
    for r in rxs:
        r.join(timeout=1)


def run_listen_rdme(args):
    link = open_link(args, listen_only=True)
    status = Status()
    logger = CsvLogger(args.log) if args.log else None
    rxs = _start_receivers(link, status, logger)
    t_end = time.monotonic() + args.duration if args.duration else None
    title = "%s bench tool - LISTEN ONLY (nothing transmitted)" % target_of(args).upper()
    try:
        last = 0
        while not STOP.is_set() and (t_end is None or time.monotonic() < t_end):
            b = link.main
            if isinstance(b, DryBus) and b.replay and b.idx >= len(b.replay):
                time.sleep(0.05)
                break
            if time.monotonic() - last >= args.refresh:
                print_screen(render_rdme_status(status, title))
                last = time.monotonic()
            time.sleep(0.02)
    finally:
        _stop_receivers(rxs)
        link.shutdown()
        if logger:
            logger.close()
    print_screen(render_rdme_status(status, title.replace("LISTEN ONLY (nothing transmitted)", "LISTEN finished")),
                 clear=False)


def make_rdme_state(args):
    rdme = RdmeState(getattr(args, "max_eng_speed", DEFAULT_MAX_ENG_SPEED_RPM),
                     getattr(args, "max_eng_torque_nm", DEFAULT_MAX_ENG_TORQUE_NM),
                     getattr(args, "allow_engine_start", False))
    if getattr(args, "eng_mode", None) is not None:
        rdme.set_eng_mode(args.eng_mode)
    if getattr(args, "eng_speed", None) is not None:
        rdme.set_eng_speed(args.eng_speed)
    return rdme


def _send_due(link, frames, status, logger, messages=None):
    for cid, data in frames:
        try:
            link.send(cid, data)
        except Exception as e:  # noqa: BLE001
            if messages is not None:
                messages.append("send error: %s" % e)
            else:
                print("send error during safe stop:", e)
        dec = status.observe(time.monotonic(), cid, data, "TX")
        if logger:
            logger.write("TX", cid, data, dec)


def rdme_safe_shutdown(link, rsched, sched, status, logger, args, activation, rdme):
    """RDME clean stop: Controlled Stop (4) for the first half of the hold
    window, then Off (0) for the second half; torque demand 0 Nm, speed 0 rpm.
    REME setpoints (in 'both') are zeroed exactly as the REME tool does."""
    activation.steps.clear()
    if sched is not None:
        sched.state.reset_safe()
    rdme.eng_torque_raw = RDME_ENG_TORQUE_ZERO_RAW
    rdme.eng_speed_raw = 0
    rdme.crash = RDME_CRASH_OK
    rsched.reme_state.rdme_b3 = rdme.eng_torque_raw
    hold = max(0.0, args.shutdown_hold)
    print("\nRDME SAFE STOP: 0x2E3 EngineModeReq -> 4 (Controlled Stop), then 0 (Off); "
          "engtorque -> 0 Nm (0x0AA byte 3 = 0x7E), engspeed -> 0 rpm, 0x19B crash -> OK.")
    if sched is not None:
        print("REME SAFE STOP: 0x0AA byte0 -> 00, byte1 -> FC, torque -> 0.0 Nm, speed -> 0 rpm, mode -> 0.")
    print("Holding for %.1f s..." % hold)
    t0 = time.monotonic()
    last = 0
    while time.monotonic() - t0 < hold:
        el = time.monotonic() - t0
        rdme.eng_mode = 4 if el < hold / 2.0 else 0
        now_ms = time.monotonic() * 1000.0
        frames = sched.due(now_ms) if sched is not None else []
        frames += rsched.due(now_ms)
        _send_due(link, frames, status, logger)
        if time.monotonic() - last > 0.5:
            print("  RDME mode %d (%s); %s" % (rdme.eng_mode, RDME_ENG_MODES[rdme.eng_mode], status.hv_line()))
            last = time.monotonic()
        time.sleep(0.001)
    print("Safe stop finished (RDME mode %d). " % rdme.eng_mode + status.hv_line())


def run_tx_rdme(args, interactive):
    target = target_of(args)
    rdme_ids = select_rdme_frames(args)
    state = CommandState(args.max_speed, args.max_torque_nm, args.allow_mode_req,
                         args.max_pos_limit_nm, args.max_neg_limit_nm,
                         kl15_on=not args.kl15_off)
    state.set_speed(args.speed_rpm)
    rdme = make_rdme_state(args)
    state.rdme_b3 = rdme.eng_torque_raw      # 0x0AA byte 3 = 0x7E (0 Nm) for the RDME
    rsched = RdmeScheduler(rdme, state, rdme_ids, target)

    sched = None
    enabled, nm = [], False
    if target == "both":
        enabled, nm = select_frames(args)
        # The RDME scheduler owns 0x2E3 (engine command), 0x0AA and 0x12F so each
        # frame is sent by exactly one scheduler with one alive counter.
        reme_ids = [i for i in enabled if i not in (0x2E3, 0x0AA, 0x12F)]
        sched = TxScheduler(state, reme_ids, nm)
        for shared in (0x0AA, 0x12F):
            if shared in enabled and shared not in rsched.enabled:
                rsched.enabled.append(shared)

    activation = Activation()
    print("=" * 72)
    print("%s bench tool - TRANSMIT mode (%s)%s" % (target.upper(), "interactive" if interactive else "wake",
                                                  "  [DRY RUN]" if args.dry_run else ""))
    print("RDME starts safe: engine mode %d (%s), speed setpoint 0 rpm, torque demand 0 Nm "
          "(0x0AA byte 3 = 0x7E), crash status OK (0x5)." % (rdme.eng_mode, RDME_ENG_MODES[rdme.eng_mode]))
    print("KL15 via 0x12F byte 2 low nibble: %s. Wire discrete 15WUP as well (OR'ed with CAN KL15 [C])."
          % ("OFF (--kl15-off)" if args.kl15_off else "ON (0xA, e.g. 0x8A)"))
    print("0x0D9 is NOT sent by default (mode nibble 0xC would zero the 0x0AA torque demand [C]).")
    print("Engine start/run (engmode 2/3): %s" % ("ALLOWED (--allow-engine-start)" if rdme.allow_engine_start
                                                else "locked; add --allow-engine-start"))
    print("RDME frames: %s" % " ".join("%03X" % i for i in rsched.enabled))
    if sched is not None:
        print("REME frames: %s%s" % (" ".join("%03X" % i for i in sched.enabled), " +NM" if nm else ""))
    print("Bus: %s" % ("two adapters, PT-CAN2 on %s, PT-CAN on %s" % (args.channel, args.ptcan_channel)
                      if ptcan_channel_of(args) else "single adapter %s (all frames)" % args.channel))
    print("Rotating machinery and fuel: keep clear. Sequence not yet validated on hardware.")
    print("=" * 72)
    if interactive:
        if target == "both":
            print(HELP_INTERACTIVE)
        else:
            print("Commands: kl15 <on|off>, status, help, zero, quit (+ RDME commands below)")
        print(RDME_HELP)

    link = open_link(args, listen_only=False)
    status = Status()
    logger = CsvLogger(args.log) if args.log else None
    rxs = _start_receivers(link, status, logger)
    messages = deque(maxlen=6)
    t_end = time.monotonic() + args.duration if args.duration else None
    last_draw = 0
    stdin_ok = interactive and (not args.dry_run or sys.stdin.isatty())
    keep_running = True
    try:
        while keep_running and not STOP.is_set() and (t_end is None or time.monotonic() < t_end):
            now = time.monotonic()
            activation.tick(now)
            state.rdme_b3 = rdme.eng_torque_raw
            frames = sched.due(now * 1000.0) if sched is not None else []
            frames += rsched.due(now * 1000.0)
            _send_due(link, frames, status, logger, messages)
            if interactive and stdin_ok:
                r, _, _ = select.select([sys.stdin], [], [], 0)
                if r:
                    line = sys.stdin.readline()
                    if line == "":
                        keep_running = False
                    elif handle_rdme_command(line, rdme, messages):
                        pass
                    elif target == "rdme" and line.strip().lower() in ("zero", "standby"):
                        rdme.eng_mode = 4
                        rdme.eng_speed_raw = 0
                        rdme.eng_torque_raw = RDME_ENG_TORQUE_ZERO_RAW
                        messages.append("RDME zero: engine mode 4 (controlled stop), torque 0 Nm, speed 0 rpm")
                    elif target == "rdme" and line.strip().lower().split()[:1] in (["kl15"], ["status"], ["help"], ["?"], ["quit"], ["exit"], ["q"], ["stop"]):
                        word = line.strip().lower().split()
                        if word[0] in ("help", "?"):
                            messages.append(RDME_HELP)
                        elif not handle_command(line, state, activation, messages):
                            keep_running = False
                    elif target == "rdme":
                        messages.append("unknown command for --target rdme: %s (type 'help')" % line.strip())
                    else:
                        if not handle_command(line, state, activation, messages):
                            keep_running = False
                        if line.strip().lower() in ("zero", "standby"):
                            rdme.eng_mode = 4
                            rdme.eng_speed_raw = 0
                            rdme.eng_torque_raw = RDME_ENG_TORQUE_ZERO_RAW
                            messages.append("RDME zero: engine mode 4 (controlled stop), torque 0 Nm, speed 0 rpm")
            if now - last_draw >= args.refresh:
                title = "%s bench tool - %s%s" % (target.upper(), "INTERACTIVE TX" if interactive else "WAKE TX (safe idle)",
                                                 "  [DRY RUN]" if args.dry_run else "")
                info = rdme_summary(rdme, rsched.enabled, link)
                if target == "both":
                    info = tx_summary(state, enabled, nm) + "\n" + info
                if interactive:
                    info += "\nType 'help' for commands."
                if messages:
                    info += "\n" + "\n".join(messages)
                if args.dry_run and isinstance(link.main, DryBus):
                    n = len(link.main.sent) + (len(link.ptcan.sent) if isinstance(link.ptcan, DryBus) else 0)
                    info += "\nDry run: %d frames would have been sent." % n
                print_screen(render_rdme_status(status, title, info))
                last_draw = now
            time.sleep(0.001)
    finally:
        rdme_safe_shutdown(link, rsched, sched, status, logger, args, activation, rdme)
        _stop_receivers(rxs)
        link.shutdown()
        if logger:
            logger.close()
        if args.dry_run and isinstance(link.main, DryBus):
            n = len(link.main.sent) + (len(link.ptcan.sent) if isinstance(link.ptcan, DryBus) else 0)
            print("Dry run finished: %d frames generated in total." % n)


if __name__ == "__main__":
    sys.exit(main())
