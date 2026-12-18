"""Tuya lokaal: frames tegen vectoren uit tinytuya, de client tegen een nagebootst toestel, de hub en zijn entiteiten."""
import asyncio
import hashlib
import hmac
import json
import os
import stat

import pytest

pytest.importorskip("cryptography")

from kkaddon import schema, tuya  # noqa: E402
from kkaddon.model import ModelError  # noqa: E402
from kkaddon.tuyacloud import sign  # noqa: E402
from kkaddon.tuyahub import FEYREE_PID, TuyaHub, parse_model  # noqa: E402
from tests.rig import Rig  # noqa: E402

KEY = b"0123456789abcdef"
DEV = "bfABCDEFGHIJKLMNOPQRST"
JSONB = b'{"dps":{"1":true}}'

# gemaakt met tinytuya 1.20.0 (pack_message), seq 7, key KEY
V35 = "000066990000000000070000000d0000003d6162636465666768696a6b6cd6fc49b553a559a55930b43af63edf7228719c941ac14870b5def70c20222dcc61f68ce4e900c07f260fffc95f204b82b700009966"
V34 = "000055aa000000070000000d000000544490b05d74be9368c24a038cbaeded8e41fb8ef70a70a27b93a7e74ffe75426303000aeb4ff51d29188f82e4a162a1f6cde0c2e23f8f723b979e45c34961429c47307d016ae5a74a9dc2aacbb1896b550000aa55"
V33 = "000055aa000000070000000700000037332e33000000000000000000000000c27ee03f8be481e63320de7dc6eb429664215f365b0dad6b2ac8fab15b1d40bdea51d3550000aa55"


def test_frames_match_tinytuya():
    assert tuya.pack("3.5", KEY, 7, 13, JSONB, iv=b"abcdefghijkl").hex() == V35
    assert tuya.pack("3.4", KEY, 7, 13, JSONB).hex() == V34
    assert tuya.pack("3.3", KEY, 7, 7, JSONB).hex() == V33


@pytest.mark.parametrize("version,frame,cmd", [("3.5", V35, 13), ("3.4", V34, 13), ("3.3", V33, 7)])
def test_frames_are_read_back(version, frame, cmd):
    raw = bytes.fromhex(frame)
    assert tuya.frame_length(raw) == len(raw)
    assert tuya.unpack(version, KEY, raw) == (cmd, JSONB)


def test_session_key_matches_tinytuya():
    local, remote = b"abcdefghijklmnop", b"abcdefghijklmnop"
    assert tuya.session_key("3.5", KEY, local, remote).hex() == "e5d27cb553a559a55930b43af63edf09"
    assert tuya.session_key("3.4", KEY, local, remote).hex() == "0b9b15da4b44a0f5151dcfc4c01f35d5"


@pytest.mark.parametrize("version,frame", [("3.5", V35), ("3.4", V34)])
def test_a_wrong_key_is_noticed(version, frame):
    with pytest.raises(tuya.KeyError_):
        tuya.unpack(version, b"x" * 16, bytes.fromhex(frame))


def test_garbage_on_the_stream_stops_the_session():
    with pytest.raises(tuya.TuyaError):
        tuya.frame_length(b"\xde\xad\xbe\xef" + bytes(20))


@pytest.mark.parametrize("body,want", [
    (b'{"dps":{"1":true}}', {"1": True}),
    (b'{"protocol":4,"t":1,"data":{"dps":{"2":5}}}', {"2": 5}),
    (b"{}", None), (b"", None), (b"nonsense", None), (b"[1]", None),
])
def test_dps_of(body, want):
    assert tuya.dps_of(body) == want


class FakeDevice:
    """Een toestel aan de andere kant van de lijn, voor elke versie: sessie, statusvraag, opdrachten, meldingen."""

    def __init__(self, version, key=KEY, dps=None, silent_query=False):
        self.version, self.key, self.dps = version, key, dict(dps or {"1": False, "2": 160})
        self.silent_query = silent_query
        self.commands, self.heartbeats, self.writers = [], 0, []
        self.connections = 0

    async def __aenter__(self):
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *a):
        for w in self.writers:
            w.close()
        self.server.close()

    def _report(self, w, skey, seq, cmd, dps):
        if self.version == "3.3":
            body = {"dps": dps}
        else:
            body = {"protocol": 4, "t": 1, "data": {"dps": dps}} if cmd == tuya.STATUS else {"dps": dps}
        w.write(tuya.pack(self.version, skey, seq, cmd, json.dumps(body).encode()))

    async def _serve(self, r, w):
        self.connections += 1
        self.writers.append(w)
        skey = self.key
        local = None
        buf = bytearray()
        seq = 100
        try:
            while True:
                chunk = await r.read(4096)
                if not chunk:
                    return
                buf += chunk
                while True:
                    n = tuya.frame_length(bytes(buf[:18]))
                    if n is None or len(buf) < n:
                        break
                    frame = bytes(buf[:n])
                    del buf[:n]
                    if (frame[:4] == tuya.P66) != (self.version == "3.5"):
                        return  # een ander frameformaat dan dit toestel kent: ophangen
                    cmd, body = tuya.unpack(self.version, skey, frame)
                    seq += 1
                    if cmd == tuya.SESS_START:
                        local, remote = body, os.urandom(16)
                        self.remote = remote
                        reply = remote + hmac.new(self.key, local, hashlib.sha256).digest()
                        w.write(tuya.pack(self.version, self.key, seq, tuya.SESS_RESP, reply))
                    elif cmd == tuya.SESS_FINISH:
                        assert body == hmac.new(self.key, self.remote, hashlib.sha256).digest()
                        skey = tuya.session_key(self.version, self.key, local, self.remote)
                    elif cmd in (tuya.DP_QUERY, tuya.DP_QUERY_NEW):
                        if not self.silent_query:
                            self._report(w, skey, seq, cmd, self.dps)
                    elif cmd == tuya.HEARTBEAT:
                        self.heartbeats += 1
                    elif cmd in (tuya.CONTROL, tuya.CONTROL_NEW):
                        j = json.loads(body)
                        dps = j.get("dps") or j["data"]["dps"]
                        self.commands.append(dps)
                        self.dps.update(dps)
                        self._report(w, skey, seq, tuya.STATUS, dps)
                await w.drain()
        except (ConnectionError, asyncio.CancelledError):
            pass
        except tuya.TuyaError:  # zoals een echt toestel: niet te lezen, dan ophangen
            pass
        finally:
            w.close()


