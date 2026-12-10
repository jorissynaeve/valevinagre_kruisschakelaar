"""huisconfig_pc.py: de Windows-pc als aanwezigheidssensor (HUISDEV 1.2). Het protocol zoals de spec het eist, de drempel, het token, en een echte koppeling met
EspDevHub over echte UDP en HTTP. De idle-tijd van Windows zelf (`GetLastInputInfo`) is hier nagebootst: die test je op een Windows-pc met `--status`."""
import asyncio
import importlib.util
import json
import socket
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from kkaddon import espdevhub as eh
from kkaddon.espdevhub import EspDevHub, clean_descriptor, parse_discovery, proto_state
from tests.rig import Rig

PATH = Path(__file__).resolve().parent.parent / "kkaddon" / "pc" / "huisconfig_pc.py"
spec = importlib.util.spec_from_file_location("huisconfig_pc", PATH)
pc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pc)

TOKEN = "0123456789abcdef0123456789abcdef"


class Idle:
    def __init__(self, s=0.0):
        self.s = s

    def __call__(self):
        if self.s is None:
            raise OSError("geen invoer te lezen")
        return self.s


def device(tmp_path, idle=None):
    cfg = pc.Config(tmp_path / "config.json")
    return pc.Device(cfg, idle or Idle(), hid="pc-a1b2c3"), cfg


def call(dev, method, path, body=None, token=""):
    return dev.handle(method, path, json.dumps(body).encode() if body is not None else b"", token)


def claimed(tmp_path, idle=None):
    dev, cfg = device(tmp_path, idle)
    assert call(dev, "POST", "/huisdev/claim", {"token": TOKEN})[0] == 200
    return dev, cfg


# ------------------------------------------------------------ aanwezig of niet


def test_present_follows_input_not_power(tmp_path):
    idle = Idle(5)
    dev, _ = claimed(tmp_path, idle)
    pts = lambda: call(dev, "GET", "/huisdev/state", token=TOKEN)[1]["points"]  # noqa: E731
    assert pts()["present"]["v"] is True and pts()["idle"]["v"] == 5, "net gebruikt"
    idle.s = 59.9
    assert pts()["present"]["v"] is True
    idle.s = 60
    assert pts()["present"]["v"] is False, "precies de drempel: niet meer aanwezig"
    idle.s = 4 * 3600
    assert pts()["present"]["v"] is False and pts()["idle"]["v"] == 4 * 3600, "de pc staat aan, niemand erachter"
    idle.s = 0.2
    assert pts()["present"]["v"] is True, "muisbeweging"


def test_unknown_is_null_never_false(tmp_path):
    idle = Idle(None)
    dev, _ = claimed(tmp_path, idle)
    pts = call(dev, "GET", "/huisdev/state", token=TOKEN)[1]["points"]
    assert pts["present"] == {"v": None} and pts["idle"] == {"v": None}
    assert pts["threshold"]["v"] == 60, "de drempel is een instelling en blijft bekend"


def test_threshold_can_be_set_and_survives_a_restart(tmp_path):
    idle = Idle(30)
    dev, cfg = claimed(tmp_path, idle)
    assert call(dev, "POST", "/huisdev/set", {"id": "threshold", "value": 20}, TOKEN) == (200, {"ok": True, "result": "applied", "reason": ""})
    assert call(dev, "GET", "/huisdev/state", token=TOKEN)[1]["points"]["present"]["v"] is False, "30 s zonder invoer is nu te lang"
    dev2 = pc.Device(pc.Config(tmp_path / "config.json"), idle, hid="pc-a1b2c3")
    assert dev2.threshold == 20 and dev2.token == TOKEN, "na een herstart nog steeds ingesteld en geclaimd"
    for bad, code, status in ((9, "range", 422), (3601, "range", 422), (True, "bad_value", 422), ("60", "bad_value", 422), (60.5, "bad_value", 422)):
        s, out = call(dev, "POST", "/huisdev/set", {"id": "threshold", "value": bad}, TOKEN)
        assert (s, out["error"]) == (status, code), bad
    assert call(dev, "POST", "/huisdev/set", {"id": "threshold"}, TOKEN)[1]["error"] == "missing_value"
    assert call(dev, "POST", "/huisdev/set", {"id": "present", "value": True}, TOKEN)[1]["error"] == "not_writable"
    assert call(dev, "POST", "/huisdev/set", {"id": "idle", "value": 1}, TOKEN)[1]["error"] == "not_writable"
    assert call(dev, "POST", "/huisdev/set", {"id": "nergens", "value": 1}, TOKEN)[1]["error"] == "unknown_point"
    assert dev.threshold == 20, "niets van het weigerde is doorgekomen"


