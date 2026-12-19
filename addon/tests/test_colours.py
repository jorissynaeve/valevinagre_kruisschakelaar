"""Lampen in het blok Scènes: een blok heeft een type (ledstrip of lamp) en zijn eigen scènes; een lampscène is een kleur voor Tuya-lampen. De regels kiezen de scène, de eerste
stand wordt alleen onthouden, een lamp die niet reageert, ▶ bij een scène, de omzetting van oudere gegevens (kleurblokken van 0.67, kleuren in regels van 0.68, de gedeelde
bibliotheek van voor 0.69) en het schema."""
import asyncio
import json

import pytest

from kkaddon import colours, schema
from kkaddon import scenerules as sr
from kkaddon.model import Model, ModelError
from kkaddon.points import Points
from tests.rig import KEY
from tests.test_scenehub import NIGHT, RAINBOW, Clock, add_scene, calls, env, fill, local, settle, shutdown, switch  # noqa: F401


class Lamps:
    """Twee RGB-lampen en een lamp die weigert; slaat op wat er gezet is."""

    def __init__(self):
        self.devices = {"ld": {}, "ld_2": {}, "kapot": {}}
        self.sent, self.refuse = [], {"kapot": "geen verbinding met het toestel"}
        self.nopower = set()  # toestellen zonder aan/uit-datapunt

    def status(self):
        return [{"id": d, "name": {"ld": "LD - WiFi", "ld_2": "LD - WiFi 2", "kapot": "Kapot"}[d], "online": True,
                 "points": [{"dp": "24", "name": "colour_data", "value": "000503e803e8", "colour": "#ff1500", "colour_rw": True, "rw": False, "type": "string",
                             "unit": "", "options": [], "hide": False, "diag": False},
                            ] + ([] if d in self.nopower else [{"dp": "20", "name": "switch_led", "value": True, "rw": True, "type": "bool", "unit": "", "options": [], "hide": False, "diag": False}])}
                for d in self.devices]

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


def lamp(colour, name=None):
    return {"name": name or f"Kleur {colour}", "def": {"kind": "lamp", "color": colour}}


def test_a_rule_needs_a_scene_of_the_block():
    ins = [{"id": "i1", "name": "A", "kind": "bool", "ref": "x"}]
    when = [{"op": "on", "in": "i1"}]
    ok = sr._clean_rules([{"scene": "s1", "when": when, "colour": "#AA0000"}], ins, {"s1"})
    assert ok == [{"scene": "s1", "when": when}], "een kleur zit in de scène, niet in de regel"
    for bad, word in (({"when": when}, "kies een scène"), ({"scene": "s2", "when": when}, "van dit blok"), ({"colour": BLUE, "when": when}, "kies een scène")):
        with pytest.raises(ModelError, match=word):
            sr._clean_rules([bad], ins, {"s1"})
    assert sr._clean_rules([{"colour": BLUE, "when": when}], ins, set(), legacy=True) == [{"scene": None, "when": when, "colour": BLUE}], "alleen bij het laden van een bestand van 0.68"