async def _until(cond, what, timeout=3.0):
    for _ in range(int(timeout / 0.01)):
        if cond():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(what)


def _client(dev, version="auto", key=KEY, **kw):
    return tuya.TuyaClient(DEV, key.decode(), "127.0.0.1", version, port=dev.port, retry=(0.01, 0.02), **kw)


@pytest.mark.parametrize("version", ["3.5", "3.4", "3.3"])
def test_client_reads_and_commands_every_version(version):
    async def go():
        async with FakeDevice(version) as dev:
            seen, links, found = [], [], []
            c = _client(dev, on_dps=seen.append, on_link=links.append, on_version=found.append)
            t = asyncio.create_task(c.run())
            await _until(lambda: seen, "stand ontvangen")
            assert seen[0] == {"1": False, "2": 160} and c.connected and links == [True] and found == [version] and c.version == version
            assert c.set_dps({"1": True})
            await _until(lambda: dev.commands == [{"1": True}], "opdracht aangekomen")
            await _until(lambda: {"1": True} in seen, "bevestiging ontvangen")
            t.cancel()
    asyncio.run(go())


def test_wrong_key_gives_a_clear_error_and_no_connection():
    async def go():
        async with FakeDevice("3.5") as dev:
            c = _client(dev, "3.5", key=b"wrongwrongwrong!")
            t = asyncio.create_task(c.run())
            await _until(lambda: c.last_error, "fout gemeld")
            assert "sleutel" in c.last_error and not c.connected and not c.set_dps({"1": True})
            t.cancel()
    asyncio.run(go())


def test_client_reconnects_after_the_device_drops_it():
    async def go():
        async with FakeDevice("3.5") as dev:
            seen = []
            c = _client(dev, "3.5", on_dps=seen.append)
            t = asyncio.create_task(c.run())
            await _until(lambda: seen, "eerste stand")
            dev.writers[0].close()
            await _until(lambda: dev.connections >= 2 and c.connected, "opnieuw verbonden")
            t.cancel()
    asyncio.run(go())


def test_no_answer_to_the_query_is_not_a_connection():
    async def go():
        async with FakeDevice("3.5", silent_query=True) as dev:
            old = tuya.ATTEMPT
            tuya.ATTEMPT = 0.05
            try:
                c = _client(dev, "3.5")
                t = asyncio.create_task(c.run())
                await _until(lambda: c.last_error, "fout gemeld")
                assert not c.connected
                t.cancel()
            finally:
                tuya.ATTEMPT = old
    asyncio.run(go())


# ------------------------------------------------------------ de hub

CHARGER = {"name": "Lader", "device_id": DEV, "host": "192.0.2.1", "key": KEY.decode(), "product": FEYREE_PID, "version": "3.5"}
REPORT = {"101": "connect", "102": 2363, "25": 2084, "115": 16, "114": 16, "123": False, "124": "WaitOperation", "125": "FELDWV02", "132": False, "999": 5}


def hub_with(tmp_path, dev=CHARGER, dps=REPORT):
    async def make():
        r = Rig(tmp_path)
        hub = TuyaHub(tmp_path, r.engine)
        did = hub.add(dict(dev))
        hub.devices[did]["product"] = dev.get("product", "")  # zoals de cloud het meldt
        hub.close()
        if dps:
            hub._on_dps(did, dps)
        return hub, did
    return asyncio.run(make())


def by_name(hub):
    return {c["name"]: (t.split("/")[1], c) for t, c in hub.discovery().items()}


def test_entities_follow_the_data_model(tmp_path):
    hub, did = hub_with(tmp_path)
    e = by_name(hub)
    assert e["Spanning L1"][0] == "sensor" and e["Spanning L1"][1]["device_class"] == "voltage" and e["Spanning L1"][1]["unit_of_measurement"] == "V"
    assert e["Energie laatste beurt"][1]["state_class"] == "total_increasing"
    assert e["Laadstroom"][0] == "number" and (e["Laadstroom"][1]["min"], e["Laadstroom"][1]["max"]) == (8, 32)
    assert e["Laden"][0] == "select" and "OpenCharging" in e["Laden"][1]["options"]
    assert e["RFID verplicht"][0] == "switch"
    assert e["Softwareversie" if "Softwareversie" in e else "Hardwareversie"][1]["entity_category"] == "diagnostic"
    assert "command_topic" not in e["Status"][1] and "command_topic" not in e["Spanning L1"][1]


