"""Tuya-toestellen rechtstreeks over het LAN, als entiteiten in HA via MQTT-discovery. Zonder HACS, LocalTuya of cloud.

De toestellen staan in /data/tuya.json en niet in het model: de local keys horen niet in network.json, want die gaat mee in
de export. Het bestand valt wel onder de HA-back-up. De status voor de pagina bevat nooit een sleutel.

Een entiteit bestaat pas als het toestel het datapunt meldt: wat in het datamodel staat maar nooit komt, heeft geen nut.
Schrijven kan alleen op een datapunt dat in het datamodel beschrijfbaar is. Zonder datamodel blijft alles alleen-lezen.
"""
from __future__ import annotations

import asyncio
import colorsys
import json
import logging
import os
import re
import time
from pathlib import Path

from . import discovery as d
from .engine import Engine
from .model import ModelError
from .tuya import CRYPTO, TuyaClient, ask, listen
from .tuyacloud import REGIONS, TuyaCloud

log = logging.getLogger("kk.tuya")

MAX_DEVICES = 64
SET_RE = re.compile(rf"^{d.PREFIX}/tuya/([^/]+)/(\d+)/set$")
ID_RE = re.compile(r"^[A-Za-z0-9]{10,40}$")
HOST_RE = re.compile(r"^[A-Za-z0-9.\-]{1,253}$")
VERSIONS = ("auto", "3.3", "3.4", "3.5")
UNITS = {"kW·h": "kWh", "℃": "°C"}
DEVICE_CLASS = {"V": "voltage", "A": "current", "kW": "power", "W": "power", "kWh": "energy", "°C": "temperature"}


def _dp(code, access, kind, name=None, unit="", scale=0, lo=None, hi=None, options=None, hide=False, diag=False) -> dict:
    return {"code": code, "access": access, "type": kind, "name": name or code, "unit": unit, "scale": scale, "min": lo, "max": hi, "options": options or [], "hide": hide, "diag": diag}