def test_a_block_has_a_type_and_the_devices_that_fit_it(tmp_path):
    ok = lambda raw, old=None: sr.clean_block(raw, old, set(), lambda ref, kind: None, {"dev"}, {}, "q1")  # noqa: E731
    b = ok({"name": "Voortuin", "type": "lamp", "lamps": [T1, T2]})
    assert (b["type"], b["device"], b["lamps"]) == ("lamp", "", [T1, T2]) and ok({})["type"] == "strip"
    with pytest.raises(ModelError, match="geen ledstrip"):
        ok({"device": "dev"}, b)
    with pytest.raises(ModelError, match="geen lampen"):
        ok({"lamps": [T1]}, ok({}))
    with pytest.raises(ModelError, match="ledstrip of lamp"):
        ok({"type": "tv"})
    c = ok({"type": "strip"}, b)
    assert (c["type"], c["lamps"], c["device"]) == ("strip", [], ""), "een ander type wist de apparaten van het vorige"
    st = sr.RuleStore(tmp_path / "r.json")
    st.items["q1"], st.next = b, 2
    st.save()
    assert sr.RuleStore(tmp_path / "r.json").items["q1"]["lamps"] == [T1, T2] and sr.RuleStore(tmp_path / "r.json").items["q1"]["type"] == "lamp"
    p = tmp_path / "oud.json"
    p.write_text(json.dumps({"next": 4, "blocks": {"q1": {"name": "X", "lamps": [T1], "inputs": [], "rules": []}, "q2": {"name": "Y", "device": "dev", "lamps": [T1], "inputs": [], "rules": []},
                                                    "q3": {"name": "Z", "type": "lamp", "device": "dev", "lamps": "stuk", "colour": "#12AB34", "inputs": [], "rules": []}}}), encoding="utf-8")
    old = sr.RuleStore(p)
    assert old.items["q1"]["type"] == "lamp" and old.items["q1"]["lamps"] == [T1], "van voor 0.69: het type volgt uit wat er staat"
    assert old.items["q2"]["type"] == "strip" and old.items["q2"]["lamps"] == [], "een ledstrip en lampen samen kan niet meer: de lampen vallen weg"
    assert old.items["q3"]["type"] == "lamp" and old.items["q3"]["device"] == "" and old.legacy_colour == {"q3": "#12ab34"}


# ------------------------------------------------------------ de scènes van een blok

async def garden(tmp_path, monkeypatch, lamps=(T1, T2)):
    """Een lampblok zonder ledstrip met twee lampen, twee lampscènes (rood en blauw) en een 0/1-ingang: aan is rood, uit is blauw."""
    r, hub, esp, did, clock = await env(tmp_path, monkeypatch)
    tuya = lamps_of(r)
    setter, src = switch(r)
    bid = hub.scn.add_block({"name": "Voortuin", "type": "lamp", "lamps": list(lamps), "inputs": [{"name": "Avond", "kind": "bool", "ref": src}]})
    red, blue = hub.scn.add({"block": bid, **lamp(RED, "Rood")}), hub.scn.add({"block": bid, **lamp(BLUE, "Blauw")})
    hub.scn.update_block(bid, {"rules": [{"scene": red, "when": [{"op": "on", "in": "i1"}]}, {"scene": blue, "when": [{"op": "off", "in": "i1"}]}]})
    return r, hub, esp, did, clock, bid, tuya, setter, red, blue


def test_scenes_belong_to_one_block_and_are_never_shared(tmp_path, monkeypatch):
    async def go():
        r, hub, esp, did, clock, bid, tuya, setter, red, blue = await garden(tmp_path, monkeypatch)
        try:
            other = hub.scn.add_block({"name": "Achtertuin", "type": "lamp", "lamps": [T3], "inputs": [{"name": "Avond", "kind": "bool", "ref": None}]})
            assert hub.scn.owned(bid) == [red, blue] and hub.scn.owned(other) == []
            with pytest.raises(ModelError, match="van dit blok"):
                hub.scn.update_block(other, {"rules": [{"scene": red, "when": [{"op": "on", "in": "i1"}]}]})
            with pytest.raises(ModelError, match="blok"):
                hub.scn.add(lamp(RED))
            with pytest.raises(ModelError, match="blok"):
                hub.scn.add({"block": "q99", **lamp(RED)})
            with pytest.raises(ModelError, match="een kleur"):
                hub.scn.add({"block": bid, "name": "Strip", "def": NIGHT})
            with pytest.raises(ModelError, match="#rrggbb"):
                hub.scn.add({"block": bid, **lamp("rood")})
            with pytest.raises(ModelError, match="onbekend veld"):
                hub.scn.add({"block": bid, "name": "X", "def": {"kind": "lamp", "color": RED, "hold_s": 5}})
            with pytest.raises(ModelError, match="een kleur"):
                hub.scn.update(red, {"def": NIGHT})
            with pytest.raises(ModelError, match="scènes"):
                hub.scn.update_block(bid, {"type": "strip"})
            assert hub.scn.rules.items[bid]["type"] == "lamp"
            assert red not in hub.scn.lib.bytes and red not in hub.scn.lib.hashes, "een lampscène gaat nooit naar een ledstrip"
            assert [x["lamp"] for x in hub.scn.view_library()] == [True, True] and hub.scn.view_library()[0]["owner"] == bid and hub.scn.view_library()[0]["bytes"] is None
            hub.scn.delete_block(other)
            assert hub.scn.delete_block(bid) and hub.scn.lib.items == {}, "de scènes gaan met het blok mee"
        finally:
            await shutdown(hub, esp)
    asyncio.run(go())


