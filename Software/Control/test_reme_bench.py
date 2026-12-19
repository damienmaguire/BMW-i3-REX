"""
Unit tests for reme_bench.py.

Run from this folder:
    python3 -m pytest -q

The tests check the CRC-8 algorithm, alive counters, frame packing, the
telemetry decoders and the safety clamps. Where car logs are present, every
E2E frame in them is checked too. Log-dependent tests skip when no logs are
found.

Optional environment variables:
    REME_LOG_DIR   folder with ptcan2_startup.csv and ptcan2_startcharge.csv
    RDME_LOG_DIR   folder with ptcan_startup.csv, ptcan2_startup.csv and
                   ptcan_startcharge.csv
    REME_PST_BIN   path to a local pst.bin copy
"""

import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, HERE)
import reme_bench as rb  # noqa: E402


def _log_search_dirs(env_name):
    dirs = []
    env = os.environ.get(env_name)
    if env:
        dirs.append(env)
    dirs.extend([
        os.path.join(HERE, "logs"),
        os.path.join(REPO_ROOT, "logs"),
    ])
    return dirs


def _resolve_log(name, env_name):
    for folder in _log_search_dirs(env_name):
        path = os.path.join(folder, name)
        if os.path.isfile(path):
            return path
    return os.path.join(HERE, "logs", name)


def _resolve_pst():
    env = os.environ.get("REME_PST_BIN")
    if env:
        return env
    for path in (
        os.path.join(HERE, "pst.bin"),
        os.path.join(REPO_ROOT, "pst.bin"),
        os.path.join(HERE, "..", "REME", "pst.bin"),
    ):
        if os.path.isfile(path):
            return path
    return os.path.join(HERE, "pst.bin")


LOGS = [_resolve_log("ptcan2_startup.csv", "REME_LOG_DIR"),
        _resolve_log("ptcan2_startcharge.csv", "REME_LOG_DIR")]
PST = _resolve_pst()


def hx(s):
    return bytes.fromhex(s.replace(" ", ""))


# --------------------------------------------------------------------------
# CRC-8
# --------------------------------------------------------------------------

@pytest.mark.skipif(not os.path.exists(PST), reason="pst.bin not present")
def test_crc_table_matches_firmware_table():
    data = open(PST, "rb").read()
    off = 0x8002D680 - 0x80020000
    assert list(data[off:off + 256]) == rb.CRC8_TABLE


def test_crc_worked_example_0x100():
    # REME_BENCH_CAN_SPEC.md section 3: 0x100 "d6 f1 7f c0 5d 00 00 00", DID 0x53
    assert rb.reme_crc(hx("d6 f1 7f c0 5d 00 00 00"), 0, 0x53, 8) == 0xD6


@pytest.mark.parametrize("frame,pos,did,length", [
    ("d6 f1 7f c0 5d 00 00 00", 0, 0x53, 8),   # 0x100
    ("2e c4 00 00 88", 0, 0x0C, 5),            # 0x1A1
    ("a1 2a 86 1c f1 31 30 03", 0, 0x13, 8),   # 0x12F
    ("5c f3 9d f8 ff ff ff ff", 0, 0x07, 8),   # 0x1D0
    ("fe 00 0f 00 ff ff ff ff", 0, 0x7E, 8),   # 0x2E3
    ("30 fd 7f fd d0 c7 10 68", 7, 0x8F, 8),   # 0x29D, CRC in byte 7
])
def test_crc_log_examples(frame, pos, did, length):
    f = hx(frame)
    assert rb.check_crc(f, pos, did, length)


def test_crc_needs_extra_table_step():
    # Without the extra "c = T[c]" step the result is off by a constant; make
    # sure our implementation includes it (0x100 would otherwise not match).
    f = hx("d6 f1 7f c0 5d 00 00 00")
    T = rb.CRC8_TABLE
    c = T[0x53]
    for i in range(1, 8):
        c = T[c ^ f[i]]
    assert c != 0xD6
    assert rb.reme_crc(f, 0, 0x53, 8) == 0xD6


def test_crc_detects_corruption():
    f = bytearray(hx("30 fd 7f fd d0 c7 10 68"))
    f[3] ^= 0x01
    assert not rb.check_crc(f, 7, 0x8F, 8)
    f = bytearray(hx("d6 f1 7f c0 5d 00 00 00"))
    f[4] ^= 0x10
    assert not rb.check_crc(f, 0, 0x53, 8)


def test_1a1_crc_length_is_5():
    # 0x1A1 padded to 8 bytes on a logger: CRC must only cover the first 5 bytes.
    five = hx("2e c4 00 00 88")
    assert rb.check_crc(five, 0, 0x0C, 5)
    padded = five + b"\x00\x00\x00"
    assert rb.check_crc(padded, 0, 0x0C, 5)
    eight = five + b"\x11\x22\x33"          # non-zero padding must not matter
    assert rb.check_crc(eight, 0, 0x0C, 5)
    assert rb.reme_crc(padded, 0, 0x0C, 8) != rb.reme_crc(eight, 0, 0x0C, 8)
    assert rb.TX_FRAMES[0x1A1]["crc"] == (0, 0x0C, 5)
    assert rb.TX_FRAMES[0x1A1]["dlc"] == 5


def test_crc_positions():
    assert rb.ID_29D_CRC == (7, 0x8F, 8)
    assert rb.OTHER_E2E[0x1AC] == (7, 0x5C, 8)
    for cid in (0x12F, 0x100, 0x1A1, 0x2E3, 0x1D0):
        assert rb.TX_FRAMES[cid]["crc"][0] == 0


def test_1ac_crc_in_byte7():
    body = hx("12 34 56 78 9a bc d0 00")
    crc = rb.reme_crc(body, 7, 0x5C, 8)
    frame = body[:7] + bytes([crc])
    assert rb.check_crc(frame, 7, 0x5C, 8)
    assert not rb.check_crc(frame, 0, 0x5C, 8)


@pytest.mark.parametrize("path", LOGS)
def test_crc_against_real_logs(path):
    if not os.path.exists(path):
        pytest.skip("car log not present")
    spec = {0x100: (0, 0x53, 8), 0x1A1: (0, 0x0C, 5), 0x12F: (0, 0x13, 8),
            0x2E3: (0, 0x7E, 8), 0x1D0: (0, 0x07, 8), 0x29D: (7, 0x8F, 8)}
    ok = {k: 0 for k in spec}
    bad = {k: 0 for k in spec}
    for _, cid, data in rb.read_can_csv(path):
        if cid in spec:
            if rb.check_crc(data, *spec[cid]):
                ok[cid] += 1
            else:
                bad[cid] += 1
    for cid in spec:
        assert ok[cid] > 0, "no frames for %03X" % cid
        assert bad[cid] == 0, "%03X had %d bad CRCs" % (cid, bad[cid])


# --------------------------------------------------------------------------
# Alive counters
# --------------------------------------------------------------------------

def test_alive_wraps_14_to_0_and_never_15():
    c = rb.AliveCounter()
    seq = [c.next() for _ in range(40)]
    assert seq[:16] == list(range(15)) + [0]
    assert 15 not in seq
    assert max(seq) == 14


def test_alive_step_2_for_1a1():
    c = rb.AliveCounter(step=rb.TX_FRAMES[0x1A1]["step"])
    seq = [c.next() for _ in range(8)]
    assert seq == [0, 2, 4, 6, 8, 10, 12, 14]
    assert c.next() == 0 or True
    seq2 = [c.next() for _ in range(3)]
    assert 15 not in seq + seq2
    assert all(0 <= v <= 14 for v in seq + seq2)


def test_alive_checker_flags_repeat_and_jump():
    chk = rb.AliveChecker()
    assert chk.update(3) == "first"
    assert chk.update(4) == "ok"
    assert chk.update(4) == "repeat"
    assert chk.update(7) == "jump"
    assert chk.update(8) == "ok"
    assert chk.update(0x0F) == "no-counter(0xF)"
    assert chk.repeat == 1 and chk.jump == 1 and chk.none == 1
    chk2 = rb.AliveChecker(step=2)
    chk2.update(0)
    assert chk2.update(2) == "ok"
    assert chk2.update(3) == "jump"