# Uit "Query Things Data Model" van product zk1jkjhxqkfaaalp. De stroom staat op 115: deze lader meldt Max32A; de andere Set-punten verbergen we.
FEYREE = {
    "3": _dp("work_state", "ro", "enum", "Werkstand"),
    "10": _dp("fault", "ro", "bitmap", "Foutcode", diag=True),
    "11": _dp("alarm_set_1", "rw", "raw", hide=True),
    "12": _dp("alarm_set_2", "rw", "raw", hide=True),
    "14": _dp("work_mode", "rw", "enum", "Laadmodus", options=["charge_now", "charge_pct", "charge_energy", "charge_schedule"]),
    "15": _dp("balance_energy", "ro", "value", "Beschikbare stroom", "A", 1),
    "16": _dp("clear_energy", "rw", "bool", hide=True),
    "18": _dp("switch", "rw", "bool", "Aan"),
    "23": _dp("system_version", "ro", "string", "Systeemversie", diag=True),
    "25": _dp("charge_energy_once", "ro", "value", "Energie laatste beurt", "kWh", 2),
    "27": _dp("online_state", "rw", "enum", hide=True),
    "101": _dp("DeviceState", "ro", "enum", "Status"),
    "102": _dp("A_Voltage", "ro", "value", "Spanning L1", "V", 1),
    "103": _dp("B_Voltage", "ro", "value", "Spanning L2", "V", 1),
    "104": _dp("C_Voltage", "ro", "value", "Spanning L3", "V", 1),
    "105": _dp("A_Current", "ro", "value", "Stroom L1", "A", 1),
    "106": _dp("B_Current", "ro", "value", "Stroom L2", "A", 1),
    "107": _dp("C_Current", "ro", "value", "Stroom L3", "A", 1),
    "108": _dp("PhaseFlag", "ro", "enum", "Fasen", diag=True),
    "109": _dp("DeviceKw", "ro", "value", "Vermogen", "kW", 1),
    "110": _dp("DeviceTemp", "ro", "value", "Temperatuur", "°C", 1, diag=True),
    "111": _dp("month", "rw", "value", hide=True),
    "112": _dp("DeviceKwh", "ro", "value", "Energie totaal", "kWh", 1),
    "113": _dp("DeviceMaxSetA", "ro", "enum", "Maximale stroom", diag=True),
    "114": _dp("Set16A", "rw", "value", hide=True),
    "115": _dp("Set32A", "rw", "value", "Laadstroom", "A", 0, 8, 32),
    "116": _dp("Set40A", "rw", "value", hide=True),
    "117": _dp("Set50A", "rw", "value", hide=True),
    "118": _dp("SetDelayTime", "rw", "value", "Uitgestelde start", "h", 0, 0, 15),
    "119": _dp("SetDefineTime", "rw", "value", "Ingestelde duur", "h", 0, 0, 15),
    "120": _dp("Ctime", "ro", "string", "Laadtijd"),
    "121": _dp("logupdown", "rw", "enum", hide=True),
    "122": _dp("service", "ro", "string", hide=True),
    "123": _dp("RFID", "rw", "bool", "RFID verplicht"),
    "124": _dp("ChargingOperation", "rw", "enum", "Laden", options=["OpenCharging", "CloseCharging", "WaitOperation"]),
    "125": _dp("hw_version", "ro", "string", "Hardwareversie", diag=True),
    "126": _dp("sw_version", "ro", "string", "Softwareversie", diag=True),
    **{str(n): _dp(f"log_content{n - 126}", "ro", "string", hide=True) for n in range(127, 133)},
}
# Ingebouwde datamodellen met nette namen, per product-id. De cloud meldt het product-id bij het ophalen; dan wint dit van het
# ruwe datamodel, want het weet ook wat verborgen moet en welke grenzen echt gelden.
FEYREE_PID = "zk1jkjhxqkfaaalp"
PRODUCTS = {FEYREE_PID: ("Feyree EV-lader", FEYREE)}
OLD_PROFILES = {"feyree": FEYREE_PID}  # tot 0.10.5 koos je dit zelf
CLOUD_ID_RE = re.compile(r"^[A-Za-z0-9]{10,64}$")
FOUND_MAX = 256
FOUND_KEEP = 30 * 86400  # s: wat zo lang niet meer gemeld is, vergeten we
FOUND_SAVE = 3600  # s: "laatst gezien" hoeft niet bij elke broadcast naar schijf
LIVE = 120  # s: zo recent gemeld telt als nu op het netwerk
ASK_EVERY = 60  # s: zolang een toestel geen IP heeft of onbereikbaar is, vragen we op UDP 7000 wie er is


def parse_model(text: str) -> dict:
    """Het antwoord van "Query Things Data Model" (met of zonder de omhulling) -> datapunten."""
    try:
        j = json.loads(text)
        if isinstance(j.get("result"), dict):
            j = j["result"]
        if isinstance(j.get("model"), str):
            j = json.loads(j["model"])
        props = [p for s in j["services"] for p in s["properties"]]
        out = {}
        for p in props:
            spec = p["typeSpec"]
            kind = spec["type"]
            out[str(p["abilityId"])] = _dp(p["code"], "ro" if p.get("accessMode") == "ro" else "rw", kind, p["code"], UNITS.get(spec.get("unit"), spec.get("unit") or ""),
                                           int(spec.get("scale") or 0), spec.get("min"), spec.get("max"), spec.get("range") or [], hide=kind in ("raw", "bitmap"))
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        raise ModelError(f"dit is geen Tuya-datamodel: {e}")
    if not out:
        raise ModelError("het datamodel bevat geen datapunten")
    return out


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:24] or "toestel"


# ------------------------------------------------------------ kleur van een lamp
# `colour_data` (en `colour_data_v2`) is geen RGB maar HSV als hex-tekst. Twee vormen, te herkennen aan de lengte:
#   12 tekens  HHHH SSSS VVVV        H 0-360, S en V 0-1000  (v2, en ook veel lampen die het datapunt nog `colour_data` noemen)
#   14 tekens  RRGGBB HHHH SS VV     H 0-360, S en V 0-255   (de oude vorm; de RGB vooraan is de kleur op volle helderheid)
# Wit is dus geen kleur maar een andere `work_mode`: `colour_data` blijft staan terwijl de lamp wit brandt.
COLOUR_CODES = ("colour_data", "colour_data_v2")
COLOUR_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")