def test_a_broken_threshold_in_the_config_falls_back(tmp_path):
    (tmp_path / "config.json").write_text(json.dumps({"threshold": 5, "token": 7}))
    dev, _ = device(tmp_path)
    assert dev.threshold == 60 and dev.token == ""
    (tmp_path / "config.json").write_text("{kapot")
    assert device(tmp_path)[0].threshold == 60


# ------------------------------------------------------------ het protocol (HUISDEV §4, §8)


def test_open_until_claimed_then_token_everywhere(tmp_path):
    dev, _ = device(tmp_path)
    assert call(dev, "GET", "/huisdev/descriptor")[0] == 200
    assert call(dev, "GET", "/huisdev/state")[0] == 200, "niet geclaimd: de state is open"
    assert call(dev, "POST", "/huisdev/set", {"id": "threshold", "value": 30})[1]["error"] == "not_claimed"
    assert call(dev, "POST", "/huisdev/do", {"id": "x"})[1]["error"] == "not_claimed"
    assert call(dev, "POST", "/huisdev/unclaim")[1]["error"] == "not_claimed"
    assert call(dev, "POST", "/huisdev/claim", {"token": "kort"})[1]["error"] == "bad_token"
    assert call(dev, "POST", "/huisdev/claim", {"token": "x" * 129})[1]["error"] == "bad_token"
    assert call(dev, "POST", "/huisdev/claim", {"token": TOKEN})[0] == 200
    assert call(dev, "POST", "/huisdev/claim", {"token": "y" * 32}) == (409, {"ok": False, "error": "already_claimed", "reason": ""})
    assert call(dev, "GET", "/huisdev/state")[0] == 401 and call(dev, "GET", "/huisdev/state", token="fout")[0] == 401
    assert call(dev, "GET", "/huisdev/state", token=TOKEN)[0] == 200
    assert call(dev, "GET", "/huisdev/descriptor")[0] == 200, "de descriptor blijft open"
    assert call(dev, "POST", "/huisdev/set", {"id": "threshold", "value": 30}, "fout")[0] == 401
    assert call(dev, "POST", "/huisdev/unclaim", token="fout")[0] == 401
    assert call(dev, "POST", "/huisdev/unclaim", token=TOKEN)[0] == 200
    assert not dev.token and call(dev, "GET", "/huisdev/state")[0] == 200


def test_wrong_method_and_unknown_path_are_json_errors(tmp_path):
    dev, _ = claimed(tmp_path)
    assert call(dev, "POST", "/huisdev/state", {}, TOKEN)[1]["error"] == "method"
    assert call(dev, "GET", "/huisdev/set", token=TOKEN) == (405, {"ok": False, "error": "method", "reason": ""})
    assert call(dev, "DELETE", "/huisdev/unclaim", token=TOKEN)[0] == 405
    assert call(dev, "GET", "/huisdev/scene/play", token=TOKEN)[1]["error"] == "unknown_path"
    assert call(dev, "POST", "/huisdev/do", {"id": "reset"}, TOKEN)[1]["error"] == "unknown_action"
    assert call(dev, "POST", "/huisdev/set", None, TOKEN)[0] in (404, 422), "geen body"
    assert call(dev, "POST", "/huisdev/claim", None)[1]["error"] == "already_claimed"


def test_descriptor_follows_the_spec_and_the_addon_accepts_it(tmp_path):
    dev, _ = device(tmp_path)
    d = dev.descriptor()
    assert d["proto"] == "1.2" and d["device"]["id"] == "pc-a1b2c3" and d["device"]["type"] == "pc" and d["actions"] == []
    assert [p["id"] for p in d["points"]] == ["present", "idle", "threshold"]
    assert dev.rev() == pc.Device(pc.Config(tmp_path / "andere.json"), Idle(), hid="pc-ffffff").rev(), "de rev hangt alleen van de punten af"
    clean = clean_descriptor(d)
    assert clean is not None
    ids = {p["id"]: p for p in clean["points"]}
    assert ids["present"]["kind"] == "bool" and ids["threshold"]["writable"] is True and not ids["present"].get("writable")
    assert proto_state("1.2") == "ok", "geen 'upgrade beschikbaar' in de add-on"
    disc = parse_discovery(json.dumps(dev.discovery(47510)).encode(), ("192.168.8.50", 5000))
    assert disc and disc["hid"] == "pc-a1b2c3" and disc["port"] == 47510 and disc["type"] == "pc" and disc["claimed"] is False
    st = call(dev, "GET", "/huisdev/state")[1]
    assert st["rev"] == d["rev"] and st["actions"] == {} and set(st["points"]) == set(ids), "elk punt uit de descriptor staat in de state"


