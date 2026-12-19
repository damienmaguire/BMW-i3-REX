#!/usr/bin/env python3
"""
reme_dash.py - browser dashboard for bench-running the BMW i3 (I01) REME
(Range Extender Motor Electronics) and RDME (Range Extender DME).

It serves a small dark "workshop" web page (styled like oi-dash) from a
local web server and shows live gauges, scrolling graphs, a CAN frame
inspector and safety-gated bench controls.

ALL CAN PROTOCOL WORK IS DONE BY reme_bench.py
---------------------------------------------
This file does not contain any CRC, alive-counter, bit-packing or scaling
code of its own. It imports reme_bench and reuses:
  * CommandState / RdmeState    - command values with all safety clamps
  * TxScheduler / RdmeScheduler - periodic frames, alive counters, CRCs
  * Status + decode_* functions - decoding of every received frame
  * BusLink                     - one or two CAN adapters
so the dashboard always sends and decodes exactly what the CLI tool does.

SAFETY
------
* Starts in LISTEN-ONLY: nothing is transmitted until you press ARM TX.
* In listen-only the CAN adapter is opened in listen-only mode where the
  driver supports it (second safety net, same as reme_bench.py).
* Every command change is refused while listen-only.
* Inverter mode 5 (active torque) needs the "unlock" tick box.
* Engine Start/Run (2/3) needs the "unlock engine start" tick box.
* E-STOP / SAFE ZERO always works: REME limits/torque/speed/mode -> 0 and
  RDME Controlled Stop (4) -> Off (0), torque 0 Nm, speed 0 rpm.
* Closing the dashboard (Ctrl-C) while armed runs the same safe-stop hold
  as reme_bench.py before the bus is closed.
* --demo and --replay never touch CAN hardware.
"""

import argparse
import csv
import io
import json
import math
import os
import signal
import sys
import threading
import time
import webbrowser
from collections import OrderedDict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

# The bench tool lives next to this file; import it from there whatever the
# current working directory is.
HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import reme_bench as rb  # noqa: E402

STATIC_DIR = os.path.join(HERE, "dash_static")
HISTORY_SECONDS = 130.0      # how much graph history the server keeps
HISTORY_STEP_S = 0.1         # one graph sample every 100 ms
RECORD_LIMIT = 400000        # most CAN frames kept in memory for CSV export


class DashError(Exception):
    """A control request that was refused (safety gate or bad value)."""

    def __init__(self, message, code=409):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# Small helpers that turn reme_bench's decoded text back into numbers.
# The decoding itself (bit positions, scalings, invalid markers) is done by
# reme_bench; here we only read the number out of its text, so no CAN math
# is repeated in this file.
# ---------------------------------------------------------------------------

def num(text):
    """First number in a decoded text such as '+12.4 Nm', or None if the
    text says the value is invalid / a sentinel / missing."""
    if text is None:
        return None
    s = str(text)
    low = s.lower()
    if "invalid" in low or "sna" in low or "sentinel" in low:
        return None
    tok = ""
    for ch in s:
        if ch.isdigit() or (ch in "+-" and not tok) or (ch == "." and tok and "." not in tok):
            tok += ch
        elif tok:
            break
    try:
        return float(tok)
    except ValueError:
        return None


def lead_int(text):
    """Leading integer of texts like '5 (Active Torque Control)'."""
    if text is None:
        return None
    s = str(text).strip()
    try:
        return int(s.split()[0].rstrip(","))
    except (ValueError, IndexError):
        return None


def meaning(text):
    """Text inside the brackets of '5 (Active Torque Control)'."""
    if text is None:
        return ""
    s = str(text)
    if "(" in s and ")" in s:
        return s[s.index("(") + 1:s.rindex(")")]
    return s


def fault_field(dec, name):
    """Pick one 'name=...' item out of the 'faults' text made by decode_faults."""
    for part in str(dec.get("faults", "")).split(", "):
        if part.startswith(name + "="):
            return part[len(name) + 1:]
    return None


# ---------------------------------------------------------------------------
# Demo mode: pretend REME / RDME that answer the dashboard's commands.
# ---------------------------------------------------------------------------
# The demo builds the frames the real units send and hands them to the same
# reme_bench Status object, so every displayed value goes through the real
# decoders. Values are placed with reme_bench's own bit helpers and scalings.