def test_the_first_state_is_only_remembered_and_a_change_sends_the_colour(tmp_path, monkeypatch):
    async def go():
        r, hub, esp, did, clock, bid, tuya, setter, red, blue = await garden(tmp_path, monkeypatch)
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
            assert v["active_colour"] == BLUE and v["active"] == blue and v["colour_status"] == {"text": "#0000ff gezet op 2 lampen", "ok": True}
            assert [x["colour"] for x in v["rules"]] == [RED, BLUE] and v["type"] == "lamp"
            assert any(e["t"] == "colour" and e["what"] == "set" and e["color"] == BLUE and e["how"] == "regels" for e in r.engine.log)
            hub.tick()
            assert len(tuya.sent) == 2
        finally:
            await shutdown(hub, esp)
    asyncio.run(go())


def test_changing_the_block_or_a_scene_never_sets_a_lamp(tmp_path, monkeypatch):
    async def go():
        r, hub, esp, did, clock, bid, tuya, setter, red, blue = await garden(tmp_path, monkeypatch)
        try:
            setter(True)
            hub.tick()
            hub.scn.update_block(bid, {"lamps": [T1]})
            hub.tick()
            hub.scn.update(red, {"def": {"kind": "lamp", "color": GREEN}})
            hub.tick()
            assert tuya.sent == [] and hub.scn.cmem[bid] == {"colour": GREEN}, "een andere kleur in de scène is een nieuwe eerste stand: ▶ zet hem"
            assert hub.scn.apply_scene(bid, red)["ok"] and tuya.sent == [("ld", "24", GREEN)]
        finally:
            await shutdown(hub, esp)
    asyncio.run(go())


def test_when_no_rule_matches_the_lamps_stay_as_they_are(tmp_path, monkeypatch):
    async def go():
        r, hub, esp, did, clock, bid, tuya, setter, red, blue = await garden(tmp_path, monkeypatch)
        try:
            hub.scn.update_block(bid, {"rules": [{"scene": red, "when": [{"op": "on", "in": "i1"}]}]})
            setter(True)
            hub.tick()
            setter(False)
            hub.tick()
            assert tuya.sent == [] and hub.scn.cmem[bid] == {"colour": None}
            setter(True)
            hub.tick()
            assert tuya.sent == [("ld", "24", RED), ("ld_2", "24", RED)], "weer een regel: na een eerste stand is dat een verandering"
        finally:
            await shutdown(hub, esp)
    asyncio.run(go())


def test_a_lamp_that_does_not_answer_is_retried_later_and_does_not_stop_the_others(tmp_path, monkeypatch):
    async def go():
        r, hub, esp, did, clock, bid, tuya, setter, red, blue = await garden(tmp_path, monkeypatch, [T3, T1, T2])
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


def test_a_lamp_block_never_touches_a_strip_and_a_strip_block_never_touches_lamps(tmp_path, monkeypatch):
    async def go():
        r, hub, esp, did, clock = await env(tmp_path, monkeypatch)
        try:
            tuya = lamps_of(r)
            setter, src = switch(r)
            bid = hub.scn.add_block({"name": "Strip", "type": "strip", "device": did, "inputs": [{"name": "Aan", "kind": "bool", "ref": src}]})
            a = hub.scn.add({"block": bid, "name": "Avond", "def": NIGHT})
            hub.scn.update_block(bid, {"rules": [{"scene": a, "when": [{"op": "on", "in": "i1"}]}]})
            await fill(hub, did, esp)
            hub.tick()
            setter(True)
            hub.tick()
            await settle(hub, did)
            assert calls(esp, "play") == [("play", {"slot": 1})] and tuya.sent == [] and bid not in hub.scn.cmem
            assert hub.scn.rules_view()[0]["type"] == "strip" and hub.scn.rules_view()[0]["active_colour"] is None
            with pytest.raises(ModelError, match="lampblok"):
                hub.scn.apply_scene(bid, a)
        finally:
            await shutdown(hub, esp)
    asyncio.run(go())