def test_only_reported_and_not_hidden_points_become_entities(tmp_path):
    hub, did = hub_with(tmp_path)
    names = by_name(hub)
    assert "Aan" not in names  # dp 18 staat in het datamodel, maar het toestel meldt hem niet
    assert "Set16A" not in names and "log_content6" not in names  # verborgen
    assert "Datapunt 999" in names and "command_topic" not in names["Datapunt 999"][1]  # onbekend: alleen lezen


def test_values_are_scaled_for_ha(tmp_path):
    hub, did = hub_with(tmp_path)
    s = hub.states()
    assert s[hub.t_state(did, "102")][0] == "236.3" and s[hub.t_state(did, "25")][0] == "20.84"
    assert s[hub.t_state(did, "115")][0] == "16" and s[hub.t_state(did, "123")][0] == "OFF" and s[hub.t_state(did, "101")][0] == "connect"
    assert s[hub.t_online(did)][0] == "offline"


@pytest.mark.parametrize("dp,payload,want", [
    ("115", "16", 16), ("115", "16.0", 16), ("115", "7", None), ("115", "33", None), ("115", "abc", None),
    ("124", "OpenCharging", "OpenCharging"), ("124", "Nope", None), ("123", "ON", True), ("123", "off", False), ("123", "x", None),
    ("102", "230", None),  # alleen-lezen
    ("114", "10", None),  # beschrijfbaar maar verborgen
    ("11", "x", None), ("999", "1", None),
])
def test_commands_are_checked_against_the_model(tmp_path, dp, payload, want):
    hub, did = hub_with(tmp_path)
    assert hub.convert(hub._defs(did).get(dp), payload) == want


def test_command_goes_to_the_device_and_a_refused_one_does_not(tmp_path):
    hub, did = hub_with(tmp_path)

    class C:
        sent = []
        def set_dps(self, dps):
            self.sent.append(dps)
            return True

    hub.clients[did] = C()
    assert hub.command(f"kruisschakelaars/tuya/{did}/115/set", "20") and C.sent == [{"115": 20}]
    assert hub.command(f"kruisschakelaars/tuya/{did}/115/set", "99") and C.sent == [{"115": 20}]
    assert not hub.command("hasp/x/command", "1")


def test_other_device_types_get_their_own_ports(tmp_path):
    relay = {"services": [{"properties": [{"abilityId": 1, "code": "switch_1", "accessMode": "rw", "typeSpec": {"type": "bool"}}]}]}
    meter = {"services": [{"properties": [{"abilityId": 9, "code": "power", "accessMode": "ro", "typeSpec": {"type": "value", "unit": "W", "scale": 0, "min": 0, "max": 9999}}]}]}

    async def go():
        r = Rig(tmp_path)
        hub = TuyaHub(tmp_path, r.engine)
        a = hub.add({"name": "Relais", "model": json.dumps(relay)})
        b = hub.add({"name": "Meter", "model": json.dumps(meter)})
        c = hub.add({"name": "Onbekend"})
        hub._on_dps(a, {"1": True})
        hub._on_dps(b, {"9": 120})
        hub._on_dps(c, {"5": 1})
        blocks = {x["key"]: x for x in schema.view(r.model, r.engine.snapshot())["blocks"]}
        assert not blocks[f"y:{a}"]["pin"] and not blocks[f"y:{a}"]["pout"]  # een relais is een gang, geen instelling
        assert [(g["label"], g["touch"], g["relay"], g["on"]) for g in blocks[f"y:{a}"]["gangs"]] == [("switch_1", True, True, True)]
        assert [p["name"] for p in blocks[f"y:{b}"]["pout"]] == ["power"] and not blocks[f"y:{b}"]["pin"]
        assert [p["name"] for p in blocks[f"y:{c}"]["pout"]] == ["Datapunt 5"] and not blocks[f"y:{c}"]["pin"]  # zonder datamodel: alleen lezen
    asyncio.run(go())


FOUR_GANG = {"services": [{"properties": [
    *({"abilityId": n, "code": f"switch_{n}", "accessMode": "rw", "typeSpec": {"type": "bool"}} for n in range(1, 5)),
    {"abilityId": 7, "code": "countdown_1", "accessMode": "rw", "typeSpec": {"type": "value", "min": 0, "max": 86400, "scale": 0}},
    {"abilityId": 16, "code": "switch_backlight", "accessMode": "rw", "typeSpec": {"type": "bool"}},
]}]}


