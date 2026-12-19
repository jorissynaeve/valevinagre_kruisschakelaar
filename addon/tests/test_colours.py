"""Kleur voor Tuya-lampen als onderdeel van het blok Scènes: de lampen en de kleur van een blok, regels met een kleur (met of zonder scène), de eerste stand die alleen
onthouden wordt, een lamp die niet reageert, de kleurkiezer, de omzetting van de kleurblokken van 0.67 en het schema."""
import asyncio
import json

import pytest

from kkaddon import colours, schema
from kkaddon import scenerules as sr
from kkaddon.model import Model, ModelError
from kkaddon.points import Points
from tests.rig import KEY
from tests.test_scenehub import NIGHT, Clock, calls, env, fill, local, settle, shutdown, switch  # noqa: F401
from tests.test_scenerules import at


class Lamps:
    """Twee RGB-lampen en een lamp die weigert; slaat op wat er gezet is."""

    def __init__(self):
        self.devices = {"ld": {}, "ld_2": {}, "kapot": {}}
        self.sent, self.refuse = [], {"kapot": "geen verbinding met het toestel"}

    def status(self):
        return [{"id": d, "name": {"ld": "LD - WiFi", "ld_2": "LD - WiFi 2", "kapot": "Kapot"}[d], "online": True,
                 "points": [{"dp": "24", "name": "colour_data", "value": "000503e803e8", "colour": "#ff1500", "colour_rw": True, "rw": False, "type": "string",
                             "unit": "", "options": [], "hide": False, "diag": False}]} for d in self.devices]

    def set(self, did, dp, value):
        if did in self.refuse:
            raise ModelError(self.refuse[did])
        self.sent.append((did, dp, value))


T1, T2, T3 = {"device": "ld", "dp": "24"}, {"device": "ld_2", "dp": "24"}, {"device": "kapot", "dp": "24"}
RED, BLUE, GREEN = "#ff0000", "#0000ff", "#00ff00"


def lamps_of(r):
    r.engine.points = Points(Lamps())
    r.engine.tuya_view = r.engine.points.tuya.status
    return r.engine.points.tuya


# ------------------------------------------------------------ de controle (colours.py en scenerules.py)

def test_a_colour_is_rrggbb_in_lowercase():
    assert colours.clean_colour("#FF8800") == "#ff8800"
    for bad in ("rood", "#ff00", "ff8800", "#gg0000", "", None, 5):
        with pytest.raises(ModelError, match="#rrggbb"):
            colours.clean_colour(bad)


def test_the_lamps_of_a_block_are_checked():
    assert colours.clean_lamps(None) == [] and colours.clean_lamps([T1, {"device": "r:atelier:y:ld", "dp": "24"}])[1]["device"] == "r:atelier:y:ld", "ook een lamp van een andere installatie"
    for bad, word in (([{"device": "", "dp": "24"}], "toestel"), ([{"device": "ld", "dp": ""}], "toestel"), ([{"device": "ld", "dp": "abc"}], "datapunt"),
                      ([{"device": "r:atelier:g:hal", "dp": "24"}], "Tuya"), ([T1, T1], "staat er al"), (["ld"], "toestel en een datapunt"),
                      ([{"device": f"l{n}", "dp": "24"} for n in range(colours.MAX_LAMPS + 1)], "maximaal"), ("ld", "maximaal")):
        with pytest.raises(ModelError, match=word):
            colours.clean_lamps(bad)


def test_a_rule_needs_a_scene_or_a_colour_or_both():
    ins = [{"id": "i1", "name": "A", "kind": "bool", "ref": "x"}]
    when = [{"op": "on", "in": "i1"}]
    ok = sr._clean_rules([{"when": when, "colour": "#AA0000"}, {"scene": "s1", "when": when}, {"scene": "s1", "colour": BLUE, "when": when}], ins, {"s1"})
    assert [(r["scene"], r.get("colour")) for r in ok] == [(None, "#aa0000"), ("s1", None), ("s1", BLUE)]
    for bad, word in (({"when": when}, "kies een scène of een kleur"), ({"scene": "weg", "when": when}, "kies een scène of een kleur"), ({"colour": "rood", "when": when}, "#rrggbb")):
        with pytest.raises(ModelError, match=word):
            sr._clean_rules([bad], ins, {"s1"})
    assert sr.used_scenes({"rules": ok}) == ["s1"], "een regel met alleen een kleur gebruikt geen scène"