def test_a_block_with_nothing_to_drive_sleeps(tmp_path, monkeypatch):
    async def go():
        r, hub, esp, did, clock = await env(tmp_path, monkeypatch)
        try:
            setter, src = switch(r)
            bid = hub.scn.add_block({"name": "Leeg", "type": "lamp", "inputs": [{"name": "Aan", "kind": "bool", "ref": src}]})
            red = hub.scn.add({"block": bid, **lamp(RED)})
            hub.scn.update_block(bid, {"rules": [{"scene": red, "when": [{"op": "on", "in": "i1"}]}]})
            setter(True)
            hub.tick()
            assert bid not in hub.scn.cmem and hub.scn.rules_view()[0]["active_rule"] is None
        finally:
            await shutdown(hub, esp)
    asyncio.run(go())


# ------------------------------------------------------------ ▶ bij een lampscène

def test_play_sets_the_colour_of_a_scene_on_the_lamps_at_once(tmp_path, monkeypatch):
    async def go():
        r, hub, esp, did, clock, bid, tuya, setter, red, blue = await garden(tmp_path, monkeypatch)
        try:
            out = hub.scn.apply_scene(bid, blue)
            assert out == {"ok": True, "sent": 2, "failed": [], "text": "#0000ff gezet op 2 lampen"}
            assert tuya.sent == [("ld", "24", BLUE), ("ld_2", "24", BLUE)]
            assert any(e["t"] == "colour" and e["how"] == "hand" for e in r.engine.log)
            other = hub.scn.add_block({"name": "Andere", "type": "lamp", "lamps": [T1]})
            for bad in ("s99", None, 5):
                with pytest.raises(ModelError, match="onbekende scène"):
                    hub.scn.apply_scene(bid, bad)
            with pytest.raises(ModelError, match="onbekende scène"):
                hub.scn.apply_scene(other, blue)  # een scène van een ander blok
            with pytest.raises(ModelError, match="onbekend blok"):
                hub.scn.apply_scene("q99", blue)
            hub.scn.update_block(bid, {"lamps": []})
            assert "geen lampen" in hub.scn.apply_scene(bid, blue)["text"]
        finally:
            await shutdown(hub, esp)
    asyncio.run(go())


# ------------------------------------------------------------ omzetten van oudere gegevens

def test_a_colour_block_from_0_67_becomes_a_lamp_block_with_a_scene_on_the_same_place(tmp_path, monkeypatch):
    async def go():
        r, hub, esp, did, clock = await env(tmp_path, monkeypatch)
        try:
            m = r.model
            m.load_dict({**m.to_dict(), "colours": {"voortuin": {"name": "Voortuin", "color": "#12AB34", "targets": [T1, T2]}, "stuk": {"name": "x", "color": "rood", "targets": []}},
                         "schema": {"pages": [{"id": "tuin", "name": "Tuin"}], "blocks": {"u:voortuin": {"page": "tuin", "x": 10, "y": 20}}, "switches": {}, "names": {}}})
            assert list(m.legacy_colours) == ["voortuin"], "een kapot blok valt weg, de rest blijft"
            hub.scn._migrate_colours()
            (bid, b), = [(k, v) for k, v in hub.scn.rules.items.items() if v["name"] == "Voortuin"]
            assert (b["type"], b["lamps"], b["device"], b["rules"]) == ("lamp", [T1, T2], "", [])
            (sid,) = hub.scn.owned(bid)
            assert hub.scn.lib.items[sid]["def"] == {"kind": "lamp", "color": "#12ab34"} and hub.scn.lib.items[sid]["name"] == "Kleur"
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


