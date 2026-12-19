"""Tests for reme_dash.py (browser dashboard for the REME / RDME bench).

Run from this folder:
    python3 -m pytest -q

Replay tests skip when no car logs are present. Optional environment variables:
    REME_LOG_DIR   folder with ptcan2_startup.csv
    RDME_LOG_DIR   folder with ptcan_startup.csv
"""
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, HERE)

import reme_bench as rb  # noqa: E402
import reme_dash as rd  # noqa: E402


def _replay_candidates(filename, env_name):
    paths = []
    env = os.environ.get(env_name)
    if env:
        if os.path.isfile(env):
            paths.append(env)
        else:
            paths.append(os.path.join(env, filename))
    paths.extend([
        os.path.join(HERE, "logs", filename),
        os.path.join(REPO_ROOT, "logs", filename),
    ])
    return paths


REPLAY_CANDIDATES = _replay_candidates("ptcan2_startup.csv", "REME_LOG_DIR")
RDME_REPLAY_CANDIDATES = _replay_candidates("ptcan_startup.csv", "RDME_LOG_DIR")


def make_dash(**kw):
    argv = []
    for k, v in kw.items():
        flag = "--" + k.replace("_", "-")
        if v is True:
            argv.append(flag)
        elif v is not False and v is not None:
            argv += [flag, str(v)]
    args = rd.build_parser().parse_args(argv)
    args.shutdown_hold = kw.get("shutdown_hold", 0.4)
    return rd.Dash(args)