def test_a_block_without_a_device_but_with_lamps_is_valid_and_keeps_its_colour(tmp_path):
    b = sr.clean_block({"name": "Voortuin", "lamps": [T1, T2], "colour": "#336699"}, None, {}, lambda ref: None, {}, {}, "q1")
    assert b["device"] == "" and b["lamps"] == [T1, T2] and b["colour"] == "#336699"
    assert sr.clean_block({}, None, {}, lambda ref: None, {}, {}, "q2")["colour"] == "#ffffff" and sr.clean_block({}, None, {}, lambda ref: None, {}, {}, "q2")["lamps"] == []
    st = sr.RuleStore(tmp_path / "r.json")
    st.items["q1"] = b
    st.next = 2
    st.save()
    assert sr.RuleStore(tmp_path / "r.json").items["q1"]["lamps"] == [T1, T2] and sr.RuleStore(tmp_path / "r.json").items["q1"]["colour"] == "#336699"
    p = tmp_path / "kapot.json"
    p.write_text(json.dumps({"next": 2, "blocks": {"q1": {"name": "X", "lamps": "ld", "colour": "rood", "inputs": [], "rules": []}}}), encoding="utf-8")
    old = sr.RuleStore(p).items["q1"]
    assert old["lamps"] == [] and old["colour"] == "#ffffff", "wat niet klopt valt weg, het blok blijft"


def test_dropping_a_scene_keeps_the_colour_of_a_rule_that_has_one():
    b = {"rules": [{"scene": "s1", "when": []}, {"scene": "s1", "colour": RED, "when": []}, {"scene": "s2", "when": []}]}
    assert sr.drop_scene(b, "s1") and b["rules"] == [{"scene": None, "colour": RED, "when": []}, {"scene": "s2", "when": []}]
    assert not sr.drop_scene(b, "s9")


# ------------------------------------------------------------ de regels sturen de lampen

async def garden(tmp_path, monkeypatch, lamps=(T1, T2)):
    """Een blok zonder ledstrip met twee lampen en een 0/1-ingang: aan is rood, uit (en niets anders) laat het zoals het was."""
    r, hub, esp, did, clock = await env(tmp_path, monkeypatch)
    tuya = lamps_of(r)
    setter, src = switch(r)
    bid = hub.scn.add_block({"name": "Voortuin", "lamps": list(lamps), "inputs": [{"name": "Avond", "kind": "bool", "ref": src}]})
    hub.scn.update_block(bid, {"rules": [{"colour": RED, "when": [{"op": "on", "in": "i1"}]}, {"colour": BLUE, "when": [{"op": "off", "in": "i1"}]}]})
    return r, hub, esp, did, clock, bid, tuya, setter


def test_the_first_state_is_only_remembered_and_a_change_sends_the_colour(tmp_path, monkeypatch):
    async def go():
        r, hub, esp, did, clock, bid, tuya, setter = await garden(tmp_path, monkeypatch)
        try:
            setter(True)
            hub.tick()
            assert tuya.sent == [] and hub.scn.cmem[bid] == {"colour": RED}, "na een herstart zet niets zichzelf"
            hub.tick()
            hub.tick()
            assert tuya.sent == [], "een ongewijzigde keuze stuurt niets"
            setter(False)
            hub.tick()
            assert tuya.sent == [("ld", "24", BLUE), ("ld_2", "24", BLUE)]
            v = hub.scn.rules_view()[0]
            assert v["active_colour"] == BLUE and v["colour_status"] == {"text": "#0000ff gezet op 2 lampen", "ok": True}
            assert any(e["t"] == "colour" and e["what"] == "set" and e["color"] == BLUE and e["how"] == "regels" for e in r.engine.log)
            hub.tick()
            assert len(tuya.sent) == 2
        finally:
            await shutdown(hub, esp)
    asyncio.run(go())