def test_relays_of_a_wall_switch_are_gangs_that_wire_to_a_lamp(tmp_path):
    async def go():
        r = Rig(tmp_path)
        hub = TuyaHub(tmp_path, r.engine)
        did = hub.add({"name": "Buitenkeuken", "model": json.dumps(FOUR_GANG)})
        hub._on_dps(did, {"1": True, "2": False, "3": False, "4": False, "7": 0, "16": True})
        b = {x["key"]: x for x in schema.view(r.model, r.engine.snapshot())["blocks"]}[f"y:{did}"]
        assert b["nrelay"] == 4 and [g["entity"] for g in b["gangs"][:4]] == [f"switch.kk_tuya_{did}_{n}" for n in range(1, 5)]
        assert all(g["touch"] and g["relay"] for g in b["gangs"][:4]) and not any(g["touch"] or g["relay"] for g in b["gangs"][4:])
        assert [p["name"] for p in b["pin"]] == ["countdown_1", "switch_backlight"], "de backlight is geen relais"
        assert len(b["gangs"]) == 6
        disc = hub.discovery()
        assert all(f"homeassistant/switch/kk_tuya_{did}_{n}/config" in disc for n in range(1, 5)), "dezelfde entiteit als in HA"

        gid = r.model.add_group("Spots")
        schema.wire(r.model, r.engine, f"g:{gid}", "in", {"entity": f"switch.kk_tuya_{did}_1"})
        schema.wire(r.model, r.engine, f"g:{gid}", "out", {"entity": f"switch.kk_tuya_{did}_2"})
        lamp = {x["key"]: x for x in schema.view(r.model, r.engine.snapshot())["blocks"]}[f"g:{gid}"]
        assert [(c["sw"], c["gang"], c["swName"]) for c in lamp["inputs"]] == [(f"y:{did}", 0, "Buitenkeuken")]
        assert [(c["sw"], c["gang"]) for c in lamp["outputs"]] == [(f"y:{did}", 1)]
        res = schema.convert(r.model, r.engine.snapshot, [])
        assert res["switches"] == 0 and not r.model.schema["switches"], "geen tweede HA-blok voor dezelfde relais"
        hub.close()
    asyncio.run(go())


def test_set_from_the_side_panel_refuses_what_it_should(tmp_path):
    hub, did = hub_with(tmp_path)
    with pytest.raises(ModelError, match="verbinding"):
        hub.set(did, "115", "20")
    with pytest.raises(ModelError, match="toegestaan"):
        hub.set(did, "115", "99")
    with pytest.raises(ModelError, match="toegestaan"):
        hub.set(did, "102", "230")
    with pytest.raises(ModelError, match="onbekend"):
        hub.set("nope", "115", "20")


def test_a_writable_point_without_limits_is_not_offered_as_control(tmp_path):
    model = {"services": [{"properties": [{"abilityId": 3, "code": "x", "accessMode": "rw", "typeSpec": {"type": "value"}}]}]}
    hub, did = hub_with(tmp_path, {**CHARGER, "product": "", "model": json.dumps(model)}, {"3": 1})
    assert not hub.status()[0]["points"][0]["rw"]


# Een RGB-lamp zoals de LD - WiFi in de voortuin: de standaard Tuya-datapunten 20..28.
RGB_LAMP = {"services": [{"properties": [
    {"abilityId": 20, "code": "switch_led", "accessMode": "rw", "typeSpec": {"type": "bool"}},
    {"abilityId": 21, "code": "work_mode", "accessMode": "rw", "typeSpec": {"type": "enum", "range": ["white", "colour", "scene", "music"]}},
    {"abilityId": 22, "code": "bright_value", "accessMode": "rw", "typeSpec": {"type": "value", "min": 10, "max": 1000, "scale": 0}},
    {"abilityId": 24, "code": "colour_data", "accessMode": "rw", "typeSpec": {"type": "string", "maxlen": 255}},
    {"abilityId": 25, "code": "scene_data", "accessMode": "rw", "typeSpec": {"type": "string", "maxlen": 255}},
]}]}
LAMP = {"name": "LD - WiFi", "device_id": DEV, "host": "192.0.2.2", "key": KEY.decode(), "version": "3.4", "model": json.dumps(RGB_LAMP)}


@pytest.mark.parametrize("raw,want", [
    ("000503e803e8", "#ff1500"),   # H 5, S 1000, V 1000: rood met een tikje oranje (de eerste lamp)
    ("000003e803e8", "#ff0000"),   # H 0: gewoon rood. Wit is een andere work_mode, geen kleur
    ("007803e803e8", "#00ff00"),   # H 120
    ("00f003e803e8", "#0000ff"),   # H 240
    ("0000000003e8", "#ffffff"),   # S 0: wit
    ("000003e80000", "#000000"),   # V 0
    ("ff00000000ffff", "#ff0000"),  # de oude 14-tekenvorm: RRGGBB HHHH SS VV
    ("xyz", None), ("", None), (None, None), ("0005", None),
])
def test_colour_data_is_hsv_and_shown_as_rgb(raw, want):
    from kkaddon.tuyahub import colour_to_hex
    assert colour_to_hex(raw) == want


@pytest.mark.parametrize("rgb,like,want", [
    ("#ff0000", "000503e803e8", "000003e803e8"),
    ("#00ff00", "000503e803e8", "007803e803e8"),
    ("#0000ff", None, "00f003e803e8"),            # nog geen waarde bekend: de 12-tekenvorm
    ("#ffffff", "000503e803e8", "0000000003e8"),
    ("0000ff", "000503e803e8", "00f003e803e8"),   # de # mag ontbreken
    ("#ff0000", "ff00000000ffff", "ff00000000ffff"),  # de oude vorm blijft de oude vorm
])
def test_rgb_goes_back_into_the_form_the_lamp_uses(rgb, like, want):
    from kkaddon.tuyahub import hex_to_colour
    assert hex_to_colour(rgb, like) == want