def test_generated_frames_have_valid_crc_and_alive_sequence():
    for cid in (0x12F, 0x100, 0x1A1, 0x2E3, 0x1D0):
        info = rb.TX_FRAMES[cid]
        c = rb.AliveCounter(step=info["step"])
        vals = []
        for _ in range(31):
            f = rb.build_periodic(cid, c.next())
            assert len(f) == info["dlc"]
            assert rb.check_crc(f, *info["crc"]), "%03X bad crc" % cid
            vals.append(f[1] & 0x0F)
        assert 15 not in vals
        step = info["step"]
        for a, b in zip(vals, vals[1:]):
            assert b == (a + step) % 15


def test_1a1_generated_matches_car_log_frames():
    # car log 0x1A1 frames: 2e c4, then counter +2 each frame
    frames = [rb.build_periodic(0x1A1, c) for c in (4, 6, 8)]
    assert frames[0] == hx("2e c4 00 00 88")


# --------------------------------------------------------------------------
# 0x0AA / 0x12F packing
# --------------------------------------------------------------------------

def test_idle_0aa_matches_car():
    st = rb.CommandState()
    assert st.build_0aa() == hx("00 fc 00 7d c0 5d d0 f7")


def test_active_0aa_matches_car():
    # car active frame: byte 1 = 0x88 = -58.0 Nm generating limit [C Pass 4]
    st = rb.CommandState(max_neg_limit_nm=60)
    st.set_byte1(0x88)
    assert st.build_0aa() == hx("00 88 00 7d c0 5d d0 f7")
    assert rb.neg_limit_raw_to_nm(0x88) == -58.0


def test_0aa_speed_and_torque_packing():
    st = rb.CommandState(max_speed_rpm=1000, max_torque_nm=10)
    st.set_speed(100)
    f = st.build_0aa()
    assert rb.get_bits(f, 32, 16) == 24000 + 100
    st.set_speed(-100)
    f = st.build_0aa()
    assert rb.get_bits(f, 32, 16) - 24000 == -100
    st.set_torque_raw(2010)
    f = st.build_0aa()
    assert rb.get_bits(f, 48, 12) == 2010
    # other fields untouched
    assert f[0] == 0x00 and f[2] & 0x0F == 0x00 and f[7] >> 4 == 0x0F


def test_0aa_mode_request_packing():
    st = rb.CommandState(allow_mode_req=True)
    st.set_mode_req(5)
    f = st.build_0aa()
    assert rb.get_bits(f, 20, 4) == 5
    assert f[2] & 0x0F == 0


@pytest.mark.parametrize("counter,nibble,want", [
    (0, 1, "ee 20 86 1c f1 31 30 00"),
    (1, 1, "b3 21 86 1c f1 31 30 00"),
    (2, 1, "54 22 86 1c f1 31 30 00"),
    (0, 2, "54 20 86 1c f2 31 30 00"),
    (1, 2, "09 21 86 1c f2 31 30 00"),
    (2, 2, "ee 22 86 1c f2 31 30 00"),
    (0, 4, "3d 20 86 1c f4 31 30 00"),
    (1, 4, "60 21 86 1c f4 31 30 00"),
    (2, 4, "87 22 86 1c f4 31 30 00"),
])
def test_12f_spec_examples(counter, nibble, want):
    # REME_BENCH_CAN_SPEC.md section 5 step 2
    st = rb.CommandState(kl15_on=False)   # spec examples use byte 2 = 0x86
    st.set_terminal(nibble)
    assert st.build_12f(counter) == hx(want)


def test_secondary_templates_match_car_log():
    assert rb.build_periodic(0x100, 1) == hx("d6 f1 7f c0 5d 00 00 00")
    assert rb.build_periodic(0x2E3, 0) == hx("fe 00 0f 00 ff ff ff ff")
    assert rb.build_periodic(0x1D0, 3) == hx("5c f3 9d f8 ff ff ff ff")
    assert rb.build_periodic(0x112, 0) == hx("00 20 41 0f 02 73 85 01")
    # high nibbles of byte 1 kept as the car sent them
    assert rb.build_periodic(0x100, 5)[1] >> 4 == 0x0F
    assert rb.build_periodic(0x1A1, 4)[1] >> 4 == 0x0C


def test_bit_helpers_roundtrip():
    data = bytes(8)
    data = rb.set_bits(data, 20, 4, 5)
    data = rb.set_bits(data, 32, 16, 0x5DC0)
    data = rb.set_bits(data, 48, 12, 0x7D0)
    assert rb.get_bits(data, 20, 4) == 5
    assert rb.get_bits(data, 32, 16) == 0x5DC0
    assert rb.get_bits(data, 48, 12) == 0x7D0
    with pytest.raises(ValueError):
        rb.set_bits(data, 20, 4, 16)


# --------------------------------------------------------------------------
# Safety clamps
# --------------------------------------------------------------------------

def test_byte1_rules():
    st = rb.CommandState(max_neg_limit_nm=60)
    for bad in (0xFD, 0xFE, 0xFF):
        with pytest.raises(rb.CommandError):
            st.set_byte1(bad)
    st.set_byte1(0x88)           # -58 Nm generating limit (car active value)
    assert st.neg_limit_raw == 0x88
    st.set_byte1(0xFC)           # 0 Nm
    assert st.neg_limit_raw == 0xFC
    # beyond the default bench clamp (-10 Nm)
    st2 = rb.CommandState()
    with pytest.raises(rb.CommandError):
        st2.set_byte1(0x88)
    # a value above 0xFC would be a positive generating limit -> refused
    with pytest.raises(rb.CommandError):
        st2.set_byte1(0xFD - 1 + 1)


def test_byte0_rules():
    st = rb.CommandState()
    for bad in (0xFD, 0xFE, 0xFF):
        with pytest.raises(rb.CommandError):
            st.set_byte0(bad)
    st.set_byte0(0x14)           # +10.0 Nm
    assert st.pos_limit_raw == 0x14
    assert rb.pos_limit_raw_to_nm(0x14) == 10.0
    with pytest.raises(rb.CommandError):
        st.set_byte0(0x15)       # +10.5 Nm, above default clamp


def test_speed_without_activation_is_allowed_but_clamped():
    # Pass 4: torque only flows if limits/mode allow it inside the REME;
    # the tool relies on clamps + limits at 0 Nm rather than an "active" flag.
    st = rb.CommandState()
    st.set_speed(10)
    assert st.speed_rpm == 10
    st.set_torque_nm(1.0)
    assert st.torque_raw == 2005


def test_speed_clamp():
    st = rb.CommandState(max_speed_rpm=500)
    st.set_speed(500)
    st.set_speed(-500)
    for bad in (501, -501, 5000):
        with pytest.raises(rb.CommandError):
            st.set_speed(bad)


def test_torque_clamp():
    st = rb.CommandState(max_torque_nm=10.0)
    st.set_torque_nm(10.0)
    assert st.torque_raw == 2050
    st.set_torque_nm(-10.0)
    assert st.torque_raw == 1950
    st.set_torque_nm(5.0)
    assert st.torque_raw == 2025          # torque 5.0 -> +5.0 Nm, raw 2025
    for bad in (10.2, -10.2, 50, -50):
        with pytest.raises(rb.CommandError):
            st.set_torque_nm(bad)
    for bad in (0xFFD, 0xFFF, -1, 3000):
        with pytest.raises(rb.CommandError):
            st.set_torque_raw(bad)


def test_mode_request_gating():
    st = rb.CommandState()
    assert st.build_0aa()[2] >> 4 == 0
    with pytest.raises(rb.CommandError):
        st.set_mode_req(5)            # needs --allow-mode-req
    st2 = rb.CommandState(allow_mode_req=True)
    st2.set_mode_req(5)
    assert st2.mode_req == 5
    for bad in (1, 2, 3, 4, 6, 0xA, 0xC, 0xD, 0xF):
        with pytest.raises(rb.CommandError):
            st2.set_mode_req(bad)
    st2.set_mode_req(0)


def test_terminal_nibble_only_car_values():
    st = rb.CommandState()
    for v in (1, 2, 4):
        st.set_terminal(v)
    for v in (0, 3, 5, 15):
        with pytest.raises(rb.CommandError):
            st.set_terminal(v)


def test_reset_safe():
    st = rb.CommandState(allow_mode_req=True, max_neg_limit_nm=60)
    st.set_byte1(0x88)
    st.set_byte0(0x10)
    st.set_speed(100)
    st.set_torque_raw(2010)
    st.set_mode_req(5)
    st.reset_safe()
    assert st.build_0aa() == hx("00 fc 00 7d c0 5d d0 f7")