def test_id_is_stable_and_valid():
    hid = pc.Device.make_id()
    assert hid == pc.Device.make_id() and eh.ID_RE.match(hid) and len(hid) <= 32


# ------------------------------------------------------------ over echte HTTP en UDP


def serve(dev):
    srv = pc.make_server(dev, 0, "127.0.0.1")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


def http(port, method, path, body=None, token=""):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode() if body is not None else None, method=method,
                                 headers={"X-Huisdev-Token": token, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read()), r.headers
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read()), e.headers


def test_real_http_headers_and_errors(tmp_path):
    dev, _ = device(tmp_path)
    srv, port = serve(dev)
    try:
        s, out, h = http(port, "GET", "/huisdev/descriptor")
        assert s == 200 and h["Content-Type"] == "application/json; charset=utf-8" and h["Cache-Control"] == "no-store"
        assert http(port, "POST", "/huisdev/claim", {"token": TOKEN})[0] == 200
        assert http(port, "GET", "/huisdev/state")[0] == 401
        s, out, _ = http(port, "GET", "/huisdev/state", token=TOKEN)
        assert s == 200 and out["points"]["present"]["v"] is True
        assert http(port, "PUT", "/huisdev/set", {"id": "threshold", "value": 30}, TOKEN)[1]["error"] == "method"
        assert http(port, "GET", "/huisdev/weg")[1]["error"] == "unknown_path"
        req = urllib.request.Request(f"http://127.0.0.1:{port}/huisdev/set", data=b"x" * 70000, method="POST", headers={"X-Huisdev-Token": TOKEN})
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=5)
        assert e.value.code == 422 and json.loads(e.value.read())["error"] == "too_large"
    finally:
        srv.shutdown()
        srv.server_close()


def test_answers_a_discovery_question_and_announces(tmp_path):
    dev, _ = device(tmp_path)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    s.settimeout(5)
    probe_port = s.getsockname()[1]  # waar de aankondiging heen gaat (in het echt de add-on op 47500)
    free = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    free.bind(("127.0.0.1", 0))
    bind_port = free.getsockname()[1]
    free.close()
    stop = threading.Event()
    t = threading.Thread(target=pc.discovery_loop, args=(dev, 47510, stop, bind_port), daemon=True)
    t.start()
    try:
        time.sleep(0.3)
        s.sendto(b"HUISDEV?1.0", ("127.0.0.1", bind_port))
        data, _ = s.recvfrom(2048)
        assert json.loads(data) == dev.discovery(47510) and json.loads(data)["id"] == "pc-a1b2c3"
        s.sendto(b"HUISDEV?9.9", ("127.0.0.1", bind_port))
        assert json.loads(s.recvfrom(2048)[0])["port"] == 47510, "elke versie achter het vraagteken"
        s.sendto(b"iets anders", ("127.0.0.1", bind_port))
        s.settimeout(0.5)
        with pytest.raises(socket.timeout):
            s.recvfrom(2048)
    finally:
        stop.set()
        s.close()
        t.join(3)
    s2 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s2.bind(("127.0.0.1", 0))
    s2.settimeout(3)
    cfg_hub = "127.0.0.1"
    pc.announce(dev, 47510, cfg_hub, s2.getsockname()[1])  # `hub`: rechtstreeks naar dat adres, voor een ander subnet
    data, _ = s2.recvfrom(2048)
    assert json.loads(data)["id"] == "pc-a1b2c3"
    s2.close()
    assert probe_port


# ------------------------------------------------------------ gekoppeld aan de echte add-on-kant