def test_changing_the_block_never_sets_a_lamp(tmp_path, monkeypatch):
    async def go():
        r, hub, esp, did, clock, bid, tuya, setter = await garden(tmp_path, monkeypatch)
        try:
            setter(True)
            hub.tick()
            hub.scn.update_block(bid, {"rules": [{"colour": BLUE, "when": [{"op": "on", "in": "i1"}]}]})
            hub.tick()
            hub.scn.update_block(bid, {"lamps": [T1]})
            hub.tick()
            assert tuya.sent == [] and hub.scn.cmem[bid] == {"colour": BLUE}, "een andere regel of lamp is een nieuwe eerste stand"
        finally:
            await shutdown(hub, esp)
    asyncio.run(go())


def test_when_no_rule_has_a_colour_the_lamps_stay_as_they_are(tmp_path, monkeypatch):
    async def go():
        r, hub, esp, did, clock, bid, tuya, setter = await garden(tmp_path, monkeypatch)
        try:
            hub.scn.update_block(bid, {"rules": [{"colour": RED, "when": [{"op": "on", "in": "i1"}]}]})
            setter(True)
            hub.tick()
            setter(False)
            hub.tick()
            assert tuya.sent == [] and hub.scn.cmem[bid] == {"colour": None}
            setter(True)
            hub.tick()
            assert tuya.sent == [("ld", "24", RED), ("ld_2", "24", RED)], "weer een regel met een kleur: dat is na een eerste stand gewoon een verandering"
        finally:
            await shutdown(hub, esp)
    asyncio.run(go())


def test_a_lamp_that_does_not_answer_is_retried_later_and_does_not_stop_the_others(tmp_path, monkeypatch):
    async def go():
        r, hub, esp, did, clock, bid, tuya, setter = await garden(tmp_path, monkeypatch, [T3, T1, T2])
        try:
            setter(True)
            hub.tick()
            setter(False)
            hub.tick()
            assert [t[0] for t in tuya.sent] == ["ld", "ld_2"], "de rest kreeg de kleur wel"
            v = hub.scn.rules_view()[0]
            assert not v["colour_status"]["ok"] and "2 van 3" in v["colour_status"]["text"]
            assert any(e["t"] == "colour" and e["what"] == "failed" and e["failed"] == 1 for e in r.engine.log)
            hub.tick()
            assert len(tuya.sent) == 2, "pas na een minuut weer proberen"
            clock.advance(61)
            tuya.refuse.clear()
            hub.tick()
            assert [t[0] for t in tuya.sent[2:]] == ["kapot", "ld", "ld_2"], "alle lampen opnieuw: de volgorde van het blok"
            assert hub.scn.rules_view()[0]["colour_status"]["ok"] and hub.scn.cmem[bid] == {"colour": BLUE}
            n = len(tuya.sent)
            hub.tick()
            assert len(tuya.sent) == n, "gelukt: klaar"
        finally:
            await shutdown(hub, esp)
    asyncio.run(go())


def test_a_block_with_a_strip_and_lamps_drives_both(tmp_path, monkeypatch):
    async def go():
        r, hub, esp, did, clock = await env(tmp_path, monkeypatch)
        try:
            tuya = lamps_of(r)
            a = hub.scn.add({"name": "Avond", "def": NIGHT})
            setter, src = switch(r)
            bid = hub.scn.add_block({"name": "Avond", "device": did, "lamps": [T1], "inputs": [{"name": "Aan", "kind": "bool", "ref": src}]})
            hub.scn.update_block(bid, {"rules": [{"scene": a, "colour": GREEN, "when": [{"op": "on", "in": "i1"}]}]})
            await fill(hub, did, esp)
            hub.tick()
            assert hub.scn.rmem[bid] == {"scene": None} and hub.scn.cmem[bid] == {"colour": None}
            setter(True)
            hub.tick()
            await settle(hub, did)
            assert calls(esp, "play") == [("play", {"slot": 1})] and tuya.sent == [("ld", "24", GREEN)], "de scène en de kleur samen"
            setter(False)
            hub.tick()
            await settle(hub, did)
            assert calls(esp, "stop") == [("stop", {"slot": 1})] and len(tuya.sent) == 1, "de strip stopt, de lamp houdt zijn kleur"
        finally:
            await shutdown(hub, esp)
    asyncio.run(go())