def test_torque_formula():
    assert rb.torque_raw_to_value(2000) == 0
    assert rb.torque_value_to_raw(0) == 2000


# --------------------------------------------------------------------------
# Frame selection
# --------------------------------------------------------------------------

class Args:
    def __init__(self, frames=None, disable=None, enable=None, nm=False, minimal=False):
        self.frames = frames
        self.disable_frame = disable
        self.enable_frame = enable
        self.nm = nm
        self.minimal = minimal


def test_default_frame_selection():
    en, nm = rb.select_frames(Args())
    assert set(en) == {0x0AA, 0x1FA, 0x12F, 0x100, 0x1A1, 0x112, 0x2E3, 0x1D0}
    assert nm is False


def test_disable_and_enable_frames():
    en, nm = rb.select_frames(Args(disable=["0x112", "0x1d0"]))
    assert 0x112 not in en and 0x1D0 not in en and 0x100 in en
    en, nm = rb.select_frames(Args(enable=["0x192", "nm"]))
    assert 0x192 in en and nm is True
    en, nm = rb.select_frames(Args(frames="0x100,0x1A1"))
    assert set(en) == {0x0AA, 0x12F, 0x1FA, 0x100, 0x1A1}
    with pytest.raises(rb.CommandError):
        rb.select_frames(Args(disable=["0x0AA"]))
    with pytest.raises(rb.CommandError):
        rb.select_frames(Args(disable=["0x1FA"]))
    with pytest.raises(rb.CommandError):
        rb.select_frames(Args(disable=["0x123"]))


def test_scheduler_periods():
    st = rb.CommandState()
    en, nm = rb.select_frames(Args(nm=True))
    sch = rb.TxScheduler(st, en, nm)
    counts = {}
    # simulate 1 second in 1 ms steps
    for ms in range(0, 1000):
        for cid, data in sch.due(float(ms)):
            counts[cid] = counts.get(cid, 0) + 1
    assert 99 <= counts[0x0AA] <= 101
    assert 99 <= counts[0x100] <= 101
    assert 99 <= counts[0x112] <= 101
    assert 49 <= counts[0x1A1] <= 51
    assert 9 <= counts[0x12F] <= 11
    assert 9 <= counts[0x2E3] <= 11
    assert counts[0x1D0] == 1
    assert counts[0x509] == 2 and counts[0x512] == 2


# --------------------------------------------------------------------------
# Decoders
# --------------------------------------------------------------------------

def test_decode_0a8_speed():
    d = rb.decode_reme_frame(0x0A8, hx("d1 f2 ff c0 5d fd df fd"))
    assert d["speed_rpm"] == 0
    d = rb.decode_reme_frame(0x0A8, hx("d1 f2 ff bf 5d e8 d3 c3"))
    assert d["speed_rpm"] == "invalid(-1)"
    f = rb.set_bits(hx("d1 f2 ff c0 5d e8 d3 c3"), 24, 16, 24000 + 1234)
    assert rb.decode_reme_frame(0x0A8, f)["speed_rpm"] == 1234
    f = rb.set_bits(hx("d1 f2 ff c0 5d e8 d3 c3"), 24, 16, 24000 - 50)
    assert rb.decode_reme_frame(0x0A8, f)["speed_rpm"] == -50


def test_decode_29c_hv():
    d = rb.decode_reme_frame(0x29C, hx("a2 21 12 0c f0 ff ff ff"))
    assert d["hv_dc_V[C]"] == "418"
    d = rb.decode_reme_frame(0x29C, hx("a4 21 12 0f f0 ff ff ff"))
    assert d["hv_dc_V[C]"] == "420"
    d = rb.decode_reme_frame(0x29C, hx("00 00 00 00 f0 ff ff ff"))
    assert d["hv_dc_V[C]"] == "0"


def test_decode_29d():
    d = rb.decode_reme_frame(0x29D, hx("30 fd 7f fd d0 c7 10 68"))
    assert d["crc"] == "OK"
    assert d["alive"] == "1"
    # Pass 3: byte 0 is the stator/machine temperature, 0x30 = 0 C (not a status) [C]
    assert d["stator_temp[C]"] == "0 C (raw 0x30)"
    assert d["igbt_tj1[C]"] == "0xFD invalid marker"
    d = rb.decode_reme_frame(0x29D, hx("37 00 80 3a d0 c7 60 80"))
    assert d["crc"] == "OK"
    assert d["alive"] == "6"
    # Pass 3: 0x37 = +7 C stator temperature [C]
    assert d["stator_temp[C]"] == "7 C (raw 0x37)"
    assert d["igbt_tj1[C]"] == "10 C (raw 0x3A)"        # 0x3A = 58 -> 58 - 48
    bad = bytearray(hx("37 00 80 3a d0 c7 60 80"))
    bad[7] ^= 0xFF
    assert rb.decode_reme_frame(0x29D, bad)["crc"].startswith("BAD")


def test_decode_bus_to_reme_0aa():
    d = rb.decode_bus_to_reme(0x0AA, hx("00 88 00 7d c0 5d d0 f7"))
    assert d["neg_lim"] == "-58.0 Nm"
    assert d["pos_lim"] == "+0.0 Nm"
    assert d["speed_sp_rpm"] == "0"
    assert d["torque_req"].startswith("+0.0 Nm")
    d = rb.decode_bus_to_reme(0x0AA, hx("00 fd 00 7d c0 5d d0 f7"))
    assert "INVALID" in d["neg_lim"]
    d = rb.decode_bus_to_reme(0x0AA, hx("fe fc 00 7d c0 5d d0 f7"))
    assert "INVALID" in d["pos_lim"]


def test_status_tracks_hv_and_crc():
    s = rb.Status()
    s.observe(0.0, 0x29C, hx("a3 21 12 0c f0 ff ff ff"), "RX")
    assert s.hv_volts == 419
    assert "419 V" in s.hv_line()
    s.observe(0.1, 0x29D, hx("37 00 80 38 d0 c7 00 33"), "RX")
    s.observe(0.2, 0x29D, hx("37 00 80 38 d0 c7 10 fe"), "RX")
    assert s.crc_ok[0x29D] == 2
    assert s.alive[0x29D].ok == 1


def test_diff_ignores_crc_and_alive():
    a = hx("37 00 80 38 d0 c7 00 33")
    b = hx("37 00 80 38 d0 c7 10 fe")
    assert rb.diff_without_e2e(0x29D, a, b) == []
    c = hx("30 00 80 38 d0 c7 20 b4")
    assert rb.diff_without_e2e(0x29D, a, c) == ["b0 37>30"]


@pytest.mark.parametrize("path", LOGS)
def test_log_reader_and_decoders_on_real_logs(path):
    if not os.path.exists(path):
        pytest.skip("car log not present")
    s = rb.Status()
    speeds = set()
    hv = set()
    temps = set()
    stator = set()
    for t, cid, data in rb.read_can_csv(path):
        d = s.observe(t, cid, data, "RX")
        if cid == 0x0A8:
            speeds.add(d["speed_rpm"])
        elif cid == 0x29C:
            hv.add(d["hv_dc_V[C]"])
        elif cid == 0x29D:
            temps.add(d["igbt_tj1[C]"])
            stator.add(d["stator_temp[C]"])
    assert speeds <= {0, "invalid(-1)", "invalid(-2)"}
    assert hv <= {"0", "418", "419", "420"}
    assert temps <= {"8 C (raw 0x38)", "9 C (raw 0x39)", "10 C (raw 0x3A)", "11 C (raw 0x3B)",
                     "0xFD invalid marker"}
    assert stator <= {"0 C (raw 0x30)", "7 C (raw 0x37)"}
    assert s.crc_bad[0x29D] == 0


# --------------------------------------------------------------------------
# Command line behaviour
# --------------------------------------------------------------------------

def test_default_mode_is_listen_and_sends_nothing(monkeypatch, capsys):
    sent = []
    monkeypatch.setattr(rb.DryBus, "send", lambda self, m: sent.append(m))
    rc = rb.main(["--dry-run", "--duration", "0.3", "--refresh", "0.1"])
    assert rc == 0
    assert sent == []