def test_every_colour_survives_the_round_trip():
    from kkaddon.tuyahub import colour_to_hex, hex_to_colour
    for rgb in ("#ff1500", "#12ab34", "#808080", "#010203", "#fedcba", "#00ffee"):
        back = colour_to_hex(hex_to_colour(rgb, "000503e803e8"))
        assert all(abs(int(rgb[i:i + 2], 16) - int(back[i:i + 2], 16)) <= 1 for i in (1, 3, 5)), (rgb, back)  # S en V zijn op 1/1000 nauwkeurig


def test_a_lamp_offers_its_colour_and_sets_it_with_the_colour_mode(tmp_path):
    hub, did = hub_with(tmp_path, LAMP, {"20": True, "21": "white", "22": 713, "24": "000503e803e8", "25": "225a5a0100"})
    pts = {p["code"]: p for p in hub.status()[0]["points"]}
    assert pts["colour_data"]["colour"] == "#ff1500" and pts["colour_data"]["colour_rw"]
    assert not pts["colour_data"]["rw"], "geen poort: dat is een 0/1 of een getal"
    assert pts["scene_data"]["colour"] is None and not pts["scene_data"]["colour_rw"] and pts["bright_value"]["colour"] is None

    class C:
        sent = []
        def set_dps(self, dps):
            self.sent.append(dps)
            return True

    hub.clients[did] = C()
    hub.set(did, "24", "#00ff00")
    assert C.sent == [{"24": "007803e803e8", "21": "colour"}], "kleur en kleurmodus in één opdracht"
    assert hub.command(f"kruisschakelaars/tuya/{did}/24/set", "#0000FF") and C.sent[-1] == {"24": "00f003e803e8", "21": "colour"}


@pytest.mark.parametrize("payload", ["rood", "#ff00", "#gg0000", "", "#ff0000ff", "000503e803e8"])
def test_a_colour_must_be_rrggbb(tmp_path, payload):
    hub, did = hub_with(tmp_path, LAMP, {"20": True, "21": "colour", "24": "000503e803e8"})
    with pytest.raises(ModelError, match="toegestaan"):
        hub.set(did, "24", payload)


def test_a_lamp_without_a_colour_mode_still_gets_its_colour(tmp_path):
    only = {"services": [{"properties": [{"abilityId": 5, "code": "colour_data_v2", "accessMode": "rw", "typeSpec": {"type": "string"}}]}]}
    hub, did = hub_with(tmp_path, {**LAMP, "model": json.dumps(only)}, {"5": "000003e803e8"})

    class C:
        sent = []
        def set_dps(self, dps):
            self.sent.append(dps)
            return True

    hub.clients[did] = C()
    hub.set(did, "5", "#00ff00")
    assert C.sent == [{"5": "007803e803e8"}]


def test_a_read_only_colour_is_shown_but_not_set(tmp_path):
    ro = {"services": [{"properties": [{"abilityId": 5, "code": "colour_data", "accessMode": "ro", "typeSpec": {"type": "string"}}]}]}
    hub, did = hub_with(tmp_path, {**LAMP, "model": json.dumps(ro)}, {"5": "000003e803e8"})
    p = hub.status()[0]["points"][0]
    assert p["colour"] == "#ff0000" and not p["colour_rw"]
    with pytest.raises(ModelError, match="toegestaan"):
        hub.set(did, "5", "#00ff00")


def test_scaled_number_is_converted_back():
    assert TuyaHub.convert({"access": "rw", "type": "value", "scale": 1, "min": 0, "max": 1000}, "23.5") == 235


def test_key_never_leaves_the_add_on(tmp_path):
    hub, did = hub_with(tmp_path)
    out = json.dumps([hub.status(), hub.discovery(), hub.states()])
    assert KEY.decode() not in out
    assert hub.status()[0]["device_id"] == DEV and hub.status()[0]["has_key"]
    assert "tuya" not in (tmp_path / "network.json").read_text(encoding="utf-8") if (tmp_path / "network.json").exists() else True


def test_devices_survive_a_restart_and_the_file_is_private(tmp_path):
    hub, did = hub_with(tmp_path)
    r = Rig(tmp_path)
    assert TuyaHub(tmp_path, r.engine).devices[did]["key"] == KEY.decode()
    if os.name == "posix":
        assert stat.S_IMODE((tmp_path / "tuya.json").stat().st_mode) == 0o600


def test_found_version_is_remembered(tmp_path):
    hub, did = hub_with(tmp_path, {**CHARGER, "version": "auto"})
    hub._on_version(did, "3.5")
    assert TuyaHub(tmp_path, Rig(tmp_path).engine).devices[did]["version"] == "3.5"


@pytest.mark.parametrize("bad,word", [
    ({"key": "short"}, "16"), ({"host": "https://192.168.8.26/"}, "adres"), ({"device_id": "x"}, "device"), ({"name": ""}, "naam"),
    ({"version": "9"}, "versie"),
])
def test_bad_input_is_refused(tmp_path, bad, word):
    async def go():
        hub = TuyaHub(tmp_path, Rig(tmp_path).engine)
        with pytest.raises(ModelError, match=word):
            hub.add({**CHARGER, **bad})
        assert not hub.devices
    asyncio.run(go())


