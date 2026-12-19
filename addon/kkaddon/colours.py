"""Kleur voor Tuya-lampen, als onderdeel van het blok Scènes (scenerules.py kiest, scenehub.py voert uit).

Een lamp is een Tuya-toestel met een kleurdatapunt (`colour_data`, zie tuyahub.py): hier of bij een andere installatie, net als bij
*Tuya instellen*. Dit bestand is alleen het controleren en het versturen; wanneer een kleur gaat staat in scenehub.py:

  * een kleur gaat naar de lampen als jij hem kiest (kleurkiezer in de zijbalk) of als de regels van het blok een andere kleur kiezen;
  * nooit bij het opstarten, bij een wijziging van het blok of als een ingang weer bekend wordt: de eerste stand wordt alleen onthouden;
  * een lamp die niet reageert houdt de rest niet tegen;
  * de lamp gaat daarbij in kleurmodus (`work_mode`); of hij ook aan of uit gaat, bepaalt `power` van de scène (aan, uit, of zo laten).
"""
from __future__ import annotations

import re

from .model import ModelError, _device_ref, _dp

MAX_LAMPS = 16
POWERS = ("on", "keep", "off")
POWER_CODES = ("switch_led", "switch", "switch_1")  # de codes van het aan/uit-datapunt van een lamp
COLOUR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def clean_colour(v, what: str = "kleur") -> str:
    """"#rrggbb" in kleine letters, of een ModelError."""
    if not isinstance(v, str) or not COLOUR_RE.match(v):
        raise ModelError(f"{what}: een kleur is #rrggbb")
    return v.lower()


def clean_lamps(raw) -> list[dict]:
    """De lijst lampen van een blok: [{device, dp}], een Tuya-toestel (hier of `r:<huis>:y:<id>`) en het nummer van zijn kleurdatapunt."""
    if raw in (None, ""):
        return []
    if not isinstance(raw, list) or len(raw) > MAX_LAMPS:
        raise ModelError(f"maximaal {MAX_LAMPS} lampen")
    out, seen = [], set()
    for t in raw:
        if not isinstance(t, dict):
            raise ModelError("een lamp is een toestel en een datapunt")
        device, dp = _device_ref(t.get("device")), _dp(t.get("dp"))
        if not device or not dp:
            raise ModelError("kies bij elke lamp een toestel en een datapunt")
        if (device, dp) in seen:
            raise ModelError("dezelfde lamp staat er al")
        seen.add((device, dp))
        out.append({"device": device, "dp": dp})
    return out


def clean_scene(defn) -> dict:
    """De definitie van een lampscène: `{"kind": "lamp", "color": "#rrggbb", "power": "on|keep|off"}`. `power`: `on` zet de kleur en zet de lamp aan, `keep` (zonder veld ook) zet alleen
    de kleur en laat aan of uit zoals het is, `off` zet de lamp uit en raakt de kleur niet aan (dan hoeft er geen kleur te zijn)."""
    if not isinstance(defn, dict):
        raise ModelError("scène: een object verwacht")
    extra = sorted(set(defn) - {"kind", "color", "power"})
    if extra:
        raise ModelError(f"scène: onbekend veld {', '.join(extra)}")
    power = defn.get("power", "keep")
    if power not in POWERS:
        raise ModelError("scène: power is on, keep of off")
    out = {"kind": "lamp", "power": power}
    if power != "off" or defn.get("color") is not None:
        out["color"] = clean_colour(defn.get("color"), "scène: kleur")
    return out


def effect(defn: dict) -> str:
    """Wat een lampscène doet als een tekst, om een verandering te zien: `off`, `#rrggbb+on` of `#rrggbb`."""
    d = clean_scene(defn)
    return "off" if d["power"] == "off" else d["color"] + ("+on" if d["power"] == "on" else "")


def _power_dp(points, ref: str) -> str | None:
    """Het aan/uit-datapunt van een lamp: een beschrijfbaar bool-punt `switch_led` (of `switch`, `switch_1`) van hetzelfde toestel."""
    dev = points.device(ref) if points else None
    if not dev:
        return None
    for dp, p in dev["points"].items():
        if p.get("name") in POWER_CODES and p.get("type") == "bool" and p.get("rw"):
            return str(dp)
    return None


def push(points, lamps: list[dict], defn: dict) -> dict:
    """Voer een lampscène uit op alle lampen. {"ok", "sent", "failed": [{"device", "dp", "why"}], "text"}. `points`: points.Points (of None: geen Tuya).
    Per lamp eerst de kleur, dan (bij `on`) aan; bij `off` alleen uit. Een lamp zonder aan/uit-datapunt telt als mislukt bij `on` en `off`."""
    d = clean_scene(defn)
    power, colour = d["power"], d.get("color")
    failed, sent = [], 0
    for t in lamps:
        try:
            if power == "off":
                dp = _power_dp(points, t["device"])
                if dp is None:
                    raise ValueError("geen aan/uit-datapunt (switch_led) bij dit toestel")
                ok = bool(points.set(t["device"], dp, "OFF"))
            else:
                ok = bool(points and points.set(t["device"], t["dp"], colour))
                if ok and power == "on":
                    dp = _power_dp(points, t["device"])
                    if dp is None:
                        raise ValueError("kleur gezet, maar geen aan/uit-datapunt (switch_led) om de lamp aan te zetten")
                    ok = bool(points.set(t["device"], dp, "ON"))
            why = "" if ok else "toestel niet bereikbaar"
        except ValueError as err:  # ModelError: geweigerd door het datamodel, of geen verbinding
            ok, why = False, str(err)
        if ok:
            sent += 1
        else:
            failed.append({"device": t["device"], "dp": t["dp"], "why": why})
    what = "uit" if power == "off" else colour + (" en aan" if power == "on" else "")
    if not lamps:
        text, ok = "nog geen lampen gekozen", False
    elif failed:
        text, ok = f"{sent} van {len(lamps)} lampen gezet; niet gezet: {failed[0]['why']}", False
    else:
        text, ok = f"{what} gezet op {sent} {'lamp' if sent == 1 else 'lampen'}", True
    return {"ok": ok, "sent": sent, "failed": failed, "text": text}