def test_a_block_with_nothing_to_drive_sleeps(tmp_path, monkeypatch):
    async def go():
        r, hub, esp, did, clock = await env(tmp_path, monkeypatch)
        try:
            setter, src = switch(r)
            bid = hub.scn.add_block({"name": "Leeg", "inputs": [{"name": "Aan", "kind": "bool", "ref": src}]})
            hub.scn.update_block(bid, {"rules": [{"colour": RED, "when": [{"op": "on", "in": "i1"}]}]})
            setter(True)
            hub.tick()
            assert bid not in hub.scn.cmem and bid not in hub.scn.rmem and hub.scn.rules_view()[0]["active_rule"] is None
        finally:
            await shutdown(hub, esp)
    asyncio.run(go())


# ------------------------------------------------------------ de kleurkiezer

def test_the_colour_picker_saves_the_colour_and_sets_the_lamps_at_once(tmp_path, monkeypatch):
    async def go():
        r, hub, esp, did, clock = await env(tmp_path, monkeypatch)
        try:
            tuya = lamps_of(r)
            bid = hub.scn.add_block({"name": "Voortuin", "lamps": [T1, T2]})
            out = hub.scn.apply_colour(bid, "#3366FF")
            assert out == {"ok": True, "sent": 2, "failed": [], "text": "#3366ff gezet op 2 lampen"}
            assert tuya.sent == [("ld", "24", "#3366ff"), ("ld_2", "24", "#3366ff")] and hub.scn.rules.items[bid]["colour"] == "#3366ff"
            assert any(e["t"] == "colour" and e["how"] == "hand" for e in r.engine.log)
            with pytest.raises(ModelError, match="#rrggbb"):
                hub.scn.apply_colour(bid, "rood")
            with pytest.raises(ModelError, match="onbekend"):
                hub.scn.apply_colour("q99", RED)
            assert hub.scn.rules.items[bid]["colour"] == "#3366ff"
            hub.scn.update_block(bid, {"lamps": []})
            assert "geen lampen" in hub.scn.apply_colour(bid, RED)["text"]
        finally:
            await shutdown(hub, esp)
    asyncio.run(go())


# ------------------------------------------------------------ de kleurblokken van 0.67

def test_a_colour_block_from_0_67_becomes_a_scenes_block_on_the_same_place(tmp_path, monkeypatch):
    async def go():
        r, hub, esp, did, clock = await env(tmp_path, monkeypatch)
        try:
            m = r.model
            m.load_dict({**m.to_dict(), "colours": {"voortuin": {"name": "Voortuin", "color": "#12AB34", "targets": [T1, T2]}, "stuk": {"name": "x", "color": "rood", "targets": []}},
                         "schema": {"pages": [{"id": "tuin", "name": "Tuin"}], "blocks": {"u:voortuin": {"page": "tuin", "x": 10, "y": 20}}, "switches": {}, "names": {}}})
            assert list(m.legacy_colours) == ["voortuin"], "een kapot blok valt weg, de rest blijft"
            hub.scn._migrate_colours()
            (bid, b), = [(k, v) for k, v in hub.scn.rules.items.items() if v["name"] == "Voortuin"]
            assert b["lamps"] == [T1, T2] and b["colour"] == "#12ab34" and b["device"] == "" and b["rules"] == []
            assert m.schema["blocks"] == {f"q:{bid}": {"page": "tuin", "x": 10, "y": 20}} and not m.legacy_colours and "colours" not in m.to_dict()
            hub.scn._migrate_colours()
            assert sum(1 for v in hub.scn.rules.items.values() if v["name"] == "Voortuin") == 1, "een tweede keer doet niets"
            assert lamps_of(r).sent == [], "de omzetting zet nooit een lamp"
        finally:
            await shutdown(hub, esp)
    asyncio.run(go())


