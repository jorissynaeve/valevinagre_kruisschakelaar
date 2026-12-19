"""Kleur voor Tuya-lampen, als onderdeel van het blok Scènes (scenerules.py kiest, scenehub.py voert uit).

Een lamp is een Tuya-toestel met een kleurdatapunt (`colour_data`, zie tuyahub.py): hier of bij een andere installatie, net als bij
*Tuya instellen*. Dit bestand is alleen het controleren en het versturen; wanneer een kleur gaat staat in scenehub.py:

  * een kleur gaat naar de lampen als jij hem kiest (kleurkiezer in de zijbalk) of als de regels van het blok een andere kleur kiezen;
  * nooit bij het opstarten, bij een wijziging van het blok of als een ingang weer bekend wordt: de eerste stand wordt alleen onthouden;
  * een lamp die niet reageert houdt de rest niet tegen;
  * de lamp gaat daarbij in kleurmodus (`work_mode`), maar niet aan: een lamp die uit staat blijft uit.
"""
from __future__ import annotations

import re

from .model import ModelError, _device_ref, _dp

MAX_LAMPS = 16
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


def push(points, lamps: list[dict], colour: str) -> dict:
    """Zet de kleur op alle lampen. {"ok", "sent", "failed": [{"device", "dp", "why"}], "text"}. `points`: points.Points (of None: geen Tuya)."""
    failed, sent = [], 0
    for t in lamps:
        try:
            ok = bool(points and points.set(t["device"], t["dp"], colour))
            why = "" if ok else "toestel niet bereikbaar"
        except ValueError as err:  # ModelError: geweigerd door het datamodel, of geen verbinding
            ok, why = False, str(err)
        if ok:
            sent += 1
        else:
            failed.append({"device": t["device"], "dp": t["dp"], "why": why})
    if not lamps:
        text, ok = "nog geen lampen gekozen", False
    elif failed:
        text, ok = f"{sent} van {len(lamps)} lampen gezet; niet gezet: {failed[0]['why']}", False
    else:
        text, ok = f"{colour} gezet op {sent} {'lamp' if sent == 1 else 'lampen'}", True
    return {"ok": ok, "sent": sent, "failed": failed, "text": text}
