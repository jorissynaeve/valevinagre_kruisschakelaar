"""Kleur (RGB): een blok met een kleur en de lampen waar ze naartoe gaat."""
import json

import pytest

from kkaddon import schema
from kkaddon.engine import Engine
from kkaddon.model import MAX_COLOUR_TARGETS, Model, ModelError
from kkaddon.points import Points
from rig import KEY, Rig
from test_web import Env, run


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


def engine(targets, color="#00ff00"):
    m = Model()
    e = Engine(KEY, m, lambda raw: None, clock=lambda: 1000.0)
    e.points = Points(Lamps())
    e.tuya_view = e.points.tuya.status
    cid = m.add_colour("Voortuin")
    m.set_colour(cid, color=color, targets=targets)
    return e, m, cid


T1, T2, T3 = {"device": "ld", "dp": "24"}, {"device": "ld_2", "dp": "24"}, {"device": "kapot", "dp": "24"}


# ------------------------------------------------------------ het model

def test_a_new_colour_block_sets_nothing_and_has_a_name():
    m = Model()
    cid = m.add_colour()
    assert m.colours[cid] == {"name": "Kleur", "color": "#ffffff", "targets": []}
    assert m.add_colour() != cid, "een tweede krijgt een eigen id en naam"
    assert m.colours["kleur_2"]["name"] == "Kleur 2"


def test_the_model_checks_a_colour():
    m = Model()
    cid = m.add_colour("Voortuin")
    m.set_colour(cid, color="#FF8800")
    assert m.colours[cid]["color"] == "#ff8800", "kleine letters"
    for bad in ("rood", "#ff00", "ff8800", "#gg0000", "", None, 5):
        with pytest.raises(ModelError, match="#rrggbb"):
            m.set_colour(cid, color=bad)
    assert m.colours[cid]["color"] == "#ff8800", "een weigering laat het blok zoals het was"
    with pytest.raises(ModelError, match="onbekend veld"):
        m.set_colour(cid, apply=True)
    with pytest.raises(ModelError, match="onbekende"):
        m.set_colour("nope", color="#000000")


def test_the_model_checks_the_lamps_of_a_colour():
    m = Model()
    cid = m.add_colour()
    m.set_colour(cid, targets=[T1, {"device": "r:atelier:y:ld", "dp": "24"}])  # ook een lamp van een andere installatie
    for bad, word in (([{"device": "", "dp": "24"}], "toestel"), ([{"device": "ld", "dp": ""}], "toestel"), ([{"device": "ld", "dp": "abc"}], "datapunt"),
                      ([{"device": "r:atelier:g:hal", "dp": "24"}], "Tuya"), ([T1, T1], "staat er al"), (["ld"], "toestel en een datapunt"),
                      ([{"device": f"l{n}", "dp": "24"} for n in range(MAX_COLOUR_TARGETS + 1)], "maximaal"), ("ld", "maximaal")):
        with pytest.raises(ModelError, match=word):
            m.set_colour(cid, targets=bad)
    assert len(m.colours[cid]["targets"]) == 2


def test_colours_survive_an_export_and_an_import_and_a_removal_clears_the_page(tmp_path):
    m = Model(tmp_path / "network.json")
    cid = m.add_colour("Voortuin")
    m.set_colour(cid, color="#12ab34", targets=[T1, T2])
    other = Model()
    other.load_dict(json.loads(json.dumps(m.to_dict())))
    assert other.colours == m.colours
    assert Model(tmp_path / "network.json").colours == m.colours, "ook na een herstart"
    m.set_schema({"pages": [{"id": "voortuin", "name": "Voortuin"}], "blocks": {f"u:{cid}": {"page": "voortuin", "x": 10, "y": 20}}, "switches": {}, "names": {}})
    assert m.remove_colour(cid) and not m.colours and f"u:{cid}" not in m.schema["blocks"]
    assert not m.remove_colour(cid)
    assert "colours" not in m.to_dict(), "leeg: niet in het bestand"


# ------------------------------------------------------------ toepassen

def test_applying_sends_the_colour_to_every_lamp():
    e, m, cid = engine([T1, T2])
    out = e.colours.apply(cid)
    assert e.points.tuya.sent == [("ld", "24", "#00ff00"), ("ld_2", "24", "#00ff00")]
    assert out == {"ok": True, "sent": 2, "failed": [], "text": "#00ff00 gezet op 2 lampen"}
    assert e.colours.view(cid) == {"text": "#00ff00 gezet op 2 lampen", "ok": True}
    assert any(ev["t"] == "colour" and ev["what"] == "set" and ev["sent"] == 2 for ev in e.log)


def test_one_lamp_that_does_not_answer_does_not_stop_the_others():
    e, m, cid = engine([T3, T1, T2])
    out = e.colours.apply(cid)
    assert [t[0] for t in e.points.tuya.sent] == ["ld", "ld_2"], "de rest kreeg de kleur wel"
    assert not out["ok"] and out["sent"] == 2 and out["failed"] == [{"device": "kapot", "dp": "24", "why": "geen verbinding met het toestel"}]
    assert "2 van 3" in out["text"] and "geen verbinding" in out["text"] and not e.colours.view(cid)["ok"]
    assert any(ev["t"] == "colour" and ev["what"] == "failed" and ev["failed"] == 1 for ev in e.log)


