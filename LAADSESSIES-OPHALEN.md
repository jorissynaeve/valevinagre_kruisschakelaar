# Laadsessies ophalen uit Huisconfig

Voor een andere app (add-on) op dezelfde Home Assistant. Alleen lezen, zonder token, alleen vanaf het interne netwerk van HA (`172.30.32.0/23`). Niet vanaf het LAN of vanuit een browser.

## Adressen

| Adres | Geeft |
|---|---|
| `http://172.30.32.1:8099/api/charge/sessions` | JSON met alle sessies |
| `http://172.30.32.1:8099/api/charge/directory` | de laadpalen en huizen (voor een keuzelijst of filter) |
| `http://172.30.32.1:8099/api/charge/log.csv` | alles als CSV (`;`, UTF-8) |
| `http://172.30.32.1:8099/api/charge/<id>/log.csv` | CSV van één laadpaal |

## JSON

```json
{
  "me": "Dit huis",
  "chargers": {"lader": "Laadpaal"},
  "active": [{"charger": "lader", "by": "", "name": "Dit huis", "start": 1764800000}],
  "sessions": [
    {"n": 12, "charger": "lader", "by": "", "name": "Dit huis", "start": 1764790000, "end": 1764793900,
     "seconds": 3900, "kwh": 4.0, "tariff": 0.25, "cost": 1.0, "reason": "gestopt", "stopped_by": ""}
  ]
}
```

- `sessions`: de laatste 500, oudste eerst. `active`: wat nu laadt (nog niet in `sessions`).
- `start` en `end`: Unix-seconden. `seconds`: duur.
- `by`: id van het huis (leeg = deze installatie, `-` = lokaal of zonder badge). `name`: de naam daarvan.
- `kwh` en `cost`: `null` zolang of als de laadpaal de kWh niet meldde.
- `reason`: bv. `gestopt`, `gestopt door de starter`, `klaar of losgekoppeld`, `niet gestart`, `sessie uit Smappee`.
- Alleen Smappee: `tag` (de badge).

## Laadpalen en huizen

```json
{
  "me": "Dit huis",
  "chargers": [{"id": "lader", "name": "Laadpaal", "type": "tuya", "online": true, "busy": false}],
  "houses": [{"id": "", "name": "Dit huis", "badges": []},
             {"id": "buren", "name": "Buren", "badges": ["04A1B2C3"]}]
}
```

- `chargers[].id` is `charger` in een sessie; `houses[].id` is `by` (leeg = deze installatie, `-` = zonder badge of lokaal).
- Huizen: deze installatie, de gekoppelde installaties (ook als ze nog nooit geladen hebben, vanaf 0.66.0), wie een badge heeft en wie in het log voorkomt of nu laadt. Een gast of huis dat geen gekoppelde installatie is, nooit geladen heeft en geen badge heeft, staat er niet in.
- Een gekoppelde installatie komt pas in de lijst nadat ze één keer verbonden is geweest (dan kent Huisconfig haar naam). Na een nieuwe installatie of een lege `link.json` verschijnt ze dus zodra de koppeling weer werkt.
- Filter dus op `charger` en `by`, en toon `name`.

## Voorbeeld (Python)

```python
import requests
d = requests.get("http://172.30.32.1:8099/api/charge/sessions", timeout=10).json()
for s in d["sessions"]:
    print(d["chargers"][s["charger"]], s["name"], s["kwh"], s["cost"])
```

## Als sensor in HA (`configuration.yaml`)

```yaml
sensor:
  - platform: rest
    name: Laadsessies
    resource: http://172.30.32.1:8099/api/charge/sessions
    value_template: "{{ value_json.sessions | length }}"
    json_attributes: [sessions, active]
    scan_interval: 300
```

## Let op

- Elke app op deze HA kan dit lezen, met de namen van huizen en badges.
- Krijg je een 403, dan komt de aanvraag niet van `172.30.32.0/23`.
- Vanaf versie 0.63.0 (de lijst met laadpalen en huizen vanaf 0.64.0). Nog niet op een echte HA geprobeerd.