def is_colour(de: dict | None) -> bool:
    return bool(de) and de.get("type") == "string" and de.get("code") in COLOUR_CODES


def _hsv(raw) -> tuple[float, float, float] | None:
    """(h, s, v) elk 0..1, of None als dit geen herkenbare kleurwaarde is."""
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9a-fA-F]+", raw):
        return None
    if len(raw) == 12:
        h, s, v = int(raw[0:4], 16) / 360, int(raw[4:8], 16) / 1000, int(raw[8:12], 16) / 1000
    elif len(raw) == 14:
        h, s, v = int(raw[6:10], 16) / 360, int(raw[10:12], 16) / 255, int(raw[12:14], 16) / 255
    else:
        return None
    return min(h, 1.0), min(s, 1.0), min(v, 1.0)


def colour_to_hex(raw) -> str | None:
    """`colour_data` -> "#rrggbb" zoals de lamp hem toont, of None."""
    hsv = _hsv(raw)
    if not hsv:
        return None
    return "#%02x%02x%02x" % tuple(round(c * 255) for c in colorsys.hsv_to_rgb(*hsv))


def hex_to_colour(rgb: str, like) -> str:
    """"#rrggbb" -> `colour_data` in dezelfde vorm als wat de lamp nu meldt (`like`); zonder bekende vorm de 12-tekenvorm."""
    r, g, b = (int(rgb.lstrip("#")[i:i + 2], 16) / 255 for i in (0, 2, 4))
    h, s, v = colorsys.rgb_to_hsv(r, g, b)
    if isinstance(like, str) and len(like) == 14:
        full = "".join(f"{round(c * 255):02x}" for c in colorsys.hsv_to_rgb(h, s, 1.0))
        return f"{full}{round(h * 360):04x}{round(s * 255):02x}{round(v * 255):02x}"
    return f"{round(h * 360):04x}{round(s * 1000):04x}{round(v * 1000):04x}"