def test_edit_without_key_keeps_it_and_duplicates_are_refused(tmp_path):
    async def go():
        hub = TuyaHub(tmp_path, Rig(tmp_path).engine)
        did = hub.add(dict(CHARGER))
        hub.update(did, {"name": "Lader 2", "key": ""})
        assert hub.devices[did]["key"] == KEY.decode() and hub.devices[did]["name"] == "Lader 2"
        with pytest.raises(ModelError):
            hub.add(dict(CHARGER))
        assert hub.remove(did) and not hub.remove(did) and did not in hub.values
        hub.close()
    asyncio.run(go())


def test_a_new_block_starts_empty_and_connects_when_complete(tmp_path):
    async def go():
        r = Rig(tmp_path)
        hub = TuyaHub(tmp_path, r.engine)
        did = hub.add({})
        assert hub.devices[did]["name"] == "Tuya" and did not in hub.clients and not hub.status()[0]["configured"]
        hub.update(did, {"device_id": DEV, "host": "192.0.2.1"})
        assert did not in hub.clients
        hub.update(did, {"key": KEY.decode()})
        assert did in hub.clients and hub.status()[0]["configured"]
        hub.close()
    asyncio.run(go())


def test_block_on_the_schema_shows_the_main_values_and_no_key(tmp_path):
    async def go():
        r = Rig(tmp_path)
        hub = TuyaHub(tmp_path, r.engine)
        did = hub.add(dict(CHARGER))
        hub.devices[did]["product"] = FEYREE_PID
        hub.close()
        hub._on_dps(did, REPORT)
        page = schema.view(r.model, r.engine.snapshot())
        r.model.set_schema({**r.model.schema, "pages": [{"id": "p1", "name": "Garage"}]})
        schema.place(r.model, r.engine.snapshot(), f"y:{did}", "p1", 40, 40)
        view = schema.view(r.model, r.engine.snapshot())
        b = next(x for x in view["blocks"] if x["key"] == f"y:{did}")
        assert b["kind"] == "tuya" and b["page"] == "p1"
        assert [p["name"] for p in b["pin"]] == ["Laadstroom", "RFID verplicht", "Laden"]  # links: instellen
        assert [p["name"] for p in b["pout"]] == ["Energie laatste beurt", "Status", "Spanning L1", "Datapunt 999"]  # rechts: meldingen
        assert b["pout"][2]["value"] == 236.3 and b["pout"][2]["unit"] == "V"
        assert len(b["gangs"]) == 4 and not any(g["touch"] or g["relay"] for g in b["gangs"])  # zo hoog als de langste kant
        assert "Softwareversie" not in [p["name"] for p in b["pout"]] and "Hardwareversie" not in [p["name"] for p in b["pout"]]  # diagnose: alleen de zijbalk
        assert KEY.decode() not in json.dumps(view) and KEY.decode() not in json.dumps(r.engine.snapshot())
        assert page["blocks"]
        assert hub.remove(did)
        assert f"y:{did}" not in r.model.schema["blocks"]
        assert not any(x["key"] == f"y:{did}" for x in schema.view(r.model, r.engine.snapshot())["blocks"])
    asyncio.run(go())


MODEL = {"services": [{"properties": [
    {"abilityId": 1, "code": "switch_1", "accessMode": "rw", "typeSpec": {"type": "bool"}},
    {"abilityId": 9, "code": "power", "accessMode": "ro", "typeSpec": {"type": "value", "unit": "kW·h", "scale": 1, "min": 0, "max": 100}},
    {"abilityId": 5, "code": "blob", "accessMode": "rw", "typeSpec": {"type": "raw"}},
]}]}


@pytest.mark.parametrize("text", [json.dumps(MODEL), json.dumps({"result": {"model": json.dumps(MODEL)}, "success": True}), json.dumps({"model": json.dumps(MODEL)})])
def test_tuya_data_model_is_understood(text):
    m = parse_model(text)
    assert m["1"]["access"] == "rw" and m["9"]["unit"] == "kWh" and m["9"]["scale"] == 1 and m["5"]["hide"]


@pytest.mark.parametrize("text", ["", "{}", "[1]", '{"services":[]}'])
def test_nonsense_is_not_a_data_model(text):
    with pytest.raises(ModelError):
        parse_model(text)


def test_a_pasted_model_replaces_the_built_in_one(tmp_path):
    hub, did = hub_with(tmp_path, dps={"1": True})

    async def go():
        hub.update(did, {"model": json.dumps(MODEL)})
        hub.close()
    asyncio.run(go())
    assert hub.devices[did]["product"] == "" and "switch_1" in by_name(hub)


def test_device_with_a_pasted_model_can_switch(tmp_path):
    hub, did = hub_with(tmp_path, {**CHARGER, "device_id": DEV[:-1] + "k", "product": "", "model": json.dumps(MODEL)}, {"1": True, "9": 123})
    names = by_name(hub)
    assert names["switch_1"][0] == "switch" and "command_topic" in names["switch_1"][1] and names["power"][0] == "sensor"
    assert hub.states()[hub.t_state(did, "9")][0] == "12.3"


# ------------------------------------------------------------ eenmalig uit de cloud

def test_an_old_profile_becomes_the_product(tmp_path):
    (tmp_path / "tuya.json").write_text(json.dumps({"devices": {"lader": {**CHARGER, "product": None, "profile": "feyree"}}}), encoding="utf-8")
    hub = TuyaHub(tmp_path, Rig(tmp_path).engine)
    assert hub.devices["lader"]["product"] == FEYREE_PID and "profile" not in hub.devices["lader"]
    assert hub.status()[0]["product"] == "Feyree EV-lader"