def wait_until(fn, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if fn():
            return True
        time.sleep(0.05)
    return False


def arm(dash):
    return dash.control({"action": "arm", "on": True, "confirm": True})


@pytest.fixture
def demo():
    d = make_dash(demo=True, target="both")
    d.start()
    yield d
    d.shutdown()


# ---------------------------------------------------------------------------
# helpers: number extraction from reme_bench decoded text
# ---------------------------------------------------------------------------

def test_num_helper_reads_decoded_text():
    assert rd.num("+12.4 Nm") == 12.4
    assert rd.num("-3 C (raw 0x2D)") == -3
    assert rd.num("358") == 358
    assert rd.num("0xFFD invalid/fault sentinel") is None
    assert rd.num("invalid") is None
    assert rd.num(None) is None
    assert rd.lead_int("5 (Active Torque Control)") == 5
    assert rd.meaning("5 (Active Torque Control)") == "Active Torque Control"


# ---------------------------------------------------------------------------
# demo mode
# ---------------------------------------------------------------------------

def test_demo_starts_listen_only_and_decodes_telemetry(demo):
    assert wait_until(lambda: demo.snapshot()["reme"]["hv_v"] is not None)
    s = demo.snapshot()
    assert s["source"] == "demo"
    assert s["armed"] is False
    assert s["tx_state"] == "LISTEN-ONLY"
    assert s["mode_label"] == "DEMO"
    r = s["reme"]
    assert r["speed_rpm"] == 0
    assert r["stator_temp_c"] == pytest.approx(21, abs=2)
    assert r["igbt_tj1_c"] == pytest.approx(24, abs=2)
    assert r["inv_state"] == 0xD
    assert r["crc_29d"] == "OK"
    assert s["rdme"]["rpm"] == 0
    assert s["rdme"]["engine_state"] == 0
    # nothing transmitted while listen-only
    time.sleep(0.3)
    assert not [f for f in demo.frame_table() if f["dir"] == "TX"]


def test_demo_responds_to_controls_after_arming(demo):
    arm(demo)
    assert demo.armed
    # HV comes up in the simulated bench
    assert wait_until(lambda: (demo.snapshot()["reme"]["hv_v"] or 0) >= 180, timeout=8)
    demo.control({"action": "mode", "value": 5, "unlock": True})
    demo.control({"action": "poslim", "value": 8})
    demo.control({"action": "speed", "value": 250})
    demo.control({"action": "torque", "value": 5})
    demo.control({"action": "engmode", "value": 3, "unlock": True})
    demo.control({"action": "engtorque", "value": 6})
    assert wait_until(lambda: (demo.snapshot()["reme"]["speed_rpm"] or 0) > 150, timeout=8)
    s = demo.snapshot()
    assert s["reme"]["inv_state"] == 5
    assert s["reme"]["actual_torque_nm"] > 1.0
    assert s["hv"]["state"] == "live"
    assert wait_until(lambda: (demo.snapshot()["rdme"]["rpm"] or 0) > 1000, timeout=8)
    assert demo.snapshot()["rdme"]["engine_state"] == 3
    assert wait_until(lambda: s["rdme"]["crash"] is not None or demo.snapshot()["rdme"]["crash"] is not None)
    assert demo.snapshot()["rdme"]["crash_value"] == 5
    tx_ids = {f["id"] for f in demo.frame_table() if f["dir"] == "TX"}
    for need in ("0AA", "12F", "1FA", "2E3", "19B"):
        assert need in tx_ids
    # transmitted E2E frames have good CRCs
    for f in demo.frame_table():
        if f["dir"] == "TX" and f["crc"] != "-":
            assert f["crc"] == "OK", f


def test_demo_speed_warning_when_torque_at_zero_speed(demo):
    arm(demo)
    demo.control({"action": "torque", "value": 2})
    assert demo.snapshot()["speed_warning"]
    demo.control({"action": "speed", "value": 100})
    assert demo.snapshot()["speed_warning"] is None


def test_history_is_recorded(demo):
    assert wait_until(lambda: len(demo.history_json(60)["rows"]) >= 3)
    h = demo.history_json(60)
    assert h["keys"][0] == "t"
    assert len(h["rows"][0]) == len(h["keys"])


# ---------------------------------------------------------------------------
# replay mode with real car logs
# ---------------------------------------------------------------------------

def _first_existing(paths):
    for p in paths:
        if os.path.exists(p):
            return p
    return None


@pytest.mark.skipif(_first_existing(REPLAY_CANDIDATES) is None, reason="PT-CAN2 car log not found")
def test_replay_reme_car_log_decodes_and_cannot_arm():
    path = _first_existing(REPLAY_CANDIDATES)
    d = make_dash(replay=path, replay_speed=20)
    d.start()
    try:
        assert wait_until(lambda: d.snapshot()["reme"]["hv_v"] is not None, timeout=15)
        s = d.snapshot()
        assert s["source"] == "replay"
        assert s["mode_label"] == "REPLAY"
        ids = {f["id"] for f in d.frame_table()}
        assert "29D" in ids and "0A8" in ids
        assert all(f["dir"] == "RX" for f in d.frame_table())
        with d.status.lock:
            assert sum(d.status.crc_bad.values()) == 0
            assert sum(d.status.crc_ok.values()) > 0
        with pytest.raises(rd.DashError):
            arm(d)
        assert d.armed is False
    finally:
        d.shutdown()


@pytest.mark.skipif(_first_existing(RDME_REPLAY_CANDIDATES) is None, reason="PT-CAN car log not found")
def test_replay_rdme_ptcan_log_decodes_engine_frames():
    path = _first_existing(RDME_REPLAY_CANDIDATES)
    d = make_dash(replay=path, replay_speed=20, target="rdme")
    d.start()
    try:
        assert wait_until(lambda: d.snapshot()["rdme"]["rpm"] is not None, timeout=15)
        s = d.snapshot()
        assert s["rdme"]["engine_state"] is not None
        ids = {f["id"] for f in d.frame_table()}
        assert "0A9" in ids
    finally:
        d.shutdown()


# ---------------------------------------------------------------------------
# safety gates (direct API on the Dash object)
# ---------------------------------------------------------------------------

def test_commands_refused_while_listen_only(demo):
    for req in ({"action": "torque", "value": 1}, {"action": "mode", "value": 5, "unlock": True},
                {"action": "poslim", "value": 2}, {"action": "kl15", "on": False},
                {"action": "engmode", "value": 3, "unlock": True}, {"action": "crash", "value": "cut"}):
        with pytest.raises(rd.DashError) as e:
            demo.control(req)
        assert "Listen-only" in str(e.value)
    c = demo.snapshot()["cmd"]
    assert c["torque_nm"] == 0 and c["mode"] == 0 and c["eng_mode"] == 0


def test_arm_requires_confirmation(demo):
    with pytest.raises(rd.DashError):
        demo.control({"action": "arm", "on": True})
    assert demo.armed is False


def test_mode5_and_engine_start_need_unlock(demo):
    arm(demo)
    with pytest.raises(rd.DashError):
        demo.control({"action": "mode", "value": 5})
    assert demo.state.mode_req == 0
    with pytest.raises(rd.DashError):
        demo.control({"action": "mode", "value": 3, "unlock": True})   # only 0 and 5 are valid
    demo.control({"action": "mode", "value": 5, "unlock": True})
    assert demo.state.mode_req == 5
    for m in (2, 3):
        with pytest.raises(rd.DashError):
            demo.control({"action": "engmode", "value": m})
        assert demo.rdme.eng_mode == 0
    demo.control({"action": "engmode", "value": 2, "unlock": True})
    assert demo.rdme.eng_mode == 2


def test_fault_values_fd_and_clamps_rejected(demo):
    arm(demo)
    # raise the bench clamps so the >= 0xFD check itself is what rejects
    demo.state.max_pos_limit_nm = 200
    demo.state.max_neg_limit_nm = 200
    with pytest.raises(rd.DashError) as e:
        demo.control({"action": "poslim", "value": 126.5})      # raw 0xFD
    assert "0xFD" in str(e.value)
    with pytest.raises(rd.DashError) as e:
        demo.control({"action": "neglim", "value": -126.5})     # raw 0xFD? (252-253)
    assert demo.state.pos_limit_raw == 0
    demo.rdme.max_eng_torque_nm = 200
    with pytest.raises(rd.DashError):
        demo.control({"action": "engtorque", "value": 127})     # byte 3 raw 0xFD = SNA
    assert demo.rdme.eng_torque_raw == rb.RDME_ENG_TORQUE_ZERO_RAW
    # normal bench clamps still apply
    demo.state.max_pos_limit_nm = rb.DEFAULT_MAX_POS_LIMIT_NM
    with pytest.raises(rd.DashError):
        demo.control({"action": "poslim", "value": 50})
    with pytest.raises(rd.DashError):
        demo.control({"action": "speed", "value": 5000})
    with pytest.raises(rd.DashError):
        demo.control({"action": "torque", "value": "abc"})


def test_estop_resets_everything(demo):
    arm(demo)
    demo.control({"action": "mode", "value": 5, "unlock": True})
    demo.control({"action": "poslim", "value": 8})
    demo.control({"action": "neglim", "value": -5})
    demo.control({"action": "speed", "value": 200})
    demo.control({"action": "torque", "value": 4})
    demo.control({"action": "engmode", "value": 3, "unlock": True})
    demo.control({"action": "engspeed", "value": 1200})
    demo.control({"action": "engtorque", "value": 6})
    demo.control({"action": "crash", "value": "cut"})
    demo.estop()
    c = demo.snapshot()["cmd"]
    assert c["mode"] == 0
    assert c["poslim_nm"] == 0 and c["poslim_raw"] == rb.POS_LIMIT_ZERO
    assert c["neglim_nm"] == 0 and c["neglim_raw"] == rb.NEG_LIMIT_ZERO
    assert c["speed_rpm"] == 0 and c["torque_nm"] == 0
    assert c["eng_mode"] == 4            # Controlled Stop first
    assert c["eng_speed_rpm"] == 0 and c["eng_torque_nm"] == 0
    assert c["crash"] == rb.RDME_CRASH_OK
    assert demo.armed is True            # still armed, sending safe values
    assert wait_until(lambda: demo.snapshot()["cmd"]["eng_mode"] == 0, timeout=3)   # then Off
    # commands are refused while the safe stop runs or afterwards accepted again
    assert wait_until(lambda: not demo.snapshot()["stopping"], timeout=3)


def test_disarm_runs_safe_stop_and_returns_to_listen_only(demo):
    arm(demo)
    demo.control({"action": "torque", "value": 3})
    demo.control({"action": "arm", "on": False})
    assert demo.snapshot()["cmd"]["torque_nm"] == 0
    assert wait_until(lambda: not demo.armed, timeout=3)
    n = len([r for r in demo.ring_rows if r[1] == "TX"])
    time.sleep(0.3)
    assert len([r for r in demo.ring_rows if r[1] == "TX"]) == n   # no more TX after disarm


def test_frame_selection_and_required_frames(demo):
    s = demo.snapshot()
    assert "0AA" in s["tx_reme_ids"] and "1FA" in s["tx_reme_ids"]
    demo.control({"action": "minimal", "on": True})
    s = demo.snapshot()
    assert s["minimal"] is True
    assert set(s["tx_reme_ids"]) == {"0AA", "1FA", "12F"}
    assert set(s["tx_rdme_ids"]) <= {"2E3", "19B", "0AA", "12F"}
    demo.control({"action": "minimal", "on": False})
    demo.control({"action": "frame", "id": "0x192", "on": True})
    assert "192" in demo.snapshot()["tx_reme_ids"]
    demo.control({"action": "frame", "id": "nm", "on": True})
    assert demo.snapshot()["tx_nm"] is True
    with pytest.raises(rd.DashError):
        demo.control({"action": "frame", "id": "1FA", "on": False})
    with pytest.raises(rd.DashError):
        demo.control({"action": "frame", "id": "19B", "on": False})


def test_target_change_only_when_disarmed(demo):
    demo.control({"action": "target", "value": "rdme"})
    assert demo.target == "rdme"
    arm(demo)
    with pytest.raises(rd.DashError):
        demo.control({"action": "target", "value": "reme"})
    with pytest.raises(rd.DashError):
        demo.control({"action": "mode", "value": 0})   # REME controls hidden for rdme target


def test_live_can_without_hardware_reports_error_and_sends_nothing():
    d = make_dash(channel="can_does_not_exist0")
    d.start()
    try:
        time.sleep(0.3)
        s = d.snapshot()
        assert s["source"] == "can"
        assert s["armed"] is False
        if s["bus_error"] is None:
            pytest.skip("a real can_does_not_exist0 interface exists")
        with pytest.raises(rd.DashError):
            arm(d)
        assert d.armed is False
    finally:
        d.shutdown()


# ---------------------------------------------------------------------------
# HTTP server: static files and API endpoints
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def server():
    d = make_dash(demo=True, target="both")
    d.start()
    srv = rd.DashServer(("127.0.0.1", 0), rd.make_handler(d))
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    th.start()
    yield d, "http://127.0.0.1:%d" % port
    srv.shutdown()
    d.shutdown()
    srv.server_close()


def get(url):
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status, r.headers.get("Content-Type"), r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Content-Type"), e.read()


def post(url, body):
    data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_static_files_load(server):
    _, base = server
    for path, ctype in (("/", "text/html"), ("/index.html", "text/html"),
                        ("/app.js", "javascript"), ("/style.css", "text/css")):
        status, ct, body = get(base + path)
        assert status == 200, path
        assert ctype in ct
        assert len(body) > 100
    assert get(base + "/missing.xyz")[0] == 404
    html = get(base + "/")[2].decode()
    assert '<script src="app.js"></script>' in html
    assert "E-STOP" in html


def test_javascript_has_no_syntax_errors():
    import shutil
    import subprocess
    node = shutil.which("node")
    js = os.path.join(rd.STATIC_DIR, "app.js")
    assert os.path.isfile(js)
    if node:
        res = subprocess.run([node, "--check", js], capture_output=True, text=True)
        assert res.returncode == 0, res.stderr
    # brackets balanced (rough check that also works without node)
    src = open(js, encoding="utf-8").read()
    assert src.count("{") == src.count("}")
    assert src.count("(") == src.count(")")


def test_http_state_frames_history(server):
    d, base = server
    status, _, body = get(base + "/api/state")
    assert status == 200
    s = json.loads(body)
    for key in ("armed", "target", "reme", "rdme", "hv", "cmd", "frames", "tx_state"):
        assert key in s
    assert get(base + "/api/frames")[0] == 200
    assert "rows" in json.loads(get(base + "/api/history?seconds=10")[2])


def test_http_sse_stream(server):
    _, base = server
    with urllib.request.urlopen(base + "/api/stream", timeout=5) as r:
        assert "text/event-stream" in r.headers.get("Content-Type")
        line = r.readline().decode()
        assert line.startswith("data: ")
        payload = json.loads(line[6:])
        assert "state" in payload


def test_http_control_safety_and_estop(server):
    d, base = server
    # listen-only refuses commands
    code, j = post(base + "/api/control", {"action": "torque", "value": 2})
    assert code == 409 and j["ok"] is False
    code, j = post(base + "/api/control", {"action": "arm", "on": True})
    assert code == 400
    code, j = post(base + "/api/control", {"action": "arm", "on": True, "confirm": True})
    assert code == 200 and j["state"]["armed"] is True
    code, j = post(base + "/api/control", {"action": "mode", "value": 5})
    assert code == 400 and j["ok"] is False
    code, j = post(base + "/api/control", {"action": "engmode", "value": 3})
    assert code == 400
    code, j = post(base + "/api/control", {"action": "mode", "value": 5, "unlock": True})
    assert code == 200
    code, j = post(base + "/api/control", {"action": "poslim", "value": 6})
    assert code == 200
    code, j = post(base + "/api/control", {"action": "torque", "value": 3})
    assert code == 200
    code, j = post(base + "/api/control", {"action": "engmode", "value": 3, "unlock": True})
    assert code == 200
    code, j = post(base + "/api/estop", {})
    assert code == 200
    c = j["state"]["cmd"]
    assert c["mode"] == 0 and c["torque_nm"] == 0 and c["poslim_nm"] == 0 and c["speed_rpm"] == 0
    assert c["eng_torque_nm"] == 0 and c["eng_speed_rpm"] == 0
    assert wait_until(lambda: not d.snapshot()["stopping"], timeout=3)
    code, j = post(base + "/api/control", {"action": "arm", "on": False})
    assert code == 200
    assert wait_until(lambda: not d.armed, timeout=3)


def test_http_record_and_export(server):
    d, base = server
    code, j = post(base + "/api/record", {"on": True})
    assert code == 200 and j["state"]["recording"] is True
    time.sleep(0.5)
    code, j = post(base + "/api/record", {"on": False})
    assert j["state"]["recording"] is False
    status, ct, body = get(base + "/api/export.csv")
    assert status == 200 and "csv" in ct
    lines = body.decode().splitlines()
    assert lines[0].startswith("time_s,wall_time,dir,id,dlc,data,decoded")
    assert len(lines) > 2
    # exported CSV can be read back by reme_bench
    import tempfile
    with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False) as fh:
        fh.write(body.decode())
        name = fh.name
    try:
        assert len(list(rb.read_can_csv(name))) == len(lines) - 1
    finally:
        os.unlink(name)


def test_http_bad_json(server):
    _, base = server
    req = urllib.request.Request(base + "/api/control", data=b"{bad", method="POST")
    try:
        urllib.request.urlopen(req, timeout=5)
        assert False
    except urllib.error.HTTPError as e:
        assert e.code == 400