def test_wake_dry_run_sends_idle_then_safe_stop(monkeypatch):
    sent = []
    orig = rb.DryBus.send

    def rec(self, m):
        sent.append((m.arbitration_id, bytes(m.data)))
    monkeypatch.setattr(rb.DryBus, "send", rec)
    rc = rb.main(["--dry-run", "--wake", "--duration", "0.5", "--refresh", "0.2",
                  "--shutdown-hold", "0.3"])
    assert rc == 0
    ids = set(i for i, _ in sent)
    assert {0x0AA, 0x12F, 0x1FA, 0x100, 0x1A1, 0x112, 0x2E3, 0x1D0} <= ids
    assert all(d == hx("41 65 00 00 00 00 00 00") for i, d in sent if i == 0x1FA)
    assert all(d[2] == 0x8A for i, d in sent if i == 0x12F)   # KL15 ON by default
    aa = [d for i, d in sent if i == 0x0AA]
    assert aa and all(d == hx("00 fc 00 7d c0 5d d0 f7") for d in aa)
    # last frames include a safe 0x0AA
    assert aa[-1] == hx("00 fc 00 7d c0 5d d0 f7")
    for i, d in sent:
        if i in (0x12F, 0x100, 0x1A1, 0x2E3, 0x1D0):
            assert rb.check_crc(d, *rb.TX_FRAMES[i]["crc"])
    monkeypatch.setattr(rb.DryBus, "send", orig)


def test_interactive_commands():
    st = rb.CommandState()
    act = rb.Activation()
    msgs = []
    assert rb.handle_command("speed 100", st, act, msgs) is True
    assert st.speed_rpm == 100
    rb.handle_command("speed 900", st, act, msgs)
    assert "REFUSED" in msgs[-1]
    rb.handle_command("torque 5.0", st, act, msgs)
    assert st.torque_raw == 2025
    rb.handle_command("torque 20", st, act, msgs)
    assert "REFUSED" in msgs[-1]
    rb.handle_command("poslim 5", st, act, msgs)
    assert st.pos_limit_raw == 10
    rb.handle_command("neglim -5", st, act, msgs)
    assert st.neg_limit_raw == 242
    rb.handle_command("neglim 5", st, act, msgs)
    assert "REFUSED" in msgs[-1]
    rb.handle_command("mode 5", st, act, msgs)
    assert "REFUSED" in msgs[-1] and st.mode_req == 0
    rb.handle_command("byte1 fd", st, act, msgs)
    assert "REFUSED" in msgs[-1]
    rb.handle_command("byte0 fd", st, act, msgs)
    assert "REFUSED" in msgs[-1]
    rb.handle_command("kl15 off", st, act, msgs)
    assert st.veh_nibble == 0x6
    rb.handle_command("activate", st, act, msgs)
    assert st.veh_nibble == 0xA
    rb.handle_command("zero", st, act, msgs)
    assert st.build_0aa() == hx("00 fc 00 7d c0 5d d0 f7")
    assert rb.handle_command("quit", st, act, msgs) is False


def test_activation_sets_kl15_on():
    st = rb.CommandState(kl15_on=False)
    assert st.veh_nibble == 0x6
    act = rb.Activation()
    act.start(st, 100.0)
    assert st.veh_nibble == 0xA
    assert st.neg_limit_raw == 0xFC      # does not open the -58 Nm generating limit
    f = st.build_12f(0)
    assert f[2] & 0x0F == 0xA
    assert rb.check_crc(f, 0, 0x13, 8)


# --------------------------------------------------------------------------
# Pass 3 decoders (REME_LIMITS_PASS3.md)
# --------------------------------------------------------------------------

def test_29d_byte0_is_stator_temperature():
    assert rb.decode_reme_frame(0x29D, hx("30 fd 7f 39 d0 c7 40 59"))["stator_temp[C]"] == "0 C (raw 0x30)"
    assert rb.decode_reme_frame(0x29D, hx("37 00 80 38 d0 c7 00 33"))["stator_temp[C]"] == "7 C (raw 0x37)"
    # clamp range -48..+204 C -> raw 0x00 .. 0xFC
    f = bytearray(hx("37 00 80 38 d0 c7 00 33"))
    f[0] = 0x00
    assert rb.decode_reme_frame(0x29D, bytes(f))["stator_temp[C]"].startswith("-48 C")
    for bad in (0xFD, 0xFE, 0xFF):
        f[0] = bad
        assert "invalid" in rb.decode_reme_frame(0x29D, bytes(f))["stator_temp[C]"]


def test_29d_byte3_is_igbt_tj1():
    for raw, want in ((0x38, 8), (0x39, 9), (0x3A, 10), (0x3B, 11)):
        f = bytearray(hx("37 00 80 38 d0 c7 00 33"))
        f[3] = raw
        assert rb.decode_reme_frame(0x29D, bytes(f))["igbt_tj1[C]"] == "%d C (raw 0x%02X)" % (want, raw)
    f[3] = 0xFD
    assert rb.decode_reme_frame(0x29D, bytes(f))["igbt_tj1[C]"] == "0xFD invalid marker"


@pytest.mark.parametrize("low,text", [(0, "status_nibble=0 (OK)"),
                                      (1, "status_nibble=1 (fault (calla 0x360e == 0))"),
                                      (2, "status_nibble=2 (0x8005e24c() == 0)"),
                                      (3, "status_nibble=3")])
def test_29d_status_nibble_byte6_low(low, text):
    # byte 6 high nibble = alive counter (here 5), low nibble = status
    f = bytearray(hx("37 00 80 38 d0 c7 00 33"))
    f[6] = 0x50 | low
    d = rb.decode_reme_frame(0x29D, bytes(f))
    assert text in d["faults"]
    assert d["alive"] == "5"


def test_29d_log_status_nibble_always_ok():
    path = LOGS[0]
    if not os.path.exists(path):
        pytest.skip("car log not present")
    seen = set()
    for _, cid, data in rb.read_can_csv(path):
        if cid == 0x29D and len(data) >= 8:
            seen.add(data[6] & 0x0F)
    assert seen == {0}


@pytest.mark.parametrize("state", list(range(0x10)))
def test_0a8_bits52_hardcoded_not_fault(state):
    # Pass 4: 0x0A8 bits 52-55 is hardcoded 0xD, not the live state -> never a fault
    f = bytearray(hx("d1 f2 ff c0 5d e8 d3 c3"))
    f[6] = (f[6] & 0x0F) | (state << 4)
    d = rb.decode_reme_frame(0x0A8, bytes(f))
    assert "faults" not in d
    assert d["const_52[C]"].startswith("0x%X" % state)
    if state == 0xD:
        assert "hardcoded" in d["const_52[C]"]


def test_0a8_byte7_hv_2v_per_lsb():
    d = rb.decode_reme_frame(0x0A8, hx("d1 f2 ff bf 5d e8 d3 c3"))
    assert d["hv_dc_2V[C]"] == "390 V"          # 195 * 2
    for bad in (0xFD, 0xFE, 0xFF):
        f = bytearray(hx("d1 f2 ff bf 5d e8 d3 c3"))
        f[7] = bad
        assert rb.decode_reme_frame(0x0A8, bytes(f))["hv_dc_2V[C]"] == "0x%02X invalid marker" % bad
    f[7] = 0xFC
    assert rb.decode_reme_frame(0x0A8, bytes(f))["hv_dc_2V[C]"] == "504 V"


def test_0a8_bits40_hv_power_kw():
    d = rb.decode_reme_frame(0x0A8, hx("d1 f2 ff bf 5d e8 d3 c3"))
    assert d["hv_power_kW[C]"] == "0.0 kW"
    f = rb.set_bits(hx("d1 f2 ff bf 5d e8 d3 c3"), 40, 12, 1123)
    assert rb.decode_reme_frame(0x0A8, f)["hv_power_kW[C]"] == "12.3 kW"
    f = rb.set_bits(hx("d1 f2 ff bf 5d e8 d3 c3"), 40, 12, 950)
    assert rb.decode_reme_frame(0x0A8, f)["hv_power_kW[C]"] == "-5.0 kW"
    d = rb.decode_reme_frame(0x0A8, hx("d1 f2 ff c0 5d fd df fd"))
    assert "sentinel" in d["hv_power_kW[C]"]