class DemoPlant:
    """Simple simulated bench: REME motor + RDME engine on one pretend bus."""

    def __init__(self):
        self.t0 = time.monotonic()
        self.last = self.t0
        self.next_due = {}
        self.alive_29d = rb.AliveCounter()
        self.alive_3c4 = rb.AliveCounter()
        # simulated physical state
        self.hv = 0.0
        self.speed = 0.0
        self.torque = 0.0
        self.stator = 21.0
        self.igbt = 24.0
        self.eng_rpm = 0.0
        self.eng_torque = 0.0
        self.coolant = 19.0
        self.crash_latched = False

    @staticmethod
    def _approach(value, goal, dt, tau):
        """Move 'value' a little closer to 'goal' (first-order lag)."""
        return value + (goal - value) * min(1.0, dt / tau)

    def step(self, dash, now):
        """Advance the simulation and return the frames due since last call."""
        dt = max(0.0, min(0.5, now - self.last))
        self.last = now
        armed = dash.armed
        st, rd = dash.state, dash.rdme
        target = dash.target
        reme_on = armed and target in ("reme", "both")
        rdme_on = armed and target in ("rdme", "both")
        kl15 = (st.veh_nibble == rb.KL15_ON_NIBBLE) if armed else True

        # ---- HV DC link: comes up when we transmit with KL15 on ----------
        hv_goal = 358.0 if (armed and kl15) else 0.0
        self.hv = self._approach(self.hv, hv_goal, dt, 1.2 if hv_goal else 2.5)
        hv_ok = self.hv >= rb.HV_ENABLE_ON_V

        # ---- REME motor ---------------------------------------------------
        pos_lim = rb.pos_limit_raw_to_nm(st.pos_limit_raw)
        neg_lim = rb.neg_limit_raw_to_nm(st.neg_limit_raw)
        active = reme_on and kl15 and hv_ok and st.mode_req == 5
        if active:
            tq_goal = st.torque_nm
            # the speed loop pulls towards the speed setpoint [I Pass 5]
            tq_goal += max(-15.0, min(15.0, (st.speed_rpm - self.speed) * 0.05))
            # torque limits from 0x0AA byte 0 / byte 1
            tq_goal = max(neg_lim, min(pos_lim, tq_goal))
        else:
            tq_goal = 0.0
        self.torque = self._approach(self.torque, tq_goal, dt, 0.15)
        if active:
            self.speed += self.torque * 60.0 * dt          # light bench inertia
            self.speed -= self.speed * 0.6 * dt             # drag
        else:
            self.speed -= self.speed * 0.8 * dt             # freewheel coast-down
        if abs(self.speed) < 0.5 and not active:
            self.speed = 0.0

        if not reme_on or not kl15:
            inv_state = 0xD if self.hv < rb.HV_DISCHARGE_DONE_V else 0x0
        elif self.hv > rb.HV_DISCHARGE_DONE_V and not hv_ok:
            inv_state = 0xC                                  # active discharge
        elif active:
            inv_state = 0x5
        else:
            inv_state = 0x0
        # electrical power P = torque * angular speed; current = P / HV
        current = self.torque * self.speed / 9.5493 / max(self.hv, 50.0)
        power_kw = self.hv * current / 1000.0
        self.stator = self._approach(self.stator, 21.0 + abs(self.torque) * 1.5 + abs(self.speed) / 150.0, dt, 20)
        self.igbt = self._approach(self.igbt, 24.0 + abs(current) * 0.8, dt, 8)

        # ---- RDME engine --------------------------------------------------
        if rd.crash == rb.RDME_CRASH_CUT:
            self.crash_latched = True
        if not kl15:
            self.crash_latched = False          # crash latched until KL15 off [C]
        mode = rd.eng_mode if rdme_on else 0
        if self.crash_latched or not kl15:
            rpm_goal, state = 0.0, 0
        elif mode == 2:
            rpm_goal, state = 1250.0, 2
        elif mode == 3:
            rpm_goal, state = 1300.0 + rd.eng_torque_nm * 60.0, 3
            if rd.eng_speed_rpm and rd.eng_speed_rpm < rb.RDME_ENG_SPEED_LOWBAND_RPM:
                rpm_goal = max(rpm_goal, rd.eng_speed_rpm)
        elif mode == 1:
            rpm_goal, state = 0.0, 1
        elif mode == 4:
            rpm_goal, state = 0.0, 4
        elif mode == 5:
            rpm_goal, state = 0.0, 5
        else:
            rpm_goal, state = 0.0, 0
        if state == 2 and self.eng_rpm > 1100:
            state = 3                            # cranking finished -> running
        self.eng_rpm = self._approach(self.eng_rpm, rpm_goal, dt, 0.8)
        if state == 3:
            etq_goal = -(8.0 + rd.eng_torque_nm)          # engine drives the generator
        elif state == 2:
            etq_goal = -15.0
        else:
            etq_goal = 0.0
        self.eng_torque = self._approach(self.eng_torque, etq_goal, dt, 0.4)
        self.coolant = self._approach(self.coolant, 19.0 + (70.0 if self.eng_rpm > 500 else 0.0), dt, 60)

        # ---- build the frames that are due --------------------------------
        out = []
        t = now - self.t0
        wob = math.sin(t * 1.7)

        def due(key, period):
            n = self.next_due.get(key)
            if n is None or now >= n:
                self.next_due[key] = now + period if n is None or now - n > period else n + period
                return True
            return False

        if due(0x29C, 0.1):
            f = bytearray(8)
            f = bytearray(rb.set_bits(f, 0, 12, int(round(self.hv))))          # 1 V/LSB
            f = bytearray(rb.set_bits(f, 12, 12, 300))
            f = bytearray(rb.set_bits(f, 24, 12, 300))
            out.append((0x29C, bytes(f)))
        if due(0x0A8, 0.01):
            f = bytearray(8)
            f = bytearray(rb.set_bits(f, 0, 12, 0x2D1))
            f = bytearray(rb.set_bits(f, 24, 16, int(round(self.speed)) + rb.SPEED_OFFSET))
            f = bytearray(rb.set_bits(f, 40, 12, max(0, int(round(power_kw / 0.1)) + 1000)))
            f = bytearray(rb.set_bits(f, 52, 4, 0xD))                          # hardcoded 0xD [C]
            f[7] = max(0, min(0xFC, int(round(self.hv / 2.0))))     # 2 V/LSB
            out.append((0x0A8, bytes(f)))
        if due(0x0CD, 0.01):
            f = bytearray(8)
            f = bytearray(rb.set_bits(f, 16, 12, rb.torque_nm_to_raw(self.torque)))
            out.append((0x0CD, bytes(f)))
        if due(0x29D, 0.1):
            f = bytearray(8)
            f[0] = int(round(self.stator)) + 48
            f = bytearray(rb.set_bits(f, 8, 4, inv_state))
            f = bytearray(rb.set_bits(f, 12, 12, max(0, int(round(current / 0.2)) + 2048)))
            f[3] = int(round(self.igbt)) + 48
            f = bytearray(rb.set_bits(f, 32, 12, rb.torque_nm_to_raw(self.torque)))
            f[6] = (self.alive_29d.next() << 4) | 0x0               # status nibble 0 = OK
            pos, did, length = rb.ID_29D_CRC
            out.append((0x29D, rb.put_crc(f, pos, did, length)))
        if due(0x29B, 0.1):
            out.append((0x29B, bytes(8)))
        if due(0x3C4, 0.96):
            f = bytearray(8)
            f[0] = self.alive_3c4.next()
            out.append((0x3C4, bytes(f)))
        if due(0x0A9, 0.1):
            f = bytearray(8)
            f = bytearray(rb.set_bits(f, 0, 4, state))
            f = bytearray(rb.set_bits(f, 4, 12, int(round(self.eng_torque / 0.1)) + 2000))
            f = bytearray(rb.set_bits(f, 24, 12, int(round((self.eng_rpm + 1000) / 2.5))))
            out.append((0x0A9, bytes(f)))
        if due(0x2C0, 0.1):
            f = bytearray(8)
            tmax = 60.0 if state == 3 else 20.0
            f = bytearray(rb.set_bits(f, 0, 12, int(round((tmax + 1023.5) / 0.5))))
            f = bytearray(rb.set_bits(f, 12, 12, int(round((-40.0 + 1023.5) / 0.5))))
            f[3] = 4500 // rb.RDME_ENG_SPEED_RPM_PER_BIT
            f[6] = int(round(self.coolant)) + 48
            out.append((0x2C0, bytes(f)))
        if due(0x2EC, 2.0):
            f = bytearray(8)
            f = bytearray(rb.set_bits(f, 0, 12, 0x123))
            out.append((0x2EC, bytes(f)))
        if due(0x2B0, 0.1):
            c = int(round(self.coolant)) + 48
            out.append((0x2B0, bytes([c, c - 2, 0x50, 0])))
        return out


