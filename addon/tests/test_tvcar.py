"""De auto op de tv-pagina: lading, actieradius, laden (stand, vermogen, resterende tijd, limiet), de kabel en de meetwaarden."""
import json

import pytest

from kkaddon.model import ModelError
from kkaddon.tvhub import clean, defaults
from tests.test_tv import make

CAR = {"title": "Enyaq", "battery": "sensor.enyaq_battery", "range": "sensor.enyaq_range", "charging": "sensor.enyaq_charging", "plugged": "", "power": "sensor.enyaq_power",
       "power_unit": "", "remaining": "sensor.enyaq_remaining", "target": "number.enyaq_limit",
       "rows": [{"label": "Slot", "source": "lock.enyaq", "icon": "lock", "on_text": "Open", "off_text": "Dicht"}, {"label": "Km", "source": "sensor.enyaq_km", "icon": "gauge", "dec": 0}]}


def fill(hub, charging="charging", **extra):
    hub.ha.put("sensor.enyaq_battery", 68, unit_of_measurement="%")
    hub.ha.put("sensor.enyaq_range", 287, unit_of_measurement="km")
    hub.ha.put("sensor.enyaq_charging", charging)
    hub.ha.put("sensor.enyaq_power", 7.4, unit_of_measurement="kW")
    hub.ha.put("sensor.enyaq_remaining", 80, unit_of_measurement="min")
    hub.ha.put("number.enyaq_limit", 80)
    hub.ha.put("lock.enyaq", "locked")
    hub.ha.put("sensor.enyaq_km", 18420, unit_of_measurement="km")
    for k, v in extra.items():
        hub.ha.put(k, v)


def test_there_is_no_car_until_a_battery_or_range_is_chosen(tmp_path):
    _, hub = make(tmp_path)
    assert hub.data()["car"] is None
    assert defaults()["car"]["rows"] == []
    _, hub = make(tmp_path, car={**CAR, "battery": "", "range": ""})
    assert hub.data()["car"] is None


def test_a_charging_car_shows_power_time_and_limit(tmp_path):
    _, hub = make(tmp_path, car=CAR)
    fill(hub)
    car = hub.data()["car"]
    assert car["title"] == "Enyaq" and car["pct"] == 68 and car["range"] == {"value": 287, "unit": "km"}
    assert car["charging"] is True and car["status"] == "Laadt"
    assert car["power"] == {"value": 7.4, "unit": "kW"} and car["eta"] == "nog 1u 20" and car["target"] == 80
    assert car["rows"][0]["text"] == "Dicht" and car["rows"][1]["value"] == 18420


def test_a_car_that_is_not_charging_shows_neither_power_nor_time(tmp_path):
    _, hub = make(tmp_path, car=CAR)
    fill(hub, charging="ready_for_charging")
    car = hub.data()["car"]
    assert car["charging"] is False and car["status"] == "Aangesloten" and car["power"] is None and car["eta"] == ""
    fill(hub, charging="connect_cable")
    assert hub.data()["car"]["status"] == "Niet aangesloten"
    fill(hub, charging="iets_nieuws")
    assert hub.data()["car"]["status"] == "", "een stand die we niet kennen, geeft geen woord"


@pytest.mark.parametrize("state,attrs,expected", [("on", {}, True), ("off", {}, False), ("7.2", {"unit_of_measurement": "kW"}, True), ("0", {"unit_of_measurement": "kW"}, False),
                                                  ("unavailable", {}, False), ("charging", {}, True)])
def test_charging_follows_a_state_a_switch_or_a_power(tmp_path, state, attrs, expected):
    _, hub = make(tmp_path, car=CAR)
    fill(hub)
    hub.ha.put("sensor.enyaq_charging", state, **attrs)
    assert hub.data()["car"]["charging"] is expected


def test_the_cable_can_come_from_its_own_source(tmp_path):
    _, hub = make(tmp_path, car={**CAR, "plugged": "binary_sensor.enyaq_plug"})
    fill(hub, charging="not_ready_for_charging", **{"binary_sensor.enyaq_plug": "on"})
    assert hub.data()["car"]["status"] == "Aangesloten", "de eigen bron gaat voor de stand van het laden"
    hub.ha.put("binary_sensor.enyaq_plug", "off")
    assert hub.data()["car"]["status"] == "Niet aangesloten"
    hub.ha.put("binary_sensor.enyaq_plug", "unavailable")
    assert hub.data()["car"]["status"] == "Niet aangesloten", "onbekend valt terug op de stand van het laden"


@pytest.mark.parametrize("value,unit,eta", [(45, "min", "nog 45 min"), (1.5, "h", "nog 1u 30"), (3600, "s", "nog 1u 00"), (90, "", "nog 1u 30"), (0, "min", ""), (9999, "h", "")])
def test_remaining_time_is_read_in_minutes_hours_or_seconds(tmp_path, value, unit, eta):
    _, hub = make(tmp_path, car=CAR)
    fill(hub)
    hub.ha.put("sensor.enyaq_remaining", value, **({"unit_of_measurement": unit} if unit else {}))
    assert hub.data()["car"]["eta"] == eta


def test_power_in_watts_becomes_kilowatts_and_unknowns_are_not_zero(tmp_path):
    _, hub = make(tmp_path, car=CAR)
    fill(hub)
    hub.ha.put("sensor.enyaq_power", 7400, unit_of_measurement="W")
    assert hub.data()["car"]["power"] == {"value": 7.4, "unit": "kW"}
    hub.ha.put("sensor.enyaq_battery", "unavailable")
    hub.ha.put("sensor.enyaq_range", "unknown")
    hub.ha.put("number.enyaq_limit", 140)
    car = hub.data()["car"]
    assert car["pct"] is None and car["range"]["value"] is None and car["target"] is None, "onbekend is geen nul, een limiet boven 100 telt niet"
    hub.ha.put("sensor.enyaq_battery", 130)
    assert hub.data()["car"]["pct"] == 100


def test_the_car_config_is_checked_and_kept_without_the_secret(tmp_path):
    with pytest.raises(ModelError):
        clean({"car": {"battery": "geen entiteit"}}, "t" * 16)
    with pytest.raises(ModelError):
        clean({"car": {"battery": "sensor.x", "power_unit": "MW"}}, "t" * 16)
    with pytest.raises(ModelError):
        clean({"car": {"battery": "sensor.x", "rows": [{"source": "sensor.x"}] * 4}}, "t" * 16)
    c = clean({"car": CAR}, "t" * 16)["car"]
    assert c["battery"] == "sensor.enyaq_battery" and len(c["rows"]) == 2
    assert clean({}, "t" * 16)["car"] == defaults()["car"], "een bestand van een oudere versie heeft geen auto"
    _, hub = make(tmp_path, car=CAR)
    fill(hub, **{"sensor.prive": 1})
    text = json.dumps(hub.data())
    assert hub.cfg["token"] not in text and "sensor.prive" not in text and "sensor.enyaq" not in text


def test_device_trackers_are_offered_as_sources(tmp_path):
    _, hub = make(tmp_path)
    hub.ha.put("device_tracker.enyaq", "home", friendly_name="Enyaq")
    assert ["device_tracker.enyaq", "Enyaq", "", "home"] in hub.sources([])["ha"]