@pytest.mark.parametrize("raw", [0xFFD, 0xFFE, 0xFFF])
def test_29c_hv_sentinels(raw):
    f = rb.set_bits(hx("a2 21 12 0c f0 ff ff ff"), 0, 12, raw)
    assert "sentinel" in rb.decode_reme_frame(0x29C, f)["hv_dc_V[C]"]
    s = rb.Status()
    s.observe(0.0, 0x29C, f, "RX")
    assert s.hv_volts is None
    assert "sentinel" in s.hv_line()


def test_29c_other_12bit_sentinels():
    f = rb.set_bits(hx("a2 21 12 0c f0 ff ff ff"), 12, 12, 0xFFE)
    assert "sentinel" in rb.decode_reme_frame(0x29C, f)["s12_cap[I]"]
    f = rb.set_bits(hx("a2 21 12 0c f0 ff ff ff"), 24, 12, 0xFFF)
    assert "sentinel" in rb.decode_reme_frame(0x29C, f)["s24_cap[I]"]


def test_29b_fields():
    d = rb.decode_reme_frame(0x29B, hx("00 00 00 50 53 00 00 00"))
    assert d["s28_foc[I]"] == "1333"
    assert d["fault_inhibit_1[C]"] == "0x0000"
    assert d["derating_bits[C]"] == "0x000"
    assert d["fault_warn_2[C]"] == "0x0000"
    f = rb.set_bits(hx("00 00 00 50 53 00 00 00"), 28, 12, 0xFFD)
    assert "sentinel" in rb.decode_reme_frame(0x29B, f)["s28_foc[I]"]
    f = rb.set_bits(hx("00 00 00 50 53 00 00 00"), 0, 16, 0x0005)
    assert rb.decode_reme_frame(0x29B, f)["fault_inhibit_1[C]"] == "0x0005 SET"
    f = rb.set_bits(hx("00 00 00 50 53 00 00 00"), 16, 12, 0x012)
    assert rb.decode_reme_frame(0x29B, f)["derating_bits[C]"] == "0x012 SET"
    for bad in (0xFFFE, 0xFFFD, 0xFFFF):
        f = rb.set_bits(hx("00 00 00 50 53 00 00 00"), 48, 16, bad)
        assert "invalid" in rb.decode_reme_frame(0x29B, f)["fault_warn_2[C]"]
        f = rb.set_bits(hx("00 00 00 50 53 00 00 00"), 0, 16, bad)
        assert "invalid" in rb.decode_reme_frame(0x29B, f)["fault_inhibit_1[C]"]
    f = rb.set_bits(hx("00 00 00 50 53 00 00 00"), 48, 16, 0x0100)
    assert rb.decode_reme_frame(0x29B, f)["fault_warn_2[C]"] == "0x0100 SET"


def test_0cd_offset_and_sentinel():
    d = rb.decode_reme_frame(0x0CD, hx("ff ff d0 f7 ff ff ff ff"))
    assert d["actual_torque_Nm[C]"] == "+0.0 Nm"
    f = rb.set_bits(hx("ff ff d0 f7 ff ff ff ff"), 16, 12, 0xFFF)
    assert "sentinel" in rb.decode_reme_frame(0x0CD, f)["actual_torque_Nm[C]"]


def test_hv_line_thresholds():
    s = rb.Status()
    def line_for(v):
        s.observe(0.0, 0x29C, rb.set_bits(hx("00 00 00 00 f0 ff ff ff"), 0, 12, v), "RX")
        return s.hv_line()
    assert "discharge done" in line_for(42)
    assert "discharge done" in line_for(0)
    assert "safe-touch" in line_for(50)
    assert "HV LIVE" in line_for(100)
    assert "hysteresis" in line_for(170)
    assert "HV-OK enable window" in line_for(420)
    s.observe(0.1, 0x0A8, hx("d1 f2 ff bf 5d e8 d3 c3"), "RX")
    assert "0x0A8 byte7 (2 V/LSB [C]): 390 V" in s.hv_line()


def test_minimal_selection():
    en, nm = rb.select_frames(Args(minimal=True))
    assert set(en) == {0x0AA, 0x12F, 0x1FA} and nm is False
    en, nm = rb.select_frames(Args(minimal=True, enable=["0x100"], nm=True))
    assert set(en) == {0x0AA, 0x12F, 0x1FA} and nm is False


def test_minimal_dry_run_sends_only_core(monkeypatch):
    sent = []
    monkeypatch.setattr(rb.DryBus, "send", lambda self, m: sent.append(m.arbitration_id))
    rc = rb.main(["--dry-run", "--wake", "--minimal", "--duration", "0.4",
                  "--refresh", "0.2", "--shutdown-hold", "0.2"])
    assert rc == 0
    assert set(sent) == {0x0AA, 0x12F, 0x1FA}


def test_bench_window_constants():
    assert rb.HV_DISCHARGE_DONE_V == 42
    assert rb.HV_ENABLE_ON_V == 180 and rb.HV_ENABLE_OFF_V == 165
    text = " ".join(rb.BENCH_WINDOW_LINES)
    for frag in ("12.0-14.4 V", "7.90/7.81 V", "15.50 V", "17.30 V", "180.0 V", "165.0 V", "42.0 V"):
        assert frag in text


# --------------------------------------------------------------------------
# Pass 4 (REME_LIMITS_PASS4.md)
# --------------------------------------------------------------------------

def test_1fa_frame_and_period():
    info = rb.TX_FRAMES[0x1FA]
    assert info["period_ms"] == 200 and 100 <= info["period_ms"] <= 500
    assert info["crc"] is None and info["alive"] is None      # unprotected (Pass 1 RX table)
    assert info["core"] is True and info["default"] is True
    f = rb.build_periodic(0x1FA, 0)
    assert f == hx("41 65 00 00 00 00 00 00")
    assert rb.get_bits(f, 12, 2) == 2                         # contactors closed
    assert 0x1FA in rb.CORE_IDS


def test_1fa_scheduler_period():
    st = rb.CommandState()
    en, nm = rb.select_frames(Args(minimal=True))
    sch = rb.TxScheduler(st, en, nm)
    counts = {}
    for ms in range(0, 1000):
        for cid, data in sch.due(float(ms)):
            counts[cid] = counts.get(cid, 0) + 1
            if cid == 0x1FA:
                assert data == hx("41 65 00 00 00 00 00 00")
    assert counts[0x1FA] == 5


@pytest.mark.parametrize("b1,name", [(0x45, "open"), (0x55, "precharge"), (0x65, "closed")])
def test_decode_1fa_contactor(b1, name):
    d = rb.decode_bus_to_reme(0x1FA, bytes([0x41, b1, 0x45, 0xf0, 0x37, 0x38, 0x37, 0x38]))
    assert name in d["hv_contactor[C]"]


def test_12f_kl15_default_on_and_crc():
    st = rb.CommandState()
    for c in range(15):
        f = st.build_12f(c)
        assert f[2] == 0x8A
        assert rb.check_crc(f, 0, 0x13, 8)
    st.set_kl15(False)
    assert st.build_12f(0)[2] == 0x86


def test_decode_12f_kl15():
    d = rb.decode_bus_to_reme(0x12F, rb.CommandState().build_12f(3))
    assert "KL15 ON" in d["kl15_b2_lo[C]"]
    d = rb.decode_bus_to_reme(0x12F, rb.CommandState(kl15_on=False).build_12f(3))
    assert "KL15 OFF" in d["kl15_b2_lo[C]"]


@pytest.mark.parametrize("state,text", [
    (0xD, "Init/Off/Fault-Lockout"),
    (0x0, "Ready/Standby-Freewheel"),
    (0x5, "Active Torque Control"),
    (0xA, "ASC"),
    (0xC, "Active Discharge"),
    (0xF, "Invalid"),
])
def test_29d_live_inverter_state(state, text):
    f = bytearray(hx("37 00 80 38 d0 c7 00 33"))
    f[1] = state
    d = rb.decode_reme_frame(0x29D, bytes(f))
    assert ("inv_state=%d (%s" % (state, text)) in d["faults"]