def test_colours_in_rules_and_the_loose_colour_of_0_68_become_lamp_scenes(tmp_path, monkeypatch):
    async def go():
        r, hub, esp, did, clock = await env(tmp_path, monkeypatch)
        try:
            setter, src = switch(r)
            hub.close()
            when = [{"op": "on", "in": "i1"}]
            ins = [{"id": "i1", "name": "Avond", "kind": "bool", "ref": src}]
            night = add_scene(hub, {"name": "Nacht", "def": NIGHT})
            (tmp_path / "scenerules.json").write_text(json.dumps({"next": 4, "blocks": {
                "q1": {"name": "Tuin", "device": "", "lamps": [T1], "colour": "#12AB34", "inputs": ins, "inext": 2,
                       "rules": [{"colour": RED, "when": when}, {"colour": RED, "when": [{"op": "off", "in": "i1"}]}, {"scene": night, "colour": BLUE, "when": when}]},
                "q2": {"name": "Alleen kleur", "device": "", "lamps": [T2], "colour": "#00FF00", "inputs": ins, "inext": 2, "rules": []},
                "q3": {"name": "Strip", "device": did, "lamps": [], "inputs": ins, "inext": 2, "rules": [{"colour": RED, "when": when}, {"scene": night, "colour": RED, "when": when}]}}}), encoding="utf-8")
            from kkaddon.espdevhub import EspDevHub
            h2 = EspDevHub(tmp_path, r.engine, port=0, poll=0.05)
            items = h2.scn.rules.items
            assert items["q1"]["type"] == "lamp" and items["q2"]["type"] == "lamp" and items["q3"]["type"] == "strip"
            names = {h2.scn.lib.items[s]["def"]["color"]: s for s in h2.scn.owned("q1")}
            assert sorted(names) == [BLUE, RED] and "#12ab34" not in names, "een scène per kleur; de losse kleur komt er niet bij als het blok al scènes heeft"
            assert [(x["scene"], "colour" in x) for x in items["q1"]["rules"]] == [(names[RED], False), (names[RED], False), (names[BLUE], False)]
            assert [h2.scn.lib.items[s]["def"]["color"] for s in h2.scn.owned("q2")] == ["#00ff00"], "de losse kleur van een blok zonder scènes wordt een scène"
            assert items["q3"]["rules"] == [{"scene": night, "when": when}] and h2.scn.lib.items[night]["owner"] == "q3", "een ledstripblok heeft geen kleuren in regels"
            assert not h2.scn.rules.legacy_colour and "colour" not in json.dumps(json.loads((tmp_path / "scenerules.json").read_text(encoding="utf-8"))["blocks"]["q1"]).replace("colour_", "")
            assert lamps_of(r).sent == []
            h2.close()
        finally:
            await shutdown(hub, esp)
    asyncio.run(go())


def test_the_shared_library_of_before_0_69_is_split_over_the_blocks(tmp_path, monkeypatch):
    async def go():
        r, hub, esp, did, clock = await env(tmp_path, monkeypatch)
        try:
            setter, src = switch(r)
            when = [{"op": "on", "in": "i1"}]
            ins = [{"id": "i1", "name": "Aan", "kind": "bool", "ref": src}]
            both, only_a, unused = (add_scene(hub, {"name": n, "def": NIGHT}) for n in ("Beide", "Alleen A", "Niemand"))
            hub.close()
            (tmp_path / "scenerules.json").write_text(json.dumps({"next": 3, "blocks": {
                "q1": {"name": "A", "type": "strip", "device": did, "inputs": ins, "inext": 2, "rules": [{"scene": both, "when": when}, {"scene": only_a, "when": [{"op": "off", "in": "i1"}]}]},
                "q2": {"name": "B", "type": "strip", "device": "", "inputs": ins, "inext": 2, "rules": [{"scene": both, "when": when}]}}}), encoding="utf-8")
            from kkaddon.espdevhub import EspDevHub
            h2 = EspDevHub(tmp_path, r.engine, port=0, poll=0.05)
            lib, items = h2.scn.lib.items, h2.scn.rules.items
            assert lib[both]["owner"] == "q1" and lib[only_a]["owner"] == "q1"
            copy = items["q2"]["rules"][0]["scene"]
            assert copy != both and lib[copy]["owner"] == "q2" and lib[copy]["name"] == "Beide" and lib[copy]["def"] == lib[both]["def"], "elk blok zijn eigen kopie"
            (loose,) = [k for k, v in items.items() if v["name"] == "Losse scènes"]
            assert lib[unused]["owner"] == loose, "een scène die niemand gebruikt blijft bewaard"
            assert not [s for s, it in lib.items() if it["owner"] == ""]
            assert h2.devices[did]["scn"]["sel"] == [both, only_a]
            h2.close()
            h3 = EspDevHub(tmp_path, r.engine, port=0, poll=0.05)
            assert sorted(h3.scn.lib.items) == sorted(lib) and sorted(h3.scn.rules.items) == sorted(items), "opnieuw laden doet niets meer"
            h3.close()
        finally:
            await shutdown(hub, esp)
    asyncio.run(go())