async def eventually(cond, timeout=15.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        await asyncio.sleep(0.02)
    raise AssertionError("duurde te lang")


def test_the_addon_claims_it_and_reads_present(tmp_path, monkeypatch):
    monkeypatch.setattr(eh, "TICK", 3600)

    async def go():
        idle = Idle(1)
        dev, cfg = device(tmp_path / "pc", idle)
        srv, port = serve(dev)
        r = Rig(tmp_path)
        hub = EspDevHub(tmp_path, r.engine, port=0, poll=0.05)
        hub.start()
        try:
            await eventually(lambda: hub._ask and hub._listen)
            free = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            free.bind(("127.0.0.1", 0))
            bind_port = free.getsockname()[1]
            free.close()
            stop = threading.Event()
            threading.Thread(target=pc.discovery_loop, args=(dev, port, stop, bind_port), daemon=True).start()
            await asyncio.sleep(0.3)
            hub.ask("127.0.0.1", bind_port)
            await eventually(lambda: dev.hid in hub.found)
            assert proto_state(hub.found[dev.hid]["proto"]) == "ok" and hub.found[dev.hid]["type"] == "pc"
            did = await hub.claim(dev.hid)
            await eventually(lambda: did in hub.online)
            assert dev.token, "het token staat bij de pc"
            out = lambda p: hub.output(f"e:{did}:{p}")  # noqa: E731
            await eventually(lambda: out("present") is True)
            assert out("idle") == 1 and out("threshold") == 60
            idle.s = 600
            await eventually(lambda: out("present") is False)  # aan, maar niemand erachter
            idle.s = 0
            await eventually(lambda: out("present") is True)
            idle.s = None  # de meting valt weg: onbekend, geen nul
            await eventually(lambda: out("present") is None)
            idle.s = 5
            await eventually(lambda: out("present") is True)
            srv.shutdown()
            srv.server_close()  # de pc gaat uit of in slaapstand
            hub._stop(did)
            for _ in range(3):
                hub._miss(did, "stil")
            assert did not in hub.online and out("present") is None, "offline: alles onbekend"
            stop.set()
        finally:
            hub.close()
            await asyncio.sleep(0.05)
    asyncio.run(go())


# ------------------------------------------------------------ installeren

def test_install_commands_and_helpers():
    assert pc._firewall_args(47510, r"C:\Py\pythonw.exe")[1][-4:] == ["protocol=TCP", "localport=47510", r"program=C:\Py\pythonw.exe", "profile=private,domain"]
    assert pc._firewall_args(47510, "x")[2][-4:-2] == ["protocol=UDP", "localport=47500"]
    ips = pc.local_ipv4s()
    assert all(not ip.startswith(("127.", "169.254.")) for ip in ips)


def test_command_line_checks(capsys):
    for bad in (["--port", "80"], ["--threshold", "5"], ["--threshold", "9999"], ["--hub", "naam;x"]):
        with pytest.raises(SystemExit) as e:
            pc.main(bad)
        assert e.value.code == 2, bad


def test_reset_claim_clears_the_token(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HUISCONFIG_PC_DATA", str(tmp_path))
    pc.Config(tmp_path / "config.json").update(token=TOKEN, threshold=30)
    assert pc.main(["--reset-claim"]) == 0
    cfg = pc.Config(tmp_path / "config.json")
    assert cfg.get("token") is None and cfg.get("threshold") == 30, "alleen de koppeling is gewist"


def test_script_is_stdlib_only_and_served_unchanged():
    src = PATH.read_text(encoding="utf-8")
    import ast
    mods = {n.names[0].name.split(".")[0] for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Import)} | \
           {n.module.split(".")[0] for n in ast.walk(ast.parse(src)) if isinstance(n, ast.ImportFrom) and n.module}
    assert mods <= {"argparse", "hashlib", "hmac", "json", "logging", "os", "re", "socket", "subprocess", "sys", "threading", "time", "uuid", "http", "pathlib",
                    "__future__", "ctypes", "winreg", "shutil"}, mods


def test_web_serves_the_script_for_download(tmp_path):
    from aiohttp.test_utils import TestClient, TestServer
    from kkaddon import web
    from kkaddon.settings import Settings
    from tests.rig import KEY

    async def go():
        r = Rig(tmp_path)
        ctx = web.Ctx(Settings(data_dir=tmp_path, key=KEY, key_generated=False, dev_mode=True), r.engine)
        c = TestClient(TestServer(web.make_app(ctx)))
        await c.start_server()
        try:
            res = await c.get("/api/pc/script")
            assert res.status == 200 and 'filename="huisconfig_pc.py"' in res.headers["Content-Disposition"]
            assert (await res.read()) == PATH.read_bytes().replace(b"\r\n", b"\n") or (await res.read()) == PATH.read_bytes(), "precies het script uit de add-on"
            assert "schema.js" and "api/pc/script" in (Path(web.__file__).parent / "static" / "schema.js").read_text(encoding="utf-8"), "de link staat in het menu"
        finally:
            await c.close()
    asyncio.run(go())