def test_another_device_id_forgets_the_product(tmp_path):
    hub, did = hub_with(tmp_path)

    async def go():
        hub.update(did, {"device_id": DEV[:-1] + "z"})
        hub.close()
    asyncio.run(go())
    assert hub.devices[did]["product"] == ""


def test_cloud_secret_is_kept_and_never_shown(tmp_path):
    hub, did = hub_with(tmp_path)
    hub.set_cloud({"id": "a" * 20, "secret": "s" * 32, "region": "weu"})
    hub.set_cloud({"id": "a" * 20, "secret": ""})
    assert hub.cloud["secret"] == "s" * 32 and hub.cloud_ready()
    assert "s" * 32 not in json.dumps(hub.status()) and hub.status()[0]["cloud"] == {"id": "a" * 20, "region": "weu", "has_secret": True}
    assert TuyaHub(tmp_path, Rig(tmp_path).engine).cloud["secret"] == "s" * 32
    for bad in ({"id": "x y"}, {"region": "mars"}):
        with pytest.raises(ModelError):
            hub.set_cloud(bad)


def fake_cloud(seen, product="p" * 16, key="k" * 16):
    from aiohttp import web

    async def handle(request):
        token = request.headers.get("access_token", "")
        want = sign("cid0123456", "secret0123456789", request.headers["t"], request.headers["nonce"], "GET", request.path_qs, token=token)
        if request.headers.get("sign") != want:
            return web.json_response({"success": False, "msg": "sign invalid"})
        seen.append(request.path_qs)
        if request.path == "/v1.0/token":
            return web.json_response({"success": True, "result": {"access_token": "tok"}})
        if token != "tok":
            return web.json_response({"success": False, "msg": "token invalid"})
        if request.path.endswith("/model"):
            return web.json_response({"success": True, "result": {"model": json.dumps(MODEL)}})
        return web.json_response({"success": True, "result": {"local_key": key, "product_id": product, "name": "Wi-Fi Smart Switch", "custom_name": "Buitenkeuken", "ip": "81.1.2.3"}})

    app = web.Application()
    app.router.add_get("/{tail:.*}", handle)
    return app


def test_key_and_model_come_from_the_cloud(tmp_path):
    from aiohttp.test_utils import TestServer

    async def go():
        seen = []
        srv = TestServer(fake_cloud(seen))
        await srv.start_server()
        try:
            hub = TuyaHub(tmp_path, Rig(tmp_path).engine)
            hub.cloud_base = str(srv.make_url("")).rstrip("/")
            did = hub.add({"device_id": DEV, "host": "192.0.2.1"})
            with pytest.raises(ModelError, match="Access ID"):
                await hub.fetch(did)
            hub.set_cloud({"id": "cid0123456", "secret": "secret0123456789"})
            await hub.fetch(did)
            dev = hub.devices[did]
            assert dev["key"] == "k" * 16 and dev["name"] == "Buitenkeuken" and "1" in dev["defs"] and dev["host"] == "192.0.2.1"
            assert did in hub.clients, "met de sleutel erbij verbindt het toestel"
            assert seen == ["/v1.0/token?grant_type=1", f"/v2.0/cloud/thing/{DEV}", f"/v2.0/cloud/thing/{DEV}/model"]
            hub.cloud["secret"] = "fout0123456789"
            with pytest.raises(ModelError, match="sign invalid"):
                await hub.fetch(did)
            hub.close()
        finally:
            await srv.close()
    asyncio.run(go())


def test_a_known_product_from_the_cloud_gets_its_built_in_names(tmp_path):
    from aiohttp.test_utils import TestServer

    async def go():
        srv = TestServer(fake_cloud([], product=FEYREE_PID))
        await srv.start_server()
        try:
            hub = TuyaHub(tmp_path, Rig(tmp_path).engine)
            hub.cloud_base = str(srv.make_url("")).rstrip("/")
            hub.set_cloud({"id": "cid0123456", "secret": "secret0123456789"})
            did = hub.add({"name": "Lader", "device_id": DEV})
            await hub.fetch(did)
            assert hub._defs(did)["115"]["name"] == "Laadstroom" and hub.status()[0]["product"] == "Feyree EV-lader"
            assert hub.devices[did]["name"] == "Lader", "een eigen naam blijft"
            hub.close()
        finally:
            await srv.close()
    asyncio.run(go())


# ------------------------------------------------------------ zoeken op het LAN

ANNOUNCE = {"ip": "192.168.8.26", "gwId": DEV, "active": 2, "ability": 0, "mode": 0, "encrypt": True, "productKey": "keyabc", "version": "3.3"}


def _frame55(body: bytes) -> bytes:
    import binascii
    import struct
    data = tuya.P55 + struct.pack(">III", 0, 0x13, len(body) + 8) + body
    return data + struct.pack(">I", binascii.crc32(data) & 0xFFFFFFFF) + tuya.S55