# ------------------------------------------------------------ het schema

def test_the_block_shows_the_lamps_and_what_the_rules_choose(tmp_path, monkeypatch):
    async def go():
        r, hub, esp, did, clock, bid, tuya, setter, red, blue = await garden(tmp_path, monkeypatch)
        try:
            setter(True)
            hub.tick()
            b = next(x for x in schema.view(r.model, r.engine.snapshot())["blocks"] if x["key"] == f"q:{bid}")
            assert b["kind"] == "scenes" and b["type"] == "lamp" and b["active_colour"] == RED and b["rows"] == 2, "een ingang en de lampenrij"
            assert b["labels"] == ["LD - WiFi · colour_data", "LD - WiFi 2 · colour_data"] and b["lamps"] == [T1, T2] and b["device"] == ""
            assert [x["colour"] for x in b["rules"]] == [RED, BLUE]
        finally:
            await shutdown(hub, esp)
    asyncio.run(go())


# ------------------------------------------------------------ de web-API

def test_the_api_makes_a_lamp_block_with_scenes_and_plays_them(tmp_path, monkeypatch):
    from tests.test_scenehub import Env

    async def go():
        r, hub, esp, did, clock = await env(tmp_path, monkeypatch)
        tuya = lamps_of(r)
        c = await Env(tmp_path, hub, r).client()
        try:
            res = await c.post("/api/scenerules", json={"name": "Voortuin", "type": "lamp", "lamps": [T1, T2]})
            bid = (await res.json())["id"]
            assert res.status == 200
            res = await c.post("/api/scenes", json={"block": bid, "name": "Blauw", "def": {"kind": "lamp", "color": "#0000ff"}})
            sid = (await res.json())["id"]
            assert res.status == 200 and tuya.sent == [], "een scène maken zet niets"
            lst = await (await c.get("/api/scenes")).json()
            assert [(x["id"], x["owner"], x["lamp"]) for x in lst] == [(sid, bid, True)]
            res = await c.post(f"/api/scenerules/{bid}/apply", json={"scene": sid})
            body = await res.json()
            assert res.status == 200 and body["result"]["ok"] and body["result"]["sent"] == 2
            assert tuya.sent == [("ld", "24", BLUE), ("ld_2", "24", BLUE)]
            st = await (await c.get("/api/state")).json()
            assert st["scenerules"][0]["type"] == "lamp" and st["scenerules"][0]["colour_status"]["ok"]
            assert (await c.post(f"/api/scenerules/{bid}/apply", json={"scene": "s99"})).status == 400
            assert (await c.post("/api/scenerules/q99/apply", json={"scene": sid})).status == 400
            assert (await c.post(f"/api/scenerules/{bid}/colour", json={"color": RED})).status in (404, 405), "de losse kleur bestaat niet meer"
            assert (await c.put(f"/api/scenes/{sid}", json={"def": {"kind": "lamp", "color": "#00ff00"}})).status == 200 and len(tuya.sent) == 2, "een scène wijzigen zet niets"
            assert (await c.delete(f"/api/scenerules/{bid}")).status == 200 and (await (await c.get("/api/scenes")).json()) == []
        finally:
            await c.close()
            await shutdown(hub, esp)
    asyncio.run(go())


# ------------------------------------------------------------ aan en uit in een lampscène