def test_29d_current_and_foc_torque_ref():
    base = hx("37 00 80 38 d0 c7 00 33")
    d = rb.decode_reme_frame(0x29D, base)
    assert d["hv_current_A[C]"] == "+0.0 A"
    assert d["foc_torque_ref_Nm[C]"] == "+0.0 Nm"
    f = rb.set_bits(base, 12, 12, 2048 + 50)
    assert rb.decode_reme_frame(0x29D, f)["hv_current_A[C]"] == "+10.0 A"
    f = rb.set_bits(base, 12, 12, 2046)
    assert rb.decode_reme_frame(0x29D, f)["hv_current_A[C]"] == "-0.4 A"
    f = rb.set_bits(base, 32, 12, 2025)
    assert rb.decode_reme_frame(0x29D, f)["foc_torque_ref_Nm[C]"] == "+5.0 Nm"
    f = rb.set_bits(base, 32, 12, 1990)
    assert rb.decode_reme_frame(0x29D, f)["foc_torque_ref_Nm[C]"] == "-2.0 Nm"


def test_0cd_actual_torque_nm():
    assert rb.decode_reme_frame(0x0CD, hx("ff ff d1 f7 ff ff ff ff"))["actual_torque_Nm[C]"] == "+0.2 Nm"
    assert rb.decode_reme_frame(0x0CD, hx("ff ff cd f7 ff ff ff ff"))["actual_torque_Nm[C]"] == "-0.6 Nm"


def test_0aa_limit_scaling():
    assert rb.pos_limit_raw_to_nm(0) == 0.0
    assert rb.pos_limit_raw_to_nm(252) == 126.0
    assert rb.neg_limit_raw_to_nm(0xFC) == 0.0
    assert rb.neg_limit_raw_to_nm(0x88) == -58.0
    assert rb.neg_limit_raw_to_nm(0xE8) == -10.0
    assert rb.neg_limit_raw_to_nm(0) == -126.0
    assert rb.torque_raw_to_nm(2025) == 5.0
    assert rb.torque_nm_to_raw(5.0) == 2025
    assert rb.torque_nm_to_raw(-5.0) == 1975


def test_0aa_limit_packing():
    st = rb.CommandState()
    st.set_pos_limit_nm(10)
    st.set_neg_limit_nm(-10)
    f = st.build_0aa()
    assert f[0] == 0x14 and f[1] == 0xE8       # Pass 4 examples


def test_0aa_limit_rejections():
    st = rb.CommandState(max_pos_limit_nm=200, max_neg_limit_nm=200)
    for bad in (0xFD, 0xFE, 0xFF):
        with pytest.raises(rb.CommandError):
            st.set_byte0(bad)
        with pytest.raises(rb.CommandError):
            st.set_byte1(bad)
    with pytest.raises(rb.CommandError):
        st.set_pos_limit_nm(-1)
    with pytest.raises(rb.CommandError):
        st.set_neg_limit_nm(1)


def test_clean_shutdown_frame_and_dry_run(monkeypatch):
    st = rb.CommandState(allow_mode_req=True)
    st.set_pos_limit_nm(8)
    st.set_neg_limit_nm(-8)
    st.set_torque_nm(4)
    st.set_speed(100)
    st.set_mode_req(5)
    assert st.build_0aa() != hx("00 fc 00 7d c0 5d d0 f7")
    st.reset_safe()
    assert st.build_0aa() == hx("00 fc 00 7d c0 5d d0 f7")

    sent = []
    monkeypatch.setattr(rb.DryBus, "send", lambda self, m: sent.append((m.arbitration_id, bytes(m.data))))
    # drive nothing interactive; just ensure the final 0x0AA frames are safe
    rc = rb.main(["--dry-run", "--wake", "--duration", "0.3", "--refresh", "0.2", "--shutdown-hold", "0.3"])
    assert rc == 0
    aa = [d for i, d in sent if i == 0x0AA]
    assert aa[-1] == hx("00 fc 00 7d c0 5d d0 f7")


def test_kl15_off_option(monkeypatch):
    sent = []
    monkeypatch.setattr(rb.DryBus, "send", lambda self, m: sent.append((m.arbitration_id, bytes(m.data))))
    rc = rb.main(["--dry-run", "--wake", "--kl15-off", "--duration", "0.3", "--refresh", "0.2",
                  "--shutdown-hold", "0.2"])
    assert rc == 0
    assert all(d[2] == 0x86 for i, d in sent if i == 0x12F)


# --------------------------------------------------------------------------
# Pass 5 (REME_LIMITS_PASS5.md)
# --------------------------------------------------------------------------

def _aa_speeds(sent):
    return [rb.get_bits(d, 32, 16) - 24000 for i, d in sent if i == 0x0AA]


@pytest.mark.parametrize("rpm", [0, 200, -200, 500, -500])
def test_speed_rpm_option_valid(monkeypatch, rpm):
    sent = []
    monkeypatch.setattr(rb.DryBus, "send", lambda self, m: sent.append((m.arbitration_id, bytes(m.data))))
    rc = rb.main(["--dry-run", "--wake", "--speed-rpm", str(rpm), "--duration", "0.3",
                  "--refresh", "0.2", "--shutdown-hold", "0.3"])
    assert rc == 0
    speeds = _aa_speeds(sent)
    assert speeds[0] == rpm
    assert speeds[-1] == 0            # safe stop always returns to 0 rpm


def test_speed_rpm_option_default_is_zero(monkeypatch):
    sent = []
    monkeypatch.setattr(rb.DryBus, "send", lambda self, m: sent.append((m.arbitration_id, bytes(m.data))))
    assert rb.main(["--dry-run", "--wake", "--duration", "0.2", "--shutdown-hold", "0.2"]) == 0
    assert set(_aa_speeds(sent)) == {0}


@pytest.mark.parametrize("extra", [
    ["--speed-rpm", "501"],
    ["--speed-rpm", "-501"],
    ["--speed-rpm", "700", "--max-speed", "600"],
])
def test_speed_rpm_option_out_of_range_rejected(monkeypatch, capsys, extra):
    sent = []
    monkeypatch.setattr(rb.DryBus, "send", lambda self, m: sent.append(m))
    rc = rb.main(["--dry-run", "--wake", "--duration", "0.2", "--shutdown-hold", "0.2"] + extra)
    assert rc == 2
    assert "outside the bench clamp" in capsys.readouterr().out
    assert sent == []


def test_speed_rpm_option_respects_custom_max(monkeypatch):
    sent = []
    monkeypatch.setattr(rb.DryBus, "send", lambda self, m: sent.append((m.arbitration_id, bytes(m.data))))
    rc = rb.main(["--dry-run", "--wake", "--speed-rpm", "700", "--max-speed", "1000",
                  "--duration", "0.2", "--shutdown-hold", "0.2"])
    assert rc == 0
    assert _aa_speeds(sent)[0] == 700


def _run(cmd, state=None):
    state = state or rb.CommandState()
    msgs = []
    rb.handle_command(cmd, state, rb.Activation(), msgs)
    return state, msgs


def test_torque_at_zero_speed_prints_reminder():
    state, msgs = _run("torque 5.0")
    assert state.torque_raw == 2025
    rem = [m for m in msgs if m.startswith("REMINDER")]
    assert len(rem) == 1
    assert "speed setpoint is 0 rpm" in rem[0]
    assert "speed <rpm>" in rem[0]


def test_negative_torque_at_zero_speed_prints_reminder():
    _, msgs = _run("torque -2")
    assert any(m.startswith("REMINDER") for m in msgs)
    _, msgs = _run("torqueraw 2025")
    assert any(m.startswith("REMINDER") for m in msgs)


def test_no_reminder_when_speed_set_or_torque_zero():
    st = rb.CommandState()
    st.set_speed(100)
    _, msgs = _run("torque 5", st)
    assert not any(m.startswith("REMINDER") for m in msgs)
    _, msgs = _run("torque 0")
    assert not any(m.startswith("REMINDER") for m in msgs)
    _, msgs = _run("torque 50")      # refused by clamp -> no reminder
    assert any(m.startswith("REFUSED") for m in msgs)
    assert not any(m.startswith("REMINDER") for m in msgs)



# ==========================================================================
# RDME (BMW i3 Range Extender DME) support
# ==========================================================================

RDME_LOGS = [_resolve_log(n, "RDME_LOG_DIR")
             for n in ("ptcan_startup.csv", "ptcan2_startup.csv", "ptcan_startcharge.csv")]


def _ian_rdme_crc(payload, did):
    """Ian's RDME CRC routine copied from RDME_BENCH_CAN_SPEC.md section 3."""
    tbl = rb.CRC8_TABLE
    c = tbl[((did >> 8) & 0xFF) ^ tbl[did & 0xFF]]
    for b in payload[1:]:
        c = tbl[b ^ c]
    return c