# ---------------------------------------------------------------------------
# Replay mode: plays a CSV log back in real time, looping at the end.
# ---------------------------------------------------------------------------

class ReplaySource:
    def __init__(self, path, speed=1.0):
        self.path = path
        self.frames = list(rb.read_can_csv(path))
        if not self.frames:
            raise SystemExit("Replay file has no readable CAN frames: %s" % path)
        self.speed = speed if speed > 0 else 1.0
        self.idx = 0
        self.start = time.monotonic()
        self.t0 = self.frames[0][0]
        self.loops = 0

    def poll(self, now):
        out = []
        while self.idx < len(self.frames):
            t, cid, data = self.frames[self.idx]
            if self.start + (t - self.t0) / self.speed > now:
                break
            out.append((cid, data))
            self.idx += 1
        if self.idx >= len(self.frames):
            # start again from the beginning
            self.idx = 0
            self.start = now
            self.t0 = self.frames[0][0]
            self.loops += 1
        return out


# ---------------------------------------------------------------------------
# The dashboard engine: owns the bus, the command states and the safety gates.
# ---------------------------------------------------------------------------

SECONDARY_REME = [0x100, 0x1A1, 0x112, 0x2E3, 0x1D0, 0x192]


class Dash:
    def __init__(self, args):
        self.args = args
        self.lock = threading.RLock()
        self.target = args.target
        self.source = "demo" if args.demo else ("replay" if args.replay else "can")
        self.armed = False
        self.status = rb.Status()
        self.messages = deque(maxlen=8)
        self.events = deque(maxlen=40)

        # command states from reme_bench (they carry every safety clamp)
        self.state = rb.CommandState(args.max_speed, args.max_torque_nm, False,
                                     args.max_pos_limit_nm, args.max_neg_limit_nm,
                                     kl15_on=not args.kl15_off)
        self.rdme = rb.RdmeState(args.max_eng_speed, args.max_eng_torque_nm, False)
        self.state.rdme_b3 = self.rdme.eng_torque_raw if self.target != "reme" else None

        # frame selection (same defaults as the CLI tool)
        self.minimal = bool(args.minimal)
        self.frames_on = self._default_frames()
        self.sched = None
        self.rsched = None

        # buses
        self.link = None
        self.rx_threads = []
        self.bus_error = None
        self.demo = DemoPlant() if self.source == "demo" else None
        self.replay = ReplaySource(args.replay, args.replay_speed) if self.source == "replay" else None

        # E-STOP / disarm sequence: (start_time, disarm_after, hold_seconds)
        self.stop_seq = None
        self.estop_count = 0

        # recording
        self.recording = False
        self.record_rows = deque(maxlen=RECORD_LIMIT)
        self.ring_rows = deque(maxlen=20000)   # always-on recent history for export
        self.record_t0 = time.monotonic()

        # graph history
        self.history = deque()
        self.last_hist = 0.0

        # frame inspector rate tracking
        self.rate_prev = {}
        self.rate_time = time.monotonic()
        self.rates = {}

        self.running = False
        self.thread = None
        self.t_start = time.monotonic()

    # -- helpers -----------------------------------------------------------
    def note(self, text):
        self.messages.append(text)
        self.events.append("%s  %s" % (time.strftime("%H:%M:%S"), text))

    def _default_frames(self):
        """Which optional frames are on, following the reme_bench defaults."""
        on = OrderedDict()
        for cid in SECONDARY_REME:
            on[cid] = rb.TX_FRAMES[cid]["default"]
        on["nm"] = False
        on[0x2CA] = True
        on[0x0D9] = False
        if self.minimal:
            for k in list(on):
                on[k] = False
        return on

    def frame_lists(self):
        """Return (reme_ids, rdme_ids, nm) that would be sent for this target.
        Mirrors reme_bench.select_frames / select_rdme_frames."""
        on = self.frames_on
        reme_ids, rdme_ids, nm = [], [], False
        if self.target in ("reme", "both"):
            reme_ids = [i for i in rb.TX_FRAMES if i in rb.CORE_IDS or on.get(i)]
            nm = bool(on.get("nm"))
        if self.target == "rdme":
            ids = set(rb.RDME_MINIMAL_IDS)
            if not self.minimal:
                ids |= set(rb.RDME_DEFAULT_IDS)
            for i in (0x100, 0x2CA, 0x1A1, 0x0D9):
                if on.get(i):
                    ids.add(i)
                elif i not in rb.RDME_MINIMAL_IDS:
                    ids.discard(i)
            rdme_ids = [i for i in rb.RDME_ALL_IDS if i in ids]
        elif self.target == "both":
            ids = {0x19B, 0x2E3}                 # RDME-only frames in 'both'
            if on.get(0x2CA):
                ids.add(0x2CA)
            for i in (0x1A1, 0x0D9):
                if on.get(i) and i not in reme_ids:
                    ids.add(i)
            rdme_ids = [i for i in rb.RDME_ALL_IDS if i in ids]
        return reme_ids, rdme_ids, nm

    def _build_schedulers(self):
        reme_ids, rdme_ids, nm = self.frame_lists()
        self.sched = None
        self.rsched = None
        if self.target == "reme":
            self.sched = rb.TxScheduler(self.state, reme_ids, nm)
        else:
            self.state.rdme_b3 = self.rdme.eng_torque_raw
            self.rsched = rb.RdmeScheduler(self.rdme, self.state, rdme_ids, self.target)
            if self.target == "both":
                # same split as reme_bench.run_tx_rdme: one sender per frame
                self.sched = rb.TxScheduler(self.state, [i for i in reme_ids if i not in (0x2E3, 0x0AA, 0x12F)], nm)
                for shared in (0x0AA, 0x12F):
                    if shared in reme_ids and shared not in self.rsched.enabled:
                        self.rsched.enabled.append(shared)

    def _rebuild_keep_counters(self):
        """Rebuild schedulers after a frame toggle without resetting alive counters."""
        old_s, old_r = self.sched, self.rsched
        self._build_schedulers()
        for new, old in ((self.sched, old_s), (self.rsched, old_r)):
            if new is not None and old is not None:
                new.counters.update(old.counters)
                new.next_due.update(old.next_due)

    def _due_frames(self, now_ms):
        frames = self.sched.due(now_ms) if self.sched is not None else []
        if self.rsched is not None:
            frames += self.rsched.due(now_ms)
        return frames

    # -- buses -------------------------------------------------------------
    def _open_one(self, can, channel, listen_only):
        a = self.args
        kwargs = dict(interface=a.interface, channel=channel)
        if a.interface == "socketcan":
            kwargs["bitrate"] = a.bitrate
            if listen_only:
                kwargs["listen_only"] = True
        try:
            return can.Bus(**kwargs)
        except Exception:
            if not listen_only:
                raise
            # driver refused listen-only: open normally, we still send nothing
            kwargs.pop("listen_only", None)
            return can.Bus(**kwargs)

    def _open_live(self, listen_only):
        a = self.args
        try:
            import can
        except ImportError:
            self.bus_error = "python-can is not installed (pip install python-can)"
            return False
        try:
            bus = self._open_one(can, a.channel, listen_only)
            ptcan = None
            if a.ptcan_channel and self.target in ("rdme", "both"):
                ptcan = self._open_one(can, a.ptcan_channel, listen_only)
            self.link = rb.BusLink(bus, can, ptcan, target=self.target)
            self.bus_error = None
            return True
        except Exception as e:  # noqa: BLE001 - report any driver problem plainly
            self.link = None
            self.bus_error = "Could not open CAN %s %s: %s" % (a.interface, a.channel, e)
            return False

    def _close_live(self):
        for r in self.rx_threads:
            r.running = False
        for r in self.rx_threads:
            r.join(timeout=1)
        self.rx_threads = []
        if self.link is not None:
            try:
                self.link.shutdown()
            except Exception:  # noqa: BLE001
                pass
            self.link = None

    def _start_rx(self):
        dash = self

        class Rx(threading.Thread):
            """Reads one bus and hands every frame to the dashboard."""

            def __init__(self, bus):
                super().__init__(daemon=True)
                self.bus = bus
                self.running = True

            def run(self):
                while self.running:
                    try:
                        msg = self.bus.recv(timeout=0.05)
                    except Exception:  # noqa: BLE001
                        time.sleep(0.05)
                        continue
                    if msg is None or getattr(msg, "is_error_frame", False):
                        continue
                    dash.on_frame(msg.arbitration_id, bytes(msg.data), "RX")

        self.rx_threads = [Rx(self.link.main)]
        if self.link.ptcan is not None:
            self.rx_threads.append(Rx(self.link.ptcan))
        for r in self.rx_threads:
            r.start()

    # -- frame intake ------------------------------------------------------
    def on_frame(self, cid, data, direction):
        dec = self.status.observe(time.monotonic(), cid, data, direction)
        if cid in rb.RDME_TX_IDS and cid in self.status.rdme_latest and cid != 0x509:
            dec = self.status.rdme_latest[cid][2]
        row = (time.monotonic() - self.record_t0, direction, cid, bytes(data),
               "; ".join("%s=%s" % kv for kv in dec.items() if kv[0] != "raw"))
        with self.lock:
            self.ring_rows.append(row)
            if self.recording:
                self.record_rows.append(row)

    # -- worker thread -----------------------------------------------------
    def start(self):
        if self.source == "can":
            if self._open_live(listen_only=True):
                self._start_rx()
        self.running = True
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        self.note("Dashboard started in %s mode (%s). Listen-only: nothing is transmitted."
                  % (self.source.upper(), self.target.upper()))

    def _run(self):
        retry_at = 0
        while self.running:
            now = time.monotonic()
            try:
                with self.lock:
                    if self.source == "demo":
                        for cid, data in self.demo.step(self, now):
                            self.on_frame(cid, data, "RX")
                    elif self.source == "replay":
                        for cid, data in self.replay.poll(now):
                            self.on_frame(cid, data, "RX")
                    elif self.link is None and not self.armed and self.stop_seq is None and now > retry_at:
                        retry_at = now + 3.0
                        if self._open_live(listen_only=True):
                            self._start_rx()
                            self.note("CAN %s opened (listen-only)." % self.args.channel)

                    self._tick_stop_sequence(now)

                    if self.armed or self.stop_seq is not None:
                        if self.target != "reme":
                            self.state.rdme_b3 = self.rdme.eng_torque_raw
                        for cid, data in self._due_frames(now * 1000.0):
                            if self.link is not None and self.source == "can":
                                try:
                                    self.link.send(cid, data)
                                except Exception as e:  # noqa: BLE001
                                    self.bus_error = "send error: %s" % e
                            self.on_frame(cid, data, "TX")

                    if now - self.last_hist >= HISTORY_STEP_S:
                        self.last_hist = now
                        self._sample_history(now)
            except Exception as e:  # noqa: BLE001 - never let the worker die
                self.bus_error = "dashboard loop error: %r" % e
            time.sleep(0.002)

    def _tick_stop_sequence(self, now):
        if self.stop_seq is None:
            return
        t0, disarm_after, hold = self.stop_seq
        el = now - t0
        if self.target != "reme":
            # first half: Controlled Stop (4), second half: Off (0)
            self.rdme.eng_mode = 4 if el < hold / 2.0 else 0
        if el >= hold:
            self.stop_seq = None
            if self.target != "reme":
                self.rdme.eng_mode = 0
            if disarm_after:
                self._go_listen_only()
            self.note("Safe stop finished%s." % (" - back to LISTEN-ONLY" if disarm_after
                                                 else " (TX still armed, sending safe values)"))

    def _go_listen_only(self):
        self.armed = False
        self.sched = None
        self.rsched = None
        if self.source == "can":
            self._close_live()
            if self._open_live(listen_only=True):
                self._start_rx()

    # -- safe values -------------------------------------------------------
    def _safe_values(self):
        """REME: poslim/neglim/torque/speed/mode -> 0. RDME: torque 0, speed 0, crash OK."""
        self.state.reset_safe()
        if self.target != "reme":
            self.rdme.eng_torque_raw = rb.RDME_ENG_TORQUE_ZERO_RAW
            self.rdme.eng_speed_raw = 0
            self.rdme.crash = rb.RDME_CRASH_OK
            self.state.rdme_b3 = self.rdme.eng_torque_raw

    def estop(self, disarm=False):
        with self.lock:
            self.estop_count += 1
            self._safe_values()
            transmitting = self.armed or self.stop_seq is not None
            if self.target != "reme":
                self.rdme.eng_mode = 4 if transmitting else 0
            if transmitting:
                self.stop_seq = (time.monotonic(), bool(disarm) or (self.stop_seq is not None and self.stop_seq[1]),
                                 max(0.2, self.args.shutdown_hold))
            elif disarm:
                self._go_listen_only()
            self.note("%s: REME poslim/neglim/torque/speed/mode -> 0; RDME -> Controlled Stop then Off, 0 Nm, 0 rpm."
                      % ("DISARM TX" if disarm else "E-STOP / SAFE ZERO"))
            return self.snapshot()

    # -- controls ----------------------------------------------------------
    def _need_armed(self):
        if not self.armed:
            raise DashError("Listen-only: press ARM TX before changing commands.")
        if self.stop_seq is not None:
            raise DashError("Safe stop in progress - wait until it finishes.")

    def control(self, req):
        action = str(req.get("action", ""))
        with self.lock:
            try:
                msg = self._control(action, req)
            except rb.CommandError as e:
                raise DashError(str(e), 400)
            except DashError:
                raise
            except (TypeError, ValueError) as e:
                raise DashError("Bad value: %s" % e, 400)
            if msg:
                self.note(msg)
            return self.snapshot()

    @staticmethod
    def _num(req, key="value"):
        v = req.get(key)
        if v is None or v == "":
            raise DashError("Missing value", 400)
        v = float(v)
        if math.isnan(v) or math.isinf(v):
            raise DashError("Value must be a finite number", 400)
        return v

    def _control(self, action, req):
        st, rd = self.state, self.rdme

        if action == "record":
            self.recording = bool(req.get("on"))
            if self.recording:
                self.record_rows.clear()
            return "Recording %s." % ("started" if self.recording else "stopped")

        if action == "arm":
            want = bool(req.get("on"))
            if not want:
                if self.armed:
                    self.estop(disarm=True)
                return None
            if self.armed:
                return None
            if self.stop_seq is not None:
                raise DashError("Safe stop in progress - wait until it finishes.")
            if self.source == "replay":
                raise DashError("Replay mode only plays a log back; TX cannot be armed.")
            if not req.get("confirm"):
                raise DashError("Arming TX needs confirmation.", 400)
            self._safe_values()
            if self.target != "reme":
                self.rdme.eng_mode = 0
            if self.source == "can":
                self._close_live()
                if not self._open_live(listen_only=False):
                    err = self.bus_error
                    if self._open_live(listen_only=True):
                        self._start_rx()
                    raise DashError("Cannot arm TX: %s" % err)
                self._start_rx()
            self._build_schedulers()
            self.armed = True
            return "TX ARMED (%s): sending safe idle values." % self.target.upper()

        if action == "target":
            t = str(req.get("value", ""))
            if t not in ("reme", "rdme", "both"):
                raise DashError("target must be reme, rdme or both", 400)
            if self.armed or self.stop_seq is not None:
                raise DashError("Disarm TX before changing the target.")
            self.target = t
            self._safe_values()
            self.state.rdme_b3 = self.rdme.eng_torque_raw if t != "reme" else None
            if self.source == "can":
                self._close_live()
                if self._open_live(listen_only=True):
                    self._start_rx()
            return "Target set to %s." % t.upper()

        if action == "minimal":
            self.minimal = bool(req.get("on"))
            self.frames_on = self._default_frames()
            if self.armed:
                self._rebuild_keep_counters()
            return "Minimal frame set %s." % ("ON" if self.minimal else "OFF (defaults restored)")

        if action == "frame":
            key = str(req.get("id", "")).lower().replace("0x", "")
            k = "nm" if key == "nm" else int(key, 16)
            if k != "nm" and k not in self.frames_on:
                raise DashError("Unknown frame %s" % key, 400)
            on = bool(req.get("on"))
            if not on and k in rb.CORE_IDS and self.target in ("reme", "both"):
                raise DashError("0x%03X is a required REME frame [C]; it cannot be turned off." % k, 400)
            if not on and k in rb.RDME_MINIMAL_IDS and self.target in ("rdme", "both"):
                raise DashError("0x%03X is a required RDME frame [C]; it cannot be turned off." % k, 400)
            self.frames_on[k] = on
            if self.minimal and on:
                self.minimal = False
            if self.armed:
                self._rebuild_keep_counters()
            return "Frame %s %s." % ("NM" if k == "nm" else "0x%03X" % k, "ON" if on else "OFF")

        # everything below changes what is transmitted
        self._need_armed()

        if action == "kl15":
            on = bool(req.get("on"))
            st.set_kl15(on)
            return "KL15 %s (0x12F byte 2 low nibble 0x%X)." % ("ON" if on else "OFF", st.veh_nibble)
        if action == "mode":
            if self.target == "rdme":
                raise DashError("REME controls need target REME or BOTH.", 400)
            v = int(self._num(req))
            st.allow_mode_req = bool(req.get("unlock")) or v == 0
            try:
                st.set_mode_req(v)
            finally:
                st.allow_mode_req = False
            return "REME inverter mode request -> %d." % v
        if action == "poslim":
            v = self._num(req)
            self._reject_limit_raw(int(round(v / 0.5)), "byte 0")
            st.set_pos_limit_nm(v)
            return "REME poslim -> %.1f Nm." % v
        if action == "neglim":
            v = self._num(req)
            self._reject_limit_raw(int(round(252 + v / 0.5)), "byte 1")
            st.set_neg_limit_nm(v)
            return "REME neglim -> %.1f Nm." % v
        if action == "speed":
            v = self._num(req)
            st.set_speed(int(round(v)))
            return "REME speed setpoint -> %d rpm." % st.speed_rpm
        if action == "torque":
            v = self._num(req)
            st.set_torque_nm(v)
            return "REME torque request -> %+.1f Nm." % st.torque_nm

        if action in ("engmode", "engspeed", "engtorque", "crash") and self.target == "reme":
            raise DashError("RDME controls need target RDME or BOTH.", 400)
        if action == "engmode":
            v = int(self._num(req))
            rd.allow_engine_start = bool(req.get("unlock"))
            try:
                rd.set_eng_mode(v)
            finally:
                rd.allow_engine_start = False
            return "RDME engine mode -> %d (%s)." % (rd.eng_mode, rb.RDME_ENG_MODES[rd.eng_mode])
        if action == "engspeed":
            rd.set_eng_speed(self._num(req))
            return "RDME engine speed setpoint -> %d rpm." % rd.eng_speed_rpm
        if action == "engtorque":
            v = self._num(req)
            raw = int(round(rb.RDME_ENG_TORQUE_OFFSET + v))
            if raw >= rb.RDME_ENG_TORQUE_SNA_MIN:
                raise rb.CommandError("0x0AA byte 3 raw 0x%X is SNA (>= 0xFD) [C]" % raw)
            rd.set_eng_torque(v)
            return "RDME engine torque demand -> %.1f Nm." % rd.eng_torque_nm
        if action == "crash":
            c = rd.set_crash(req.get("value"))
            return "ACSM crash status 0x19B -> 0x%X (%s)." % (c, rb.RDME_CRASH_NAMES.get(c, "?"))

        raise DashError("Unknown action %r" % action, 400)

    @staticmethod
    def _reject_limit_raw(raw, name):
        if raw < 0 or raw >= rb.LIMIT_INVALID_MIN:
            raise rb.CommandError("0x0AA %s raw 0x%X is a fault value (>= 0xFD) or out of range [C]"
                                  % (name, raw & 0xFFFF))

    # -- decoded telemetry -------------------------------------------------
    def telemetry(self):
        s = self.status
        with s.lock:
            latest = dict(s.latest)
            rd_latest = dict(s.rdme_latest)
            hv, hv_t, hv2, hv2_t = s.hv_volts, s.hv_time, s.hv_0a8, s.hv_0a8_time
            hv_seen = s.hv_time is not None
        now = time.monotonic()

        def dec(cid, table=latest):
            e = table.get(cid)
            return e[2] if e else {}

        def age(cid, table=latest):
            e = table.get(cid)
            return round(now - e[0], 2) if e else None

        d0a8, d0cd, d29b, d29d = dec(0x0A8), dec(0x0CD), dec(0x29B), dec(0x29D)
        inv = fault_field(d29d, "inv_state")
        stat = fault_field(d29d, "status_nibble")
        hv_main = hv if hv_seen else None
        hv_for_pill = hv_main if hv_main is not None else (hv2 if hv2_t is not None else None)
        if hv_for_pill is None:
            pill = "unknown"
        elif hv_for_pill > rb.HV_SAFE_VOLTS:
            pill = "live"
        elif hv_for_pill <= rb.HV_DISCHARGE_DONE_V:
            pill = "discharged"
        else:
            pill = "low"
        reme = OrderedDict([
            ("speed_rpm", num(d0a8.get("speed_rpm"))),
            ("actual_torque_nm", num(d0cd.get("actual_torque_Nm[C]"))),
            ("foc_torque_ref_nm", num(d29d.get("foc_torque_ref_Nm[C]"))),
            ("hv_v", hv_main),
            ("hv_v_0a8", hv2 if hv2_t is not None else None),
            ("hv_current_a", num(d29d.get("hv_current_A[C]"))),
            ("hv_power_kw", num(d0a8.get("hv_power_kW[C]"))),
            ("stator_temp_c", num(d29d.get("stator_temp[C]"))),
            ("igbt_tj1_c", num(d29d.get("igbt_tj1[C]"))),
            ("inv_state", lead_int(inv)),
            ("inv_state_text", meaning(inv) if inv else None),
            ("status_nibble", lead_int(stat)),
            ("status_nibble_text", meaning(stat) if stat else None),
            ("fault_inhibit_1", d29b.get("fault_inhibit_1[C]")),
            ("derating_bits", d29b.get("derating_bits[C]")),
            ("fault_warn_2", d29b.get("fault_warn_2[C]")),
            ("crc_29d", d29d.get("crc")),
            ("age", {"0A8": age(0x0A8), "0CD": age(0x0CD), "29B": age(0x29B),
                     "29C": age(0x29C), "29D": age(0x29D)}),
        ])
        a9, c0, ec, b0 = dec(0x0A9, rd_latest), dec(0x2C0, rd_latest), dec(0x2EC, rd_latest), dec(0x2B0, rd_latest)
        crash_rx = latest.get(0x19B)
        crash_txt = None
        if crash_rx:
            crash_txt = rb.decode_rdme_rx_command(0x19B, crash_rx[1]).get("crash[C]")
        rdme = OrderedDict([
            ("rpm", num(a9.get("rpm[C]"))),
            ("torque_nm", num(a9.get("torque[C]"))),
            ("engine_state", lead_int(a9.get("engine_state[C]"))),
            ("engine_state_text", meaning(a9.get("engine_state[C]")) if a9.get("engine_state[C]") else None),
            ("coolant_c", num(c0.get("coolant[C]"))),
            ("torque_max_nm", num(c0.get("torque_max[C]"))),
            ("torque_min_nm", num(c0.get("torque_min[C]"))),
            ("speed_limit_rpm", num(c0.get("speed_limit[C]"))),
            ("status_2ec", ec.get("value12[C]")),
            ("engine_temp_2b0", b0.get("engine_temp[C]")),
            ("crash", crash_txt),
            ("crash_value", lead_int(crash_txt.replace("0x", "", 1)) if crash_txt and crash_txt.startswith("0x")
             else lead_int(crash_txt)),
            ("age", {"0A9": age(0x0A9, rd_latest), "2C0": age(0x2C0, rd_latest),
                     "2EC": age(0x2EC, rd_latest)}),
        ])
        return reme, rdme, {"state": pill, "volts": hv_for_pill}

    HISTORY_KEYS = ["t", "speed", "torque", "foc_torque", "hv_v", "hv_a", "hv_kw",
                    "stator_c", "igbt_c", "eng_rpm", "eng_torque", "coolant_c"]

    def _sample_history(self, now):
        reme, rdme, _ = self.telemetry()
        self.history.append([
            round(now - self.t_start, 2),
            reme["speed_rpm"], reme["actual_torque_nm"], reme["foc_torque_ref_nm"],
            reme["hv_v"] if reme["hv_v"] is not None else reme["hv_v_0a8"],
            reme["hv_current_a"], reme["hv_power_kw"], reme["stator_temp_c"], reme["igbt_tj1_c"],
            rdme["rpm"], rdme["torque_nm"], rdme["coolant_c"],
        ])
        while self.history and self.history[0][0] < (now - self.t_start) - HISTORY_SECONDS:
            self.history.popleft()

    def frame_table(self):
        s = self.status
        now = time.monotonic()
        with s.lock:
            latest = dict(s.latest)
            counts = dict(s.counts)
            crc_ok = dict(s.crc_ok)
            crc_bad = dict(s.crc_bad)
            alive = {k: (v.ok, v.repeat, v.jump, v.none) for k, v in s.alive.items()}
            rd_latest = dict(s.rdme_latest)
        dt = now - self.rate_time
        if dt >= 1.0:
            for key, c in counts.items():
                self.rates[key] = (c - self.rate_prev.get(key, 0)) / dt
            self.rate_prev = dict(counts)
            self.rate_time = now
        rows = []
        for (direction, cid), c in sorted(counts.items(), key=lambda kv: (kv[0][1], kv[0][0])):
            e = latest.get(cid)
            if e is None:
                continue
            _, data, dec, last_dir = e
            if cid in rb.RDME_TX_IDS and cid in rd_latest and cid != 0x509:
                dec = rd_latest[cid][2]
            parts = ["%s=%s" % kv for kv in dec.items() if kv[0] not in ("raw", "crc")]
            if cid in (0x2E3, 0x19B, 0x0D9, 0x0AA):
                extra = rb.decode_rdme_rx_command(cid, data)
                parts += ["%s=%s" % kv for kv in extra.items() if kv[0] not in ("crc", "alive")]
            crc = dec.get("crc")
            if crc is None and cid in (0x2E3, 0x19B, 0x0D9):
                crc = rb.decode_rdme_rx_command(cid, data).get("crc")
            if crc is None and (crc_ok.get(cid) or crc_bad.get(cid)):
                crc = "OK" if not crc_bad.get(cid) else "BAD"
            al = alive.get(cid)
            name = (rb.REME_TX_IDS.get(cid) or rb.RDME_TX_IDS.get(cid) or
                    (rb.TX_FRAMES[cid]["name"] if cid in rb.TX_FRAMES else
                     (rb.RDME_TX_FRAMES[cid]["name"] if cid in rb.RDME_TX_FRAMES else "")))
            rows.append(OrderedDict([
                ("id", "%03X" % cid), ("dir", direction), ("count", c),
                ("hz", round(self.rates.get((direction, cid), 0.0), 1)),
                ("age", round(now - e[0], 2)),
                ("dlc", len(data)), ("data", rb.hexstr(data)),
                ("crc", crc or "-"), ("crc_bad", crc_bad.get(cid, 0)),
                ("alive_err", (al[1] + al[2]) if al else None),
                ("name", name),
                ("decoded", "; ".join(parts)),
                ("last_dir", last_dir),
            ]))
        return rows

    def snapshot(self):
        with self.lock:
            reme, rdme, hv = self.telemetry()
            st, rd = self.state, self.rdme
            reme_ids, rdme_ids, nm = self.frame_lists()
            if self.sched is not None:
                reme_ids = list(self.sched.enabled)
                nm = self.sched.nm_enabled
            if self.rsched is not None:
                rdme_ids = list(self.rsched.enabled)
            warn = None
            if self.armed and self.target != "rdme" and st.torque_nm != 0 and st.speed_rpm == 0:
                warn = ("Torque request %+.1f Nm with speed setpoint 0 rpm: the speed loop may add "
                        "opposing torque to hold 0 rpm [I Pass 5]. Set the speed setpoint in the "
                        "direction of rotation." % st.torque_nm)
            tx_state = "TX ARMED" if self.armed else "LISTEN-ONLY"
            label = {"demo": "DEMO", "replay": "REPLAY"}.get(self.source, tx_state)
            return OrderedDict([
                ("source", self.source),
                ("mode_label", label),
                ("tx_state", tx_state),
                ("armed", self.armed),
                ("stopping", self.stop_seq is not None),
                ("target", self.target),
                ("channel", self.args.channel if self.source == "can" else self.source),
                ("ptcan_channel", self.args.ptcan_channel),
                ("bus_error", self.bus_error),
                ("uptime_s", round(time.monotonic() - self.t_start, 1)),
                ("hv", hv),
                ("hv_limits", {"safe": rb.HV_SAFE_VOLTS, "discharge_done": rb.HV_DISCHARGE_DONE_V,
                               "enable_on": rb.HV_ENABLE_ON_V, "enable_off": rb.HV_ENABLE_OFF_V}),
                ("bench_window", list(rb.BENCH_WINDOW_LINES)),
                ("reme", reme),
                ("rdme", rdme),
                ("cmd", OrderedDict([
                    ("kl15", st.veh_nibble == rb.KL15_ON_NIBBLE),
                    ("mode", st.mode_req),
                    ("poslim_nm", rb.pos_limit_raw_to_nm(st.pos_limit_raw)),
                    ("poslim_raw", st.pos_limit_raw),
                    ("neglim_nm", rb.neg_limit_raw_to_nm(st.neg_limit_raw)),
                    ("neglim_raw", st.neg_limit_raw),
                    ("speed_rpm", st.speed_rpm),
                    ("torque_nm", st.torque_nm),
                    ("eng_mode", rd.eng_mode),
                    ("eng_speed_rpm", rd.eng_speed_rpm),
                    ("eng_torque_nm", rd.eng_torque_nm),
                    ("eng_torque_raw", rd.eng_torque_raw),
                    ("crash", rd.crash),
                ])),
                ("limits", {"max_speed": st.max_speed_rpm, "max_torque": st.max_torque_nm,
                            "max_poslim": st.max_pos_limit_nm, "max_neglim": st.max_neg_limit_nm,
                            "max_eng_speed": rd.max_eng_speed_rpm, "max_eng_torque": rd.max_eng_torque_nm}),
                ("frames", {("nm" if k == "nm" else "%03X" % k): bool(v) for k, v in self.frames_on.items()}),
                ("minimal", self.minimal),
                ("tx_reme_ids", ["%03X" % i for i in reme_ids]),
                ("tx_rdme_ids", ["%03X" % i for i in rdme_ids]),
                ("tx_nm", nm),
                ("speed_warning", warn),
                ("recording", self.recording),
                ("recorded_frames", len(self.record_rows)),
                ("messages", list(self.messages)),
                ("events", list(self.events)[-12:]),
                ("replay_file", os.path.basename(self.args.replay) if self.args.replay else None),
                ("estop_count", self.estop_count),
            ])

    def history_json(self, seconds=60.0):
        with self.lock:
            if self.history:
                t_end = self.history[-1][0]
                rows = [r for r in self.history if r[0] >= t_end - seconds]
            else:
                rows = []
        return {"keys": self.HISTORY_KEYS, "rows": rows}

    def export_csv(self):
        with self.lock:
            rows = list(self.record_rows) if self.record_rows else list(self.ring_rows)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(rb.CsvLogger.HEADER)
        wall = time.time() - (time.monotonic() - self.record_t0)
        for t, direction, cid, data, dec in rows:
            w.writerow(["%.6f" % t, time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(wall + t)),
                        direction, "%03X" % cid, len(data), rb.hexstr(data), dec])
        return buf.getvalue()

    # -- shutdown ----------------------------------------------------------
    def shutdown(self):
        self.running = False
        if self.thread is not None:
            self.thread.join(timeout=1.0)
        with self.lock:
            was_tx = self.armed or self.stop_seq is not None
            if was_tx:
                print("Sending safe stop before closing...")
                self._safe_values()
                hold = max(0.0, self.args.shutdown_hold)
                t0 = time.monotonic()
                while time.monotonic() - t0 < hold:
                    el = time.monotonic() - t0
                    if self.target != "reme":
                        self.rdme.eng_mode = 4 if el < hold / 2.0 else 0
                        self.state.rdme_b3 = self.rdme.eng_torque_raw
                    for cid, data in self._due_frames(time.monotonic() * 1000.0):
                        if self.link is not None and self.source == "can":
                            try:
                                self.link.send(cid, data)
                            except Exception:  # noqa: BLE001
                                pass
                        self.on_frame(cid, data, "TX")
                    time.sleep(0.002)
                print("Safe stop sent (REME zeroed%s)." % (", RDME Off" if self.target != "reme" else ""))
            self.armed = False
        self._close_live()