def test_a_scene_says_whether_the_lamp_goes_on_off_or_stays():
    assert colours.clean_scene({"kind": "lamp", "color": "#FF0000"}) == {"kind": "lamp", "color": "#ff0000", "power": "keep"}, "zonder power: zoals vóór 0.70"
    assert colours.clean_scene({"kind": "lamp", "color": RED, "power": "on"})["power"] == "on"
    assert colours.clean_scene({"kind": "lamp", "power": "off"}) == {"kind": "lamp", "power": "off"}, "uit heeft geen kleur nodig"
    for bad, word in (({"kind": "lamp", "power": "uit"}, "power"), ({"kind": "lamp", "power": "on"}, "#rrggbb"), ({"kind": "lamp"}, "#rrggbb"), ({"kind": "lamp", "color": RED, "x": 1}, "onbekend veld")):
        with pytest.raises(ModelError, match=word):
            colours.clean_scene(bad)
    assert [colours.effect({"kind": "lamp", "color": RED, **p}) for p in ({}, {"power": "on"}, {"power": "off"})] == [RED, RED + "+on", "off"]


def test_push_sets_the_colour_then_the_power_and_off_only_switches_off():
    lamps = Lamps()
    pts = Points(lamps)
    assert colours.push(pts, [T1, T2], {"kind": "lamp", "color": BLUE, "power": "on"}) == {"ok": True, "sent": 2, "failed": [], "text": "#0000ff en aan gezet op 2 lampen"}
    assert lamps.sent == [("ld", "24", BLUE), ("ld", "20", "ON"), ("ld_2", "24", BLUE), ("ld_2", "20", "ON")]
    lamps.sent.clear()
    assert colours.push(pts, [T1, T2], {"kind": "lamp", "power": "off"})["text"] == "uit gezet op 2 lampen"
    assert lamps.sent == [("ld", "20", "OFF"), ("ld_2", "20", "OFF")], "uit raakt de kleur niet aan"
    lamps.sent.clear()
    assert colours.push(pts, [T1], {"kind": "lamp", "color": RED})["text"] == "#ff0000 gezet op 1 lamp" and lamps.sent == [("ld", "24", RED)], "zo laten: geen aan/uit"
    lamps.sent.clear()
    lamps.nopower.add("ld_2")
    out = colours.push(pts, [T1, T2], {"kind": "lamp", "power": "off"})
    assert not out["ok"] and out["sent"] == 1 and "aan/uit-datapunt" in out["text"] and lamps.sent == [("ld", "20", "OFF")]
    out = colours.push(pts, [T2], {"kind": "lamp", "color": RED, "power": "keep"})
    assert out["ok"], "zonder aan/uit-datapunt kan een kleur nog wel als de lamp aan of uit blijft"


def test_a_rule_that_chooses_an_off_scene_switches_the_lamps_off(tmp_path, monkeypatch):
    async def go():
        r, hub, esp, did, clock, bid, tuya, setter, red, blue = await garden(tmp_path, monkeypatch)
        try:
            off = hub.scn.add({"block": bid, "name": "Uit", "def": {"kind": "lamp", "power": "off"}})
            on = hub.scn.add({"block": bid, "name": "Aan rood", "def": {"kind": "lamp", "color": RED, "power": "on"}})
            hub.scn.update_block(bid, {"rules": [{"scene": on, "when": [{"op": "on", "in": "i1"}]}, {"scene": off, "when": [{"op": "off", "in": "i1"}]}]})
            setter(False)
            hub.tick()
            assert tuya.sent == [] and hub.scn.cmem[bid] == {"colour": "off"}, "de eerste stand: niets"
            setter(True)
            hub.tick()
            assert tuya.sent == [("ld", "24", RED), ("ld", "20", "ON"), ("ld_2", "24", RED), ("ld_2", "20", "ON")]
            tuya.sent.clear()
            setter(False)
            hub.tick()
            assert tuya.sent == [("ld", "20", "OFF"), ("ld_2", "20", "OFF")]
            v = hub.scn.rules_view()[0]
            assert v["active_power"] == "off" and v["active_colour"] is None and v["colour_status"]["text"] == "uit gezet op 2 lampen"
            assert [x["power"] for x in v["rules"]] == ["on", "off"]
            assert any(e["t"] == "colour" and e["power"] == "off" and e["color"] is None for e in r.engine.log)
            tuya.sent.clear()
            assert hub.scn.apply_scene(bid, on)["ok"] and tuya.sent[1] == ("ld", "20", "ON"), "▶ doet hetzelfde"
        finally:
            await shutdown(hub, esp)
    asyncio.run(go())