def test_with_too_many_blocks_the_old_colour_blocks_wait(tmp_path, monkeypatch):
    async def go():
        r, hub, esp, did, clock = await env(tmp_path, monkeypatch)
        try:
            for n in range(sr.MAX_BLOCKS):
                hub.scn.add_block({"name": f"B{n}"})
            r.model.load_dict({**r.model.to_dict(), "colours": {"voortuin": {"name": "Voortuin", "color": RED, "targets": [T1]}}})
            hub.scn._migrate_colours()
            assert list(r.model.legacy_colours) == ["voortuin"] and r.model.to_dict()["colours"]["voortuin"]["targets"] == [T1], "niets gaat verloren"
        finally:
            await shutdown(hub, esp)
    asyncio.run(go())


# ------------------------------------------------------------ het schema

def test_the_block_shows_the_lamps_the_colour_and_what_the_rules_choose(tmp_path, monkeypatch):
    async def go():
        r, hub, esp, did, clock, bid, tuya, setter = await garden(tmp_path, monkeypatch)
        try:
            hub.scn.update_block(bid, {"colour": "#336699"})
            setter(True)
            hub.tick()
            b = next(x for x in schema.view(r.model, r.engine.snapshot())["blocks"] if x["key"] == f"q:{bid}")
            assert b["kind"] == "scenes" and b["colour"] == "#336699" and b["active_colour"] == RED and b["rows"] == 2, "een ingang en de lampenrij: zonder ledstrip geen scène-rij"
            assert b["labels"] == ["LD - WiFi · colour_data", "LD - WiFi 2 · colour_data"] and b["lamps"] == [T1, T2]
            assert [x["colour"] for x in b["rules"]] == [RED, BLUE] and b["device"] == ""
        finally:
            await shutdown(hub, esp)
    asyncio.run(go())


# ------------------------------------------------------------ de web-API

def test_the_api_saves_lamps_and_rules_and_applies_a_colour(tmp_path, monkeypatch):
    from tests.test_scenehub import Env

    async def go():
        r, hub, esp, did, clock = await env(tmp_path, monkeypatch)
        tuya = lamps_of(r)
        c = await Env(tmp_path, hub, r).client()
        try:
            res = await c.post("/api/scenerules", json={"name": "Voortuin", "lamps": [T1, T2]})
            bid = (await res.json())["id"]
            assert res.status == 200
            res = await c.put(f"/api/scenerules/{bid}", json={"colour": "#ff00ff"})
            assert res.status == 200 and tuya.sent == [], "bewaren is niet toepassen"
            res = await c.post(f"/api/scenerules/{bid}/colour", json={"color": "#0000ff"})
            body = await res.json()
            assert res.status == 200 and body["result"]["ok"] and body["result"]["sent"] == 2
            assert tuya.sent == [("ld", "24", BLUE), ("ld_2", "24", BLUE)]
            st = await (await c.get("/api/state")).json()
            assert st["scenerules"][0]["colour"] == BLUE and st["scenerules"][0]["colour_status"]["ok"]
            res = await c.post(f"/api/scenerules/{bid}/colour", json={"color": "rood"})
            assert res.status == 400 and "#rrggbb" in await res.text()
            assert (await c.post("/api/scenerules/q99/colour", json={"color": RED})).status == 400
            assert (await c.put("/api/colours/voortuin", json={"color": RED})).status in (404, 405), "het aparte kleurblok bestaat niet meer"
        finally:
            await c.close()
            await shutdown(hub, esp)
    asyncio.run(go())