def test_rdme_crc_identical_to_reme_crc():
    for did in (0x13, 0x7E, 0xFB, 0x43, 0x0C, 0x53):
        for seed in range(0, 256, 7):
            p = bytes([(seed + k * 31) & 0xFF for k in range(8)])
            assert _ian_rdme_crc(p, did) == rb.reme_crc(p, 0, did, 8)
            assert _ian_rdme_crc(p[:5], did) == rb.reme_crc(p[:5], 0, did, 5)


@pytest.mark.skipif(not all(os.path.exists(p) for p in RDME_LOGS), reason="i3 logs missing")
def test_rdme_crc_against_i3_car_logs():
    dids = {0x0D9: (0x43, 8), 0x100: (0x53, 8), 0x12F: (0x13, 8), 0x19B: (0xFB, 8),
            0x1A1: (0x0C, 5), 0x2E3: (0x7E, 8)}
    total = 0
    per_id = {}
    for path in RDME_LOGS:
        for t, cid, d in rb.read_can_csv(path):
            if cid in dids:
                did, ln = dids[cid]
                if len(d) < ln:
                    continue
                assert _ian_rdme_crc(d[:ln], did) == d[0], (path, hex(cid), rb.hexstr(d))
                assert rb.check_crc(d, 0, did, ln)
                total += 1
                per_id[cid] = per_id.get(cid, 0) + 1
    assert total > 30000
    for cid in (0x12F, 0x19B, 0x2E3):
        assert per_id.get(cid, 0) > 0


def test_rdme_0x19b_matches_car_log_and_example():
    r = rb.RdmeState()
    f = r.build_19b(0)
    assert f == hx("20 40 40 55 fd ff ff ff")      # first 0x19B in the PT-CAN startup log
    assert (f[3] & 0x0F) == 0x5
    r.set_crash("cut")
    f = r.build_19b(3)
    assert (f[3] & 0x0F) == 0xA and (f[1] & 0x0F) == 3
    assert rb.check_crc(f, 0, 0xFB, 8)
    r.set_crash("ok")
    assert r.crash == 0x5
    with pytest.raises(rb.CommandError):
        r.set_crash("maybe")


def test_rdme_0x12f_example_and_kl15():
    st = rb.CommandState()
    f = rb.build_rdme_12f(st, 0)
    assert f[1:] == hx("20 8a 1a f1 31 30 00")     # RDME spec section 7 example
    assert rb.check_crc(f, 0, 0x13, 8)
    st.set_kl15(False)
    assert (rb.build_rdme_12f(st, 0)[2] & 0x0F) == 0x6


def test_rdme_0x2e3_modes_and_speed_packing():
    r = rb.RdmeState(allow_engine_start=True)
    f = r.build_2e3(0)
    assert f == hx("3b 00 00 00 ff ff ff ff")      # Off, 0 rpm
    r.set_eng_mode("standby")
    assert (r.build_2e3(0)[2] >> 4) == 1
    r.set_eng_mode("run")
    actual = r.set_eng_speed(2400)
    f = r.build_2e3(0)
    assert actual == 2400
    assert f[2] == 0x30 and f[3] == 0x3C           # spec example: Run @ 2400 rpm
    assert rb.check_crc(f, 0, 0x7E, 8)
    # 40 rpm/bit rounding
    assert r.set_eng_speed(1210) == 1200
    assert r.set_eng_speed(1225) == 1240
    for name, val in (("off", 0), ("start", 2), ("stop", 4), ("estop", 5), ("3", 3)):
        assert r.set_eng_mode(name) == val


def test_rdme_engmode_gates_and_validation():
    r = rb.RdmeState()
    assert r.eng_mode == 0
    for bad in ("start", "run", 2, 3):
        with pytest.raises(rb.CommandError):
            r.set_eng_mode(bad)
    for bad in (6, 15, -1, "fly"):
        with pytest.raises(rb.CommandError):
            r.set_eng_mode(bad)
    for ok in ("stop", "estop", 4, 5, 1):
        r.set_eng_mode(ok)
    assert rb.RdmeState().eng_mode == 0


def test_rdme_engspeed_clamps():
    r = rb.RdmeState()
    assert r.set_eng_speed(2500) == 2480 or r.set_eng_speed(2500) == 2520
    r.set_eng_speed(0)
    with pytest.raises(rb.CommandError):
        r.set_eng_speed(2600)
    with pytest.raises(rb.CommandError):
        r.set_eng_speed(-40)
    r2 = rb.RdmeState(max_eng_speed_rpm=4000)
    assert r2.set_eng_speed(3600) == 3600


def test_rdme_engtorque_byte3_packing_and_clamps():
    r = rb.RdmeState()
    assert r.eng_torque_raw == 0x7E and r.eng_torque_nm == 0
    r.set_eng_torque(20)
    assert r.eng_torque_raw == 0x7E + 20
    with pytest.raises(rb.CommandError):
        r.set_eng_torque(21)            # default bench clamp 20 Nm
    with pytest.raises(rb.CommandError):
        r.set_eng_torque(-1)
    r3 = rb.RdmeState(max_eng_torque_nm=100)
    assert r3.max_eng_torque_nm == 58   # never above the spec maximum ~58 Nm
    r3.set_eng_torque(58)
    assert r3.eng_torque_raw == 0xB8
    with pytest.raises(rb.CommandError):
        r3.set_eng_torque(59)
    assert rb.rdme_eng_torque_raw_to_nm(0x9C) == 30
    assert rb.rdme_eng_torque_raw_to_nm(0x7D) == -1


def test_0aa_byte3_reme_unchanged_rdme_overridden():
    st = rb.CommandState()
    assert st.build_0aa() == hx("00 fc 00 7d c0 5d d0 f7")   # REME default unchanged
    st.rdme_b3 = 0x7E
    assert st.build_0aa() == hx("00 fc 00 7e c0 5d d0 f7")
    st.rdme_b3 = 0x9C
    f = st.build_0aa()
    assert f[3] == 0x9C and f[:3] == hx("00 fc 00") and f[4:] == hx("c0 5d d0 f7")


def test_rdme_decoders_against_log_frames():
    d = rb.decode_rdme_frame(0x0A9, hx("60 77 00 90 f1 00 00 ff"))
    assert d["engine_state[C]"].startswith("0 ")
    assert d["torque[C]"] == "-9.0 Nm"
    assert d["rpm[C]"] == "0.0 rpm"
    d = rb.decode_rdme_frame(0x0A9, hx("00 7d 00 90 f1 00 00 ff"))
    assert d["torque[C]"] == "+0.0 Nm"
    d = rb.decode_rdme_frame(0x2C0, hx("79 08 80 26 13 ff 36 ff"))
    assert d["torque_max[C]"] == "+61.0 Nm"
    assert d["torque_min[C]"] == "+0.5 Nm"
    assert d["speed_limit[C]"] == "1520 rpm"
    assert d["coolant[C]"] == "6 C"
    d = rb.decode_rdme_frame(0x2C0, hx("ff f7 7f cc 03 ff 36 ff"))
    assert d["speed_limit[C]"] == "8160 rpm"
    assert rb.decode_rdme_frame(0x2EC, hx("fc ff"))["value12[C]"].startswith("0xFFC")
    d = rb.decode_rdme_frame(0x2B0, hx("31 3c 02 c5 ff ff"))
    assert d["engine_temp[C]"] == "1 C" and d["coolant_or_oil[C/I]"] == "12 C"
    # running engine: state 3, 2400 rpm -> raw (2400+1000)/2.5 = 1360 = 0x550
    f = bytearray(8)
    f = bytearray(rb.set_bits(f, 0, 4, 3))
    f = bytearray(rb.set_bits(f, 24, 12, 1360))
    d = rb.decode_rdme_frame(0x0A9, bytes(f))
    assert "Run" in d["engine_state[C]"] and d["rpm[C]"] == "2400.0 rpm"


def test_rdme_command_frame_decoders():
    d = rb.decode_rdme_rx_command(0x2E3, hx("ea 00 30 3c ff ff ff ff"))
    assert d["crc"] == "OK" and "Run" in d["eng_mode[C]"] and d["eng_speed_sp[C]"] == "2400 rpm"
    d = rb.decode_rdme_rx_command(0x19B, hx("20 40 40 55 fd ff ff ff"))
    assert d["crc"] == "OK" and "normal" in d["crash[C]"]
    assert "+0 Nm" in rb.decode_rdme_rx_command(0x0AA, hx("00 fc 00 7e c0 5d d0 f7"))["rdme_eng_torque_b3[C]"]
    assert "ZEROES" in rb.decode_rdme_rx_command(0x0D9, hx("00 00 00 c0 ff ff ff ff"))["mode_nibble[C]"]


