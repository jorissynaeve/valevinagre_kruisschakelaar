"""Kleur (RGB): een blok met een kleur en de lampen waar ze naartoe gaat.

Een lamp is een Tuya-toestel met een kleurdatapunt (`colour_data`, zie tuyahub.py): hier of bij een andere installatie, net
als bij *Tuya instellen*. De kleur gaat pas naar de lampen als jij ze toepast (kleurkiezer in de zijbalk): een blok dat alleen
bestaat of herstart stelt nooit iets in. Elke lamp krijgt dezelfde kleur; een lamp die niet reageert, houdt de rest niet tegen.
De lamp zelf gaat daarbij in kleurmodus (`work_mode`), maar niet aan: een lamp die uit staat, blijft uit.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from .model import ModelError

if TYPE_CHECKING:  # pragma: no cover
    from .engine import Engine


class Colours:
    def __init__(self, eng: "Engine") -> None:
        self.e = eng
        self.state: dict[str, dict] = {}  # kleur -> {text, ok} voor de pagina: wat er bij het laatste toepassen gebeurde

    def apply(self, cid: str) -> dict:
        """Zet de kleur op alle lampen van het blok. {"ok", "sent", "failed": [{"device", "dp", "why"}], "text"}."""
        c = self.e.model.colours.get(cid)
        if c is None:
            raise ModelError("onbekende kleur")
        failed, sent = [], 0
        for t in c["targets"]:
            try:
                ok = bool(self.e.points and self.e.points.set(t["device"], t["dp"], c["color"]))
                why = "" if ok else "toestel niet bereikbaar"
            except ValueError as err:  # ModelError: geweigerd door het datamodel, of geen verbinding
                ok, why = False, str(err)
            if ok:
                sent += 1
            else:
                failed.append({"device": t["device"], "dp": t["dp"], "why": why})
        if not c["targets"]:
            text, ok = "nog geen lampen gekozen", False
        elif failed:
            text, ok = f"{sent} van {len(c['targets'])} lampen gezet; niet gezet: {failed[0]['why']}", False
        else:
            text, ok = f"{c['color']} gezet op {sent} {'lamp' if sent == 1 else 'lampen'}", True
        self.state[cid] = {"text": text, "ok": ok}
        self.e._emit("colour", what="set" if ok else "failed", colour=cid, name=c["name"], color=c["color"], sent=sent, failed=len(failed))
        return {"ok": ok, "sent": sent, "failed": failed, "text": text}

    def view(self, cid: str) -> dict:
        for gone in [k for k in self.state if k not in self.e.model.colours]:
            self.state.pop(gone, None)
        return self.state.get(cid) or {"text": "nog niet toegepast", "ok": True}