class TuyaHub:
    def __init__(self, data_dir: Path, engine: Engine) -> None:
        self.path = Path(data_dir) / "tuya.json"
        self.engine = engine
        self.changed = None  # de MQTT-brug: er is iets nieuws om te publiceren
        self.devices: dict[str, dict] = {}
        self.cloud: dict = {"id": "", "secret": "", "region": "eu"}
        self.cloud_base: str | None = None  # alleen voor tests
        self.found: dict[str, dict] = {}  # device-id -> {"ip", "version", "seen"}, uit de broadcasts, bewaard over herstarts
        self._found_saved: dict[str, float] = {}
        self._udp: dict = {}  # poort -> transport
        self._odd: set[str] = set()  # bronnen met onleesbare pakketten, één keer gelogd
        self.clients: dict[str, TuyaClient] = {}
        self.values: dict[str, dict] = {}
        self.tasks: dict[str, asyncio.Task] = {}
        self._load()
        engine.tuya_view = self.status

    # ------------------------------------------------------------ opslag

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            self.devices = {k: v for k, v in raw.get("devices", {}).items() if isinstance(v, dict)}
            if isinstance(raw.get("cloud"), dict):
                self.cloud.update({k: str(raw["cloud"].get(k) or "") for k in ("id", "secret", "region")})
            for dev in self.devices.values():
                old = dev.pop("profile", "")
                if old in OLD_PROFILES and not dev.get("product"):
                    dev["product"] = OLD_PROFILES[old]
            now = time.time()
            for k, v in (raw.get("found") or {}).items():
                if isinstance(v, dict) and ID_RE.match(k) and HOST_RE.match(str(v.get("ip") or "")) and isinstance(v.get("seen"), (int, float)) and now - v["seen"] < FOUND_KEEP:
                    self.found[k] = {"ip": v["ip"], "version": v.get("version") if v.get("version") in VERSIONS else "", "seen": v["seen"]}
                    self._found_saved[k] = v["seen"]
        except FileNotFoundError:
            pass
        except (ValueError, OSError, AttributeError) as e:
            log.error("%s niet leesbaar: %s", self.path, e)

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"devices": self.devices, "cloud": self.cloud, "found": self.found}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)

    # ------------------------------------------------------------ toestellen

    def _check(self, dev: dict) -> None:
        if not dev.get("name"):
            raise ModelError("geef het toestel een naam")
        # een nieuw blok is nog leeg: wat ingevuld is moet kloppen, verbinden doet het pas als alles er is
        if dev.get("device_id") and not ID_RE.match(dev["device_id"]):
            raise ModelError("ongeldig device-id")
        if dev.get("host") and not HOST_RE.match(dev["host"]):
            raise ModelError("ongeldig adres: geef het IP zonder https://")
        try:
            ok = not dev.get("key") or len(dev["key"].encode("latin1")) == 16
        except UnicodeEncodeError:
            ok = False
        if not ok:
            raise ModelError("een local key is precies 16 tekens")
        if dev.get("version") not in VERSIONS:
            raise ModelError("versie moet auto, 3.3, 3.4 of 3.5 zijn")

    def _fields(self, dev: dict, b: dict) -> dict:
        new = dict(dev)
        for k in ("name", "device_id", "host", "version"):
            if k in b:
                new[k] = str(b[k] or "").strip()
        if new.get("device_id") != dev.get("device_id"):
            new["product"] = ""  # een ander toestel: wat de cloud over het vorige zei, geldt niet meer
        known = self.found.get(new.get("device_id") or "")
        if known and not new.get("host"):  # al eens gemeld: niet wachten op de volgende broadcast
            new["host"] = known["ip"]
            if new.get("version") == "auto" and known["version"]:
                new["version"] = known["version"]
        if b.get("key"):  # leeg bij bewerken: de sleutel blijft
            new["key"] = str(b["key"])
        if b.get("model"):
            new["defs"] = parse_model(str(b["model"]))
            new["product"] = ""  # wat je net plakte, wint
        return new

    def _unique(self, did: str, dev: dict) -> None:
        if dev.get("device_id") and any(k != did and x.get("device_id") == dev["device_id"] for k, x in self.devices.items()):
            raise ModelError("dit toestel staat er al")

    def add(self, b: dict) -> str:
        if len(self.devices) >= MAX_DEVICES:
            raise ModelError(f"maximaal {MAX_DEVICES} toestellen")
        dev = self._fields({"name": "Tuya", "device_id": "", "host": "", "key": "", "version": "auto", "product": "", "defs": {}}, b)
        self._check(dev)
        self._unique("", dev)
        base = did = _slug(dev["name"])
        n = 2
        while did in self.devices:
            did, n = f"{base}_{n}", n + 1
        self.devices[did] = dev
        self._save()
        self._start(did)
        self._poke()
        return did

    def update(self, did: str, b: dict) -> None:
        if did not in self.devices:
            raise ModelError("onbekend toestel")
        dev = self._fields(self.devices[did], b)
        self._check(dev)
        self._unique(did, dev)
        self._apply(did, dev)

    def _apply(self, did: str, dev: dict) -> None:
        reconnect = any(dev.get(k) != self.devices[did].get(k) for k in ("device_id", "host", "version", "key"))
        self.devices[did] = dev
        self._save()
        if dev.get("device_id") and not dev.get("host"):
            self.ask()  # niet wachten tot het toestel zich uit zichzelf meldt
        if reconnect:
            self._stop(did)
            self.values.pop(did, None)
            self._start(did)
        self._poke()

    # ------------------------------------------------------------ eenmalig uit de cloud

    def set_cloud(self, b: dict) -> None:
        new = dict(self.cloud)
        for k in ("id", "region"):
            if k in b:
                new[k] = str(b[k] or "").strip()
        if b.get("secret"):  # leeg bij bewerken: het geheim blijft
            new["secret"] = str(b["secret"]).strip()
        if new["id"] and not CLOUD_ID_RE.match(new["id"]):
            raise ModelError("ongeldige Access ID")
        if new["secret"] and not CLOUD_ID_RE.match(new["secret"]):
            raise ModelError("ongeldig Access Secret")
        if new["region"] not in REGIONS:
            raise ModelError("onbekend datacenter")
        self.cloud = new
        self._save()
        self._poke()

    def cloud_ready(self) -> bool:
        return bool(self.cloud["id"] and self.cloud["secret"])

    async def fetch(self, did: str) -> None:
        """Local key, product en datamodel uit de cloud. Het IP niet: de cloud kent alleen het publieke adres."""
        if did not in self.devices:
            raise ModelError("onbekend toestel")
        dev = dict(self.devices[did])
        if not dev.get("device_id"):
            raise ModelError("vul eerst het device-id in")
        if not self.cloud_ready():
            raise ModelError("vul eerst de Access ID en het Access Secret van je Tuya-cloudproject in")
        info, model = await TuyaCloud(self.cloud["id"], self.cloud["secret"], self.cloud["region"], self.cloud_base).device(dev["device_id"])
        if did not in self.devices:
            return  # intussen verwijderd
        dev = dict(self.devices[did])
        if info.get("local_key"):
            dev["key"] = str(info["local_key"])
        dev["product"] = str(info.get("product_id") or "")
        if model:
            dev["defs"] = parse_model(model)
        name = info.get("custom_name") or info.get("name")  # custom_name is de naam uit de app, name die van het product
        if dev.get("name") in ("", "Tuya") and name:
            dev["name"] = str(name)[:60]
        self._check(dev)
        self._apply(did, dev)

    def remove(self, did: str) -> bool:
        if did not in self.devices:
            return False
        self._stop(did)
        del self.devices[did]
        self.values.pop(did, None)
        self._save()
        m = self.engine.model
        m.set_schema({**m.schema, "blocks": {k: v for k, v in m.schema["blocks"].items() if k != f"y:{did}"}})
        self._poke()
        return True

    # ------------------------------------------------------------ verbindingen

    def start(self) -> None:
        for did in self.devices:
            self._start(did)
        if CRYPTO:
            self.tasks["_listen"] = asyncio.get_running_loop().create_task(self._listen())

    async def _listen(self) -> None:
        self._udp = await listen(self.on_broadcast, on_other=self._on_other)
        self._poke()
        while True:
            if any(dev.get("device_id") and not (dev.get("host") and self._online(did)) for did, dev in self.devices.items()) or not self.found:
                self.ask()
            await asyncio.sleep(ASK_EVERY)

    def ask(self) -> None:
        t = self._udp.get(7000) or next(iter(self._udp.values()), None)
        if t:
            ask(t)

    def _on_other(self, port: int, src: str, size: int) -> None:
        if port != 7000 and src not in self._odd and len(self._odd) < 32:  # op 7000 ook de vragen van apps (en van onszelf)
            self._odd.add(src)
            log.info("onleesbaar Tuya-pakket op UDP %d van %s (%d bytes)", port, src, size)

    # ------------------------------------------------------------ zoeken op het LAN

    def on_broadcast(self, found: dict, src: str) -> None:
        """Een toestel meldt zich. Een leeg IP vullen we in; een ander IP alleen als we het toestel niet bereiken (DHCP)."""
        tid = found["id"]
        if not ID_RE.match(tid):
            return
        if tid not in self.found:
            log.info("Tuya-toestel %s gehoord op %s (protocol %s)", tid, found["ip"], found["version"] or "?")
        ip = found["ip"] if HOST_RE.match(found["ip"]) else src
        version = found["version"] if found["version"] in VERSIONS else ""
        now = time.time()
        old = self.found.get(tid)
        new = not old or old["ip"] != ip or old["version"] != version
        was_live = bool(old) and now - old["seen"] < LIVE
        self.found[tid] = {"ip": ip, "version": version, "seen": now}
        if len(self.found) > FOUND_MAX:
            del self.found[min(self.found, key=lambda k: self.found[k]["seen"])]
        if new or now - self._found_saved.get(tid, 0) > FOUND_SAVE:
            self._found_saved[tid] = now
            self._save()
        for did, dev in self.devices.items():
            if dev.get("device_id") != tid or dev.get("host") == ip or (dev.get("host") and self._online(did)):
                continue
            log.info("%s gevonden op %s", dev["name"], ip)
            upd = {**dev, "host": ip}
            if dev.get("version") == "auto" and self.found[tid]["version"]:
                upd["version"] = self.found[tid]["version"]
            self._apply(did, upd)
            return
        if new or not was_live:
            self._poke()

    def _shown_found(self, tid: str) -> dict | None:
        f = self.found.get(tid)
        return f and {"id": tid, "ip": f["ip"], "version": f["version"], "seen": int(f["seen"]), "live": time.time() - f["seen"] < LIVE}

    def _unclaimed(self) -> list[dict]:
        used = {dev.get("device_id") for dev in self.devices.values()}
        return [self._shown_found(k) for k, v in sorted(self.found.items(), key=lambda x: x[1]["ip"]) if k not in used]

    def _start(self, did: str) -> None:
        dev = self.devices[did]
        if not self._complete(dev):
            return
        c = TuyaClient(dev["device_id"], dev["key"], dev["host"], dev.get("version", "auto"),
                       on_dps=lambda dps, i=did: self._on_dps(i, dps), on_link=lambda _up: self._poke(), on_version=lambda v, i=did: self._on_version(i, v))
        self.clients[did] = c
        self.tasks[did] = asyncio.get_running_loop().create_task(c.run())

    @staticmethod
    def _complete(dev: dict) -> bool:
        return bool(dev.get("device_id") and dev.get("host") and dev.get("key"))

    def _stop(self, did: str) -> None:
        t = self.tasks.pop(did, None)
        if t:
            t.cancel()
        self.clients.pop(did, None)

    def close(self) -> None:
        for did in list(self.tasks):
            self._stop(did)
        for t in self._udp.values():
            t.close()
        self._udp = {}

    def _on_version(self, did: str, version: str) -> None:
        if did in self.devices:
            self.devices[did]["version"] = version  # voortaan niet meer zoeken
            self._save()

    def _on_dps(self, did: str, dps: dict) -> None:
        vals = self.values.setdefault(did, {})
        fresh = {str(k): v for k, v in dps.items()}
        if any(k not in vals or vals[k] != v for k, v in fresh.items()):
            vals.update(fresh)
            self._poke()

    def _poke(self) -> None:
        if self.changed:
            self.changed()
        self.engine._emit("tuya", log=False)

    def _defs(self, did: str) -> dict:
        dev = self.devices[did]
        return PRODUCTS[dev["product"]][1] if dev.get("product") in PRODUCTS else dev.get("defs") or {}

    def _online(self, did: str) -> bool:
        c = self.clients.get(did)
        return bool(c and c.connected)

    def is_online(self, did: str) -> bool:
        return did in self.devices and self._online(did)

    def read(self, did: str) -> dict | None:
        """De gemelde waarden per datapunt, met de schaal toegepast (zoals in de zijbalk). Voor de kaarten van een NSPanel."""
        if did not in self.devices:
            return None
        defs = self._defs(did)
        return {dp: self._shown(defs.get(dp) or {}, v) for dp, v in self.values.get(did, {}).items()}

    # ------------------------------------------------------------ voor de pagina: nooit de sleutel

    def status(self) -> list[dict]:
        out = []
        for did, dev in self.devices.items():
            c = self.clients.get(did)
            defs = self._defs(did)
            points = []
            for dp, v in sorted(self.values.get(did, {}).items(), key=lambda x: int(x[0]) if x[0].isdigit() else 0):
                de = defs.get(dp) or {}
                scale = de.get("scale") or 0
                # instelbaar is alleen wat `convert` ook echt toelaat: raw of een getal zonder grenzen niet
                rw = de.get("access") == "rw" and not de.get("hide") and (de.get("type") == "bool" or (de.get("type") == "enum" and bool(de.get("options"))) or (de.get("type") == "value" and de.get("min") is not None and de.get("max") is not None))
                points.append({"dp": dp, "code": de.get("code") or "", "name": de.get("name") or f"Datapunt {dp}", "value": self._shown(de, v), "unit": de.get("unit", ""), "rw": rw, "hide": bool(de.get("hide")) or de.get("type") == "raw", "diag": bool(de.get("diag")),
                               "type": de.get("type") or "", "options": de.get("options") or [],
                               # een lamp: de kleur als #rrggbb, en of je hem kunt instellen. `rw` blijft uit: het datapunt is geen 0/1 of getal voor een poort
                               "colour": colour_to_hex(v) if is_colour(de) else None, "colour_rw": is_colour(de) and de.get("access") == "rw" and not de.get("hide"),
                               "min": de["min"] / 10 ** scale if rw and de.get("min") is not None else None, "max": de["max"] / 10 ** scale if rw and de.get("max") is not None else None, "step": 1 / 10 ** scale})
            out.append({"id": did, "name": dev["name"], "device_id": dev.get("device_id", ""), "host": dev.get("host", ""), "version": c.version if c else dev.get("version"),
                        "product": PRODUCTS[dev["product"]][0] if dev.get("product") in PRODUCTS else "", "has_key": bool(dev.get("key")), "configured": self._complete(dev),
                        "has_model": bool(dev.get("defs")) or dev.get("product") in PRODUCTS, "online": self._online(did), "error": c.last_error if c else "",
                        "points": points, "available": CRYPTO, "cloud": {"id": self.cloud["id"], "region": self.cloud["region"], "has_secret": bool(self.cloud["secret"])},
                        "found": self._shown_found(dev.get("device_id") or ""), "listening": sorted(self._udp), "heard": len(self.found), "unclaimed": self._unclaimed()})
        return out

    @staticmethod
    def _shown(de: dict, v):
        if de.get("type") == "value" and isinstance(v, (int, float)) and not isinstance(v, bool):
            return v / 10 ** de["scale"] if de.get("scale") else v
        return v

    # ------------------------------------------------------------ MQTT

    @staticmethod
    def t_online(did: str) -> str:
        return f"{d.PREFIX}/tuya/{did}/online"

    @staticmethod
    def t_state(did: str, dp: str) -> str:
        return f"{d.PREFIX}/tuya/{did}/{dp}/state"

    @property
    def filters(self) -> list[str]:
        return [f"{d.PREFIX}/tuya/+/+/set"]

    def _config(self, did: str, dp: str, v, de: dict) -> tuple[str, dict] | None:
        """(domein, specifieke velden) voor een datapunt, of None als het geen entiteit wordt."""
        if de.get("hide") or (de.get("type") == "raw"):
            return None
        rw = de.get("access") == "rw"
        kind = de.get("type") or ("bool" if isinstance(v, bool) else "value" if isinstance(v, (int, float)) else "string")
        out: dict = {}
        scale = de.get("scale") or 0
        if kind == "bool":
            domain = "switch" if rw else "binary_sensor"
            out.update(payload_on="ON", payload_off="OFF")
        elif rw and kind == "enum" and de.get("options"):
            domain = "select"
            out["options"] = de["options"]
        elif rw and kind == "value" and de.get("min") is not None and de.get("max") is not None:
            domain = "number"
            out.update(min=de["min"] / 10 ** scale, max=de["max"] / 10 ** scale, step=1 / 10 ** scale, mode="box")
        elif kind == "value":
            domain = "sensor"
        else:
            domain = "sensor"
        if rw and domain in ("switch", "select", "number"):
            out["command_topic"] = f"{d.PREFIX}/tuya/{did}/{dp}/set"
        unit = de.get("unit")
        if unit:
            out["unit_of_measurement"] = unit
        if domain == "sensor" and kind == "value":
            cls = DEVICE_CLASS.get(unit)
            if cls:
                out["device_class"] = cls
            if cls == "energy":
                out["state_class"] = "total_increasing"
            elif unit:
                out["state_class"] = "measurement"
        elif domain == "number" and DEVICE_CLASS.get(unit):
            out["device_class"] = DEVICE_CLASS[unit]
        if de.get("diag"):
            out["entity_category"] = "diagnostic"
        return domain, out

    def discovery(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for did, dev in self.devices.items():
            device = {"identifiers": [f"kk_tuya_{did}"], "name": dev["name"], "manufacturer": "Tuya", "model": PRODUCTS[dev["product"]][0] if dev.get("product") in PRODUCTS else "Tuya (Huisconfig)"}
            defs = self._defs(did)
            for dp, v in self.values.get(did, {}).items():
                de = defs.get(dp) or {}
                made = self._config(did, dp, v, de)
                if not made:
                    continue
                domain, extra = made
                oid = f"kk_tuya_{did}_{dp}"
                out[f"{d.DISCOVERY}/{domain}/{oid}/config"] = {
                    "device": device, "has_entity_name": True, "name": de.get("name") or f"Datapunt {dp}", "unique_id": oid, "default_entity_id": f"{domain}.{oid}",
                    "state_topic": self.t_state(did, dp), "availability_mode": "all", "availability": [{"topic": d.BRIDGE_STATUS}, {"topic": self.t_online(did)}], **extra}
        return out

    def states(self) -> dict[str, tuple[str, bool]]:
        out: dict[str, tuple[str, bool]] = {}
        for did in self.devices:
            out[self.t_online(did)] = ("online" if self._online(did) else "offline", True)
            defs = self._defs(did)
            for dp, v in self.values.get(did, {}).items():
                de = defs.get(dp) or {}
                shown = self._shown(de, v)
                text = ("ON" if shown else "OFF") if isinstance(shown, bool) else str(shown)
                out[self.t_state(did, dp)] = (text, True)
        return out

    def command(self, topic: str, payload: str) -> bool:
        m = SET_RE.match(topic)
        if not m:
            return False
        try:
            self.set(*m.groups(), payload)
        except ModelError as e:
            log.warning("%s datapunt %s: %s", m.group(1), m.group(2), e)
        return True

    def set(self, did: str, dp: str, payload: str) -> None:
        """Eén opdracht, uit HA of uit de zijbalk. De stand verandert pas als het toestel hem meldt."""
        if did not in self.devices:
            raise ModelError("onbekend toestel")
        defs = self._defs(did)
        if is_colour(defs.get(dp)):
            dps = self._colour_dps(did, dp, defs, payload)
        else:
            value = self.convert(defs.get(dp), payload)
            if value is None:
                raise ModelError(f"opdracht {payload!r} is niet toegestaan")
            dps = {dp: value}
        c = self.clients.get(did)
        if not c or not c.set_dps(dps):
            raise ModelError("niet verstuurd: geen verbinding met het toestel")

    def _colour_dps(self, did: str, dp: str, defs: dict, payload: str) -> dict:
        """"#rrggbb" -> `colour_data`, en de lamp in kleurmodus: in `white` doet hij er anders niets mee."""
        de = defs[dp]
        m = COLOUR_RE.match(payload.strip())
        if de.get("access") != "rw" or de.get("hide") or not m:
            raise ModelError(f"opdracht {payload!r} is niet toegestaan: een kleur is #rrggbb, op een beschrijfbaar kleurpunt")
        out = {dp: hex_to_colour(m[1], self.values.get(did, {}).get(dp))}
        mode = next((k for k, x in defs.items() if x.get("code") == "work_mode" and x.get("access") == "rw" and "colour" in (x.get("options") or [])), None)
        if mode:
            out[mode] = "colour"
        return out

    @staticmethod
    def convert(de: dict | None, payload: str):
        """HA-waarde -> waarde voor het toestel, of None als het niet mag. Alleen wat het datamodel beschrijfbaar noemt."""
        if not de or de.get("access") != "rw" or de.get("hide"):
            return None
        kind = de.get("type")
        if kind == "bool":
            return {"ON": True, "OFF": False}.get(payload.upper())
        if kind == "enum":
            return payload if payload in de.get("options", []) else None
        if kind == "value":
            try:
                raw = round(float(payload) * 10 ** (de.get("scale") or 0))
            except (ValueError, OverflowError):
                return None
            if de.get("min") is None or de.get("max") is None or not de["min"] <= raw <= de["max"]:
                return None
            return raw
        return None