def test_a_colour_without_lamps_or_with_nothing_to_send_with_says_so():
    e, m, cid = engine([])
    out = e.colours.apply(cid)
    assert not out["ok"] and "geen lampen" in out["text"] and e.points.tuya.sent == []
    e.points = None  # er is geen Tuya
    m.set_colour(cid, targets=[T1])
    assert "niet bereikbaar" in e.colours.apply(cid)["text"]
    with pytest.raises(ModelError, match="onbekende"):
        e.colours.apply("nope")


def test_the_state_of_a_removed_block_is_forgotten():
    e, m, cid = engine([T1])
    e.colours.apply(cid)
    m.remove_colour(cid)
    e.colours.view("anders")
    assert cid not in e.colours.state


def test_nothing_is_sent_when_the_add_on_starts_or_the_model_changes():
    e, m, cid = engine([T1, T2])
    m.set_colour(cid, color="#0000ff")
    m.set_colour(cid, name="Anders")
    e2 = Engine(KEY, m, lambda raw: None, clock=lambda: 1000.0)
    e2.points = Points(Lamps())
    assert e.points.tuya.sent == [] and e2.points.tuya.sent == [], "alleen op jouw bevel"


# ------------------------------------------------------------ het schema

def test_the_block_shows_the_colour_and_where_it_goes():
    e, m, cid = engine([T1, T2], "#336699")
    snap = e.snapshot()
    assert snap["colours"] == [{"id": cid, "name": "Voortuin", "color": "#336699", "targets": [T1, T2], "status": {"text": "nog niet toegepast", "ok": True}}]
    view = schema.view(m, snap)
    b = {x["key"]: x for x in view["blocks"]}[f"u:{cid}"]
    assert (b["kind"], b["color"], b["rows"], b["ports"]) == ("colour", "#336699", 2, [])
    assert b["labels"] == ["LD - WiFi · colour_data", "LD - WiFi 2 · colour_data"]
    assert schema._height(b) == schema.HEAD + 2 * schema.ROW + schema.FOOT


def test_a_colour_block_can_be_placed_on_a_page_and_is_laid_out_with_the_others():
    e, m, cid = engine([T1])
    m.set_schema({"pages": [{"id": "voortuin", "name": "Voortuin"}], "blocks": {}, "switches": {}, "names": {}})
    schema.place(m, e.snapshot(), f"u:{cid}", "voortuin", 40, 60)
    assert m.schema["blocks"][f"u:{cid}"] == {"page": "voortuin", "x": 40, "y": 60}
    schema.place(m, e.snapshot(), f"u:{cid}", None)
    assert f"u:{cid}" not in m.schema["blocks"]
    res = schema.convert(m, e.snapshot, [])  # de automatische indeling zet het blok ook op een pagina
    assert f"u:{cid}" in m.schema["blocks"] and res["placed"] >= 1


# ------------------------------------------------------------ de web-API

def test_the_api_creates_edits_applies_and_deletes_a_colour_block(tmp_path):
    async def go():
        env = Env(tmp_path)
        env.rig.engine.points = Points(Lamps())
        env.rig.engine.tuya_view = env.rig.engine.points.tuya.status
        env.rig.model.set_schema({"pages": [{"id": "voortuin", "name": "Voortuin"}], "blocks": {}, "switches": {}, "names": {}})
        c = await env.client()
        try:
            r = await c.post("/api/colours", json={"name": "Voortuin", "page": "voortuin", "x": 30, "y": 50})
            key = (await r.json())["key"]
            assert r.status == 200 and key == "u:voortuin" and env.rig.model.schema["blocks"][key] == {"page": "voortuin", "x": 30, "y": 50}
            r = await c.put("/api/colours/voortuin", json={"color": "#ff0000", "targets": [T1, T2]})
            assert r.status == 200 and "result" not in await r.json() and env.rig.engine.points.tuya.sent == [], "bewaren is niet toepassen"
            r = await c.put("/api/colours/voortuin", json={"color": "#0000ff", "apply": True})
            body = await r.json()
            assert r.status == 200 and body["result"]["ok"] and body["result"]["sent"] == 2
            assert env.rig.engine.points.tuya.sent == [("ld", "24", "#0000ff"), ("ld_2", "24", "#0000ff")]
            st = await (await c.get("/api/state")).json()
            assert st["colours"][0]["color"] == "#0000ff" and st["colours"][0]["status"]["ok"]
            assert any(b["key"] == key and b["kind"] == "colour" for b in st["schema"]["blocks"])
            r = await c.put("/api/colours/voortuin", json={"color": "rood"})
            assert r.status == 400 and "#rrggbb" in (await r.text())
            assert (await c.put("/api/colours/nope", json={"color": "#000000"})).status == 400
            assert (await c.delete("/api/colours/voortuin")).status == 200
            assert (await c.delete("/api/colours/voortuin")).status == 404
            assert key not in env.rig.model.schema["blocks"]
        finally:
            await c.close()
    run(go())