# ---------------------------------------------------------------------------
# Web server
# ---------------------------------------------------------------------------

CONTENT_TYPES = {".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png",
                 ".ico": "image/x-icon"}


def make_handler(dash):
    class Handler(BaseHTTPRequestHandler):
        server_version = "RemeDash/1.0"

        def log_message(self, fmt, *args):
            if getattr(dash.args, "verbose", False):
                sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

        def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
            if isinstance(body, str):
                body = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code, obj):
            self._send(code, json.dumps(obj))

        def do_GET(self):
            u = urlparse(self.path)
            path, query = u.path, u.query
            if path == "/api/state":
                return self._json(200, dash.snapshot())
            if path == "/api/frames":
                return self._json(200, {"frames": dash.frame_table()})
            if path == "/api/history":
                secs = 60.0
                for part in query.split("&"):
                    if part.startswith("seconds="):
                        try:
                            secs = float(part.split("=", 1)[1])
                        except ValueError:
                            pass
                return self._json(200, dash.history_json(secs))
            if path == "/api/export.csv":
                name = "reme_dash_%s.csv" % time.strftime("%Y%m%d_%H%M%S")
                return self._send(200, dash.export_csv(), "text/csv; charset=utf-8",
                                  {"Content-Disposition": 'attachment; filename="%s"' % name})
            if path == "/api/stream":
                return self._stream()
            return self._static(path)

        def do_POST(self):
            path = urlparse(self.path).path
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                req = json.loads(raw.decode("utf-8")) if raw else {}
                if not isinstance(req, dict):
                    raise ValueError("body must be a JSON object")
            except ValueError as e:
                return self._json(400, {"ok": False, "error": "Bad JSON: %s" % e})
            try:
                if path == "/api/control":
                    snap = dash.control(req)
                elif path == "/api/estop":
                    snap = dash.estop(disarm=False)
                elif path == "/api/record":
                    snap = dash.control({"action": "record", "on": req.get("on", not dash.recording)})
                else:
                    return self._json(404, {"ok": False, "error": "no such endpoint"})
            except DashError as e:
                return self._json(e.code, {"ok": False, "error": str(e), "state": dash.snapshot()})
            return self._json(200, {"ok": True, "state": snap})

        def _stream(self):
            """Server-sent events: state about 5 times a second, frames once a second."""
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            n = 0
            try:
                while dash.running:
                    payload = {"state": dash.snapshot()}
                    if n % 5 == 0:
                        payload["frames"] = dash.frame_table()
                    self.wfile.write(("data: " + json.dumps(payload) + "\n\n").encode("utf-8"))
                    self.wfile.flush()
                    n += 1
                    time.sleep(0.2)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        def _static(self, path):
            # only files directly inside dash_static are served
            name = "index.html" if path in ("/", "/index.html") else os.path.basename(path)
            full = os.path.join(STATIC_DIR, name)
            if not os.path.isfile(full):
                return self._send(404, "not found", "text/plain")
            with open(full, "rb") as fh:
                body = fh.read()
            ext = os.path.splitext(name)[1]
            return self._send(200, body, CONTENT_TYPES.get(ext, "application/octet-stream"))

    return Handler


class DashServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def build_parser():
    p = argparse.ArgumentParser(description="Browser dashboard for the BMW i3 REME / RDME bench (uses reme_bench.py).")
    p.add_argument("--host", default="127.0.0.1", help="web server bind address (default 127.0.0.1, local only)")
    p.add_argument("--port", type=int, default=8765, help="web server port (default 8765)")
    p.add_argument("--no-browser", action="store_true", help="do not open a web browser")
    p.add_argument("--demo", action="store_true", help="simulated REME + RDME bench, no CAN hardware")
    p.add_argument("--replay", metavar="CSV", help="play a CAN log back (loops), no CAN hardware, TX disabled")
    p.add_argument("--replay-speed", type=float, default=1.0, help="replay speed factor")
    p.add_argument("--target", choices=("reme", "rdme", "both"), default="reme", help="which unit(s) to show/drive")
    p.add_argument("--interface", default="socketcan", help="python-can interface")
    p.add_argument("--channel", default="can0", help="CAN channel (PT-CAN2)")
    p.add_argument("--ptcan-channel", metavar="CH", default=None, help="second adapter for PT-CAN (RDME)")
    p.add_argument("--bitrate", type=int, default=500000, help="bit rate (socketcan)")
    p.add_argument("--minimal", action="store_true", help="start with only the required frames selected")
    p.add_argument("--kl15-off", action="store_true", help="start with KL15 OFF (0x12F 0x86)")
    p.add_argument("--shutdown-hold", type=float, default=3.0, help="safe-stop hold time in seconds")
    p.add_argument("--max-speed", type=int, default=rb.DEFAULT_MAX_SPEED_RPM)
    p.add_argument("--max-torque-nm", type=float, default=rb.DEFAULT_MAX_TORQUE_NM)
    p.add_argument("--max-pos-limit-nm", type=float, default=rb.DEFAULT_MAX_POS_LIMIT_NM)
    p.add_argument("--max-neg-limit-nm", type=float, default=rb.DEFAULT_MAX_NEG_LIMIT_NM)
    p.add_argument("--max-eng-speed", type=int, default=rb.DEFAULT_MAX_ENG_SPEED_RPM)
    p.add_argument("--max-eng-torque-nm", type=float, default=rb.DEFAULT_MAX_ENG_TORQUE_NM)
    p.add_argument("--verbose", action="store_true", help="log every HTTP request")
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.demo and args.replay:
        sys.exit("Use either --demo or --replay, not both.")
    dash = Dash(args)
    dash.start()
    server = DashServer((args.host, args.port), make_handler(dash))
    url = "http://%s:%d/" % ("127.0.0.1" if args.host in ("0.0.0.0", "") else args.host, args.port)
    print("REME/RDME dashboard: %s   source=%s target=%s  (starts LISTEN-ONLY)"
          % (url, dash.source, dash.target))
    if dash.bus_error:
        print("Note:", dash.bus_error)
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    stop = threading.Event()

    def handler(signum, frame):
        stop.set()

    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)
    t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)
    t.start()
    try:
        while not stop.is_set():
            time.sleep(0.2)
    finally:
        print("\nClosing dashboard...")
        server.shutdown()
        dash.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