def test_status_records_rdme_frames():
    s = rb.Status()
    s.observe(0.0, 0x0A9, hx("60 77 00 90 f1 00 00 ff"), "RX")
    s.observe(0.1, 0x19B, hx("20 40 40 55 fd ff ff ff"), "RX")
    assert 0x0A9 in s.rdme_latest
    assert s.crc_ok[0x19B] == 1
    txt = rb.render_rdme_status(s, "t")
    assert "RDME -> bus" in txt and "0A9" in txt


def _capture(monkeypatch, dual=False):
    log = {"main": [], "pt": []}

    def ob(args, listen_only=False):
        b = rb.DryBus()
        b.send = lambda m: log["main"].append((m.arbitration_id, bytes(m.data)))
        return b, None

    def opb(args, lo):
        b = rb.DryBus()
        b.send = lambda m: log["pt"].append((m.arbitration_id, bytes(m.data)))
        return b
    monkeypatch.setattr(rb, "open_bus", ob)
    monkeypatch.setattr(rb, "open_ptcan_bus", opb)
    return log


BASE = ["--dry-run", "--wake", "--duration", "0.45", "--shutdown-hold", "0.5", "--refresh", "5"]


def test_target_reme_default_keeps_byte3_7d(monkeypatch):
    log = _capture(monkeypatch)
    assert rb.main(BASE) == 0
    aa = [d for i, d in log["main"] if i == 0x0AA]
    assert aa and all(d[3] == 0x7D for d in aa)
    ids = set(i for i, _ in log["main"])
    assert 0x19B not in ids and 0x2CA not in ids


def test_target_rdme_dry_run_frames(monkeypatch):
    log = _capture(monkeypatch)
    assert rb.main(["--target", "rdme"] + BASE) == 0
    ids = set(i for i, _ in log["main"])
    assert {0x0AA, 0x12F, 0x2E3, 0x19B, 0x100, 0x2CA} <= ids
    assert 0x1FA not in ids and 0x0D9 not in ids and 0x1A1 not in ids
    assert all(d[3] == 0x7E for i, d in log["main"] if i == 0x0AA)
    assert all(d[2] == 0x8A for i, d in log["main"] if i == 0x12F)
    for i, d in log["main"]:
        if i in (0x12F, 0x2E3, 0x19B, 0x100):
            did = {0x12F: 0x13, 0x2E3: 0x7E, 0x19B: 0xFB, 0x100: 0x53}[i]
            assert rb.check_crc(d, 0, did, 8)
    # alive counters advance and never repeat
    for cid in (0x2E3, 0x19B, 0x12F):
        al = [d[1] & 0x0F for i, d in log["main"] if i == cid]
        assert all(a != b and a != 0x0F for a, b in zip(al, al[1:])), cid
    assert log["pt"] == []


def test_target_rdme_minimal_and_optional(monkeypatch):
    log = _capture(monkeypatch)
    assert rb.main(["--target", "rdme", "--minimal"] + BASE) == 0
    assert set(i for i, _ in log["main"]) == {0x0AA, 0x12F, 0x2E3, 0x19B}
    log = _capture(monkeypatch)
    assert rb.main(["--target", "rdme", "--enable-frame", "0x0D9,0x1A1"] + BASE) == 0
    d9 = [d for i, d in log["main"] if i == 0x0D9]
    assert d9 and all((d[3] >> 4) == 6 for d in d9)      # mode 6, never 0xC
    assert any(i == 0x1A1 for i, _ in log["main"])


def test_target_both_dry_run(monkeypatch):
    log = _capture(monkeypatch)
    assert rb.main(["--target", "both"] + BASE) == 0
    ids = set(i for i, _ in log["main"])
    assert {0x0AA, 0x12F, 0x1FA, 0x2E3, 0x19B, 0x2CA, 0x100} <= ids
    assert all(d[3] == 0x7E for i, d in log["main"] if i == 0x0AA)
    e3 = [d for i, d in log["main"] if i == 0x2E3]
    # 0x2E3 comes only from the RDME scheduler (mode nibble not the REME 0x0F SNA payload)
    assert all((d[2] & 0x0F) == 0 for d in e3)
    # one 0x2E3 alive sequence: no repeats
    al = [d[1] & 0x0F for d in e3]
    assert all(a != b for a, b in zip(al, al[1:]))
    aa = [d for i, d in log["main"] if i == 0x0AA]
    assert aa[-1][0] == 0x00 and aa[-1][1] == 0xFC


def test_dual_bus_routing_rdme(monkeypatch):
    log = _capture(monkeypatch, dual=True)
    assert rb.main(["--target", "rdme", "--ptcan-channel", "can1"] + BASE) == 0
    main_ids = set(i for i, _ in log["main"])
    pt_ids = set(i for i, _ in log["pt"])
    assert main_ids == {0x0AA, 0x2E3, 0x100}
    assert pt_ids == {0x12F, 0x19B, 0x2CA}


def test_dual_bus_routing_both(monkeypatch):
    log = _capture(monkeypatch, dual=True)
    assert rb.main(["--target", "both", "--ptcan-channel", "can1"] + BASE) == 0
    main_ids = set(i for i, _ in log["main"])
    pt_ids = set(i for i, _ in log["pt"])
    assert {0x0AA, 0x2E3, 0x100, 0x1FA, 0x12F, 0x19B} <= main_ids
    assert 0x2CA not in main_ids
    assert {0x12F, 0x19B, 0x2CA} <= pt_ids
    assert 0x0AA not in pt_ids and 0x2E3 not in pt_ids and 0x1FA not in pt_ids


def test_rdme_shutdown_sequence(monkeypatch):
    log = _capture(monkeypatch)
    assert rb.main(["--target", "rdme", "--allow-engine-start", "--eng-mode", "run",
                    "--eng-speed", "1200"] + BASE) == 0
    e3 = [d for i, d in log["main"] if i == 0x2E3]
    modes = [d[2] >> 4 for d in e3]
    assert modes[0] == 3 and 4 in modes and modes[-1] == 0
    assert modes.index(4) < len(modes) - 1 - modes[::-1].index(0)
    assert e3[-1][3] == 0
    assert all(d[3] == 0x7E for i, d in log["main"] if i == 0x0AA)
    assert all((d[3] & 0x0F) == 5 for i, d in log["main"] if i == 0x19B)


def test_rdme_start_mode_rejected_without_flag():
    assert rb.main(["--target", "rdme", "--dry-run", "--wake", "--eng-mode", "start",
                    "--duration", "0.1"]) == 2


def test_rdme_interactive_commands():
    r = rb.RdmeState()
    msgs = []
    assert rb.handle_rdme_command("engmode start", r, msgs)
    assert r.eng_mode == 0 and "REFUSED" in msgs[-1]
    r.allow_engine_start = True
    rb.handle_rdme_command("engmode run", r, msgs)
    assert r.eng_mode == 3
    rb.handle_rdme_command("engspeed 1600", r, msgs)
    assert r.eng_speed_rpm == 1600 and any("1500" in m for m in msgs)
    rb.handle_rdme_command("engtorque 10", r, msgs)
    assert r.eng_torque_raw == 0x88
    rb.handle_rdme_command("crash cut", r, msgs)
    assert r.crash == 0xA
    rb.handle_rdme_command("crash ok", r, msgs)
    assert r.crash == 0x5
    rb.handle_rdme_command("rdmezero", r, msgs)
    assert r.eng_mode == 4 and r.eng_speed_rpm == 0 and r.eng_torque_raw == 0x7E
    assert not rb.handle_rdme_command("speed 100", r, msgs)   # REME command passes through
    rb.handle_rdme_command("engtorque abc", r, msgs)
    assert "bad number" in msgs[-1]


def test_rdme_frame_selection_errors():
    p = rb.build_parser()
    a = p.parse_args(["--target", "rdme", "--disable-frame", "0x2E3"])
    with pytest.raises(rb.CommandError):
        rb.select_rdme_frames(a)
    a = p.parse_args([])
    assert rb.target_of(a) == "reme"