@pytest.mark.parametrize("make", [
    lambda j: _frame55(b"\x00\x00\x00\x00" + tuya.ecb_encrypt(tuya.UDP_KEY, j)),  # 6667: 3.3 en 3.4
    lambda j: _frame55(b"\x00\x00\x00\x00" + j),  # 6666: oude toestellen, leesbaar
    lambda j: tuya.pack("3.5", tuya.UDP_KEY, 0, 0x13, j + b"\x00\x00"),  # 6667: 3.5, met nullen erachter
])
def test_broadcasts_are_understood(make):
    j = json.dumps(ANNOUNCE).encode()
    assert tuya.parse_broadcast(make(j)) == {"id": DEV, "ip": "192.168.8.26", "version": "3.3", "product": "keyabc"}


@pytest.mark.parametrize("data", [b"", b"hallo", _frame55(b"\x00" * 20), _frame55(b'{"gwId":5}')])
def test_noise_is_not_a_broadcast(data):
    assert tuya.parse_broadcast(data) is None


def test_a_broadcast_fills_in_the_ip(tmp_path):
    async def go():
        hub = TuyaHub(tmp_path, Rig(tmp_path).engine)
        did = hub.add({"name": "Lader", "device_id": DEV, "key": KEY.decode()})
        other = DEV[:-1] + "q"
        hub.on_broadcast({"id": other, "ip": "192.168.8.30", "version": "3.4", "product": ""}, "192.168.8.30")
        assert [f["id"] for f in hub.status()[0]["unclaimed"]] == [other] and hub.devices[did]["host"] == ""
        hub.on_broadcast({"id": DEV, "ip": "192.168.8.26", "version": "3.5", "product": ""}, "192.168.8.26")
        assert hub.devices[did]["host"] == "192.168.8.26" and hub.devices[did]["version"] == "3.5" and did in hub.clients
        assert hub.status()[0]["found"]["ip"] == "192.168.8.26"

        class Up:
            connected = True
        hub.clients[did] = Up()
        hub.on_broadcast({"id": DEV, "ip": "192.168.8.99", "version": "3.5", "product": ""}, "192.168.8.99")
        assert hub.devices[did]["host"] == "192.168.8.26", "een verbonden toestel laten we met rust"
        hub.close()
    asyncio.run(go())


def test_listener_hears_a_real_datagram():
    import socket

    async def go():
        got = []
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        ts = await tuya.listen(lambda f, src: got.append((f["id"], src)), ports=(port,))
        try:
            loop = asyncio.get_running_loop()
            out, _ = await loop.create_datagram_endpoint(asyncio.DatagramProtocol, remote_addr=("127.0.0.1", port))
            out.sendto(_frame55(b"\x00\x00\x00\x00" + tuya.ecb_encrypt(tuya.UDP_KEY, json.dumps(ANNOUNCE).encode())))
            await _until(lambda: got, "broadcast ontvangen")
            out.close()
        finally:
            for t in ts.values():
                t.close()
        assert got == [(DEV, "127.0.0.1")]
    asyncio.run(go())


def test_found_devices_are_remembered_and_fill_in_a_new_block(tmp_path):
    async def go():
        hub = TuyaHub(tmp_path, Rig(tmp_path).engine)
        hub.on_broadcast({"id": DEV, "ip": "192.168.8.26", "version": "3.4", "product": ""}, "192.168.8.26")
        hub.close()
        raw = json.loads((tmp_path / "tuya.json").read_text(encoding="utf-8"))
        raw["found"][DEV[:-1] + "o"] = {"ip": "192.168.8.40", "version": "", "seen": 1}  # lang geleden: vergeten
        (tmp_path / "tuya.json").write_text(json.dumps(raw), encoding="utf-8")

        hub = TuyaHub(tmp_path, Rig(tmp_path).engine)
        assert list(hub.found) == [DEV]
        u = hub._unclaimed()
        assert [(f["id"], f["ip"], f["live"]) for f in u] == [(DEV, "192.168.8.26", True)]
        did = hub.add({"name": "Lader", "device_id": DEV, "key": KEY.decode()})
        assert hub.devices[did]["host"] == "192.168.8.26" and hub.devices[did]["version"] == "3.4" and did in hub.clients, "zonder op een broadcast te wachten"
        hub.close()
    asyncio.run(go())


def test_we_ask_like_the_app_and_ignore_our_own_question():
    import struct
    req = tuya.discovery_request("192.168.8.2")
    assert req[:4] == tuya.P66 and struct.unpack(">I", req[10:14])[0] == tuya.REQ_DEVINFO
    assert json.loads(tuya.unpack("3.5", tuya.UDP_KEY, req)[1]) == {"from": "app", "ip": "192.168.8.2"}
    assert tuya.parse_broadcast(req) is None
    answer = tuya.pack("3.5", tuya.UDP_KEY, 0, tuya.REQ_DEVINFO, json.dumps({**ANNOUNCE, "version": "3.5"}).encode())
    assert tuya.parse_broadcast(answer + b"\x00\x00")["version"] == "3.5", "rommel achter het frame mag"


def test_question_goes_out_and_the_answer_is_heard():
    import socket

    async def go():
        got = []
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        ts = await tuya.listen(lambda f, src: got.append(f), ports=(port,), on_other=lambda p, src, n: got.append(("vraag", p)))
        try:
            tuya.ask(ts[port], port, "127.0.0.1")
            await _until(lambda: got, "vraag ontvangen")
        finally:
            for t in ts.values():
                t.close()
        assert got == [("vraag", port)]
    asyncio.run(go())
