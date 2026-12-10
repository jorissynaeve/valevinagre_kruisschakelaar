"""Huisconfig-pc: meldt of er iemand achter deze Windows-pc zit, als HUISDEV-apparaat (protocol 1.2) voor de Huisconfig-add-on.

Aanwezig betekent: de laatste muisbeweging, toetsaanslag of aanraking is korter geleden dan de drempel (standaard 60 s). Een pc die
aanstaat zonder dat iemand hem aanraakt, is dus niet aanwezig. Staat de pc uit of in slaapstand, dan is hij onbereikbaar: de add-on
ziet dat als "offline" en maakt de waarden onbekend (geen nul).

Alleen de standaardbibliotheek van Python (3.8 of nieuwer), geen pakketten om te installeren.

  python huisconfig_pc.py --install      zet het script klaar, start het bij het aanmelden en meteen nu
  python huisconfig_pc.py --uninstall    stopt het en haalt het weer weg
  python huisconfig_pc.py --status       laat zien wat het nu meldt (zonder iets te starten)
  python huisconfig_pc.py                draait in dit venster (om te proberen), stoppen met Ctrl+C
  python huisconfig_pc.py --reset-claim  wist de koppeling met de add-on (als de add-on het token kwijt is)

Opties (bij --install of bij gewoon draaien): --port 47510  --threshold 60  --name "Bureau"  --hub 192.168.1.10
`--install` zet ook twee inkomende Windows Firewall-regels (alleen voor privé- en domeinnetwerken); Windows vraagt daar een bevestiging (UAC) voor.
Wil je dat niet, voeg dan `--no-firewall` toe.
`--hub` is voor als de add-on in een ander subnet zit: dan komt de aankondiging per UDP rechtstreeks bij dat adres.
De instellingen staan in %APPDATA%\\HuisconfigPC\\config.json. De drempel is ook in de add-on in te stellen (punt "Drempel").

Het protocol: protocol/huisdev/HUISDEV.md in de repo. Koppelen doe je in de Huisconfig: + Module → Zelfbouw (HUISDEV).
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import logging.handlers
import os
import re
import socket
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

VERSION = "1.0.0"
PROTO = "1.2"  # de minor die de add-on kent: een lagere toont daar "upgrade beschikbaar"
DISCOVERY_PORT = 47500
DEFAULT_PORT = 47510
DEFAULT_THRESHOLD = 60  # s
THRESHOLD_MIN, THRESHOLD_MAX = 10, 3600
ANNOUNCE_EVERY = 300.0  # s, HUISDEV §3
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "HuisconfigPC"
APP_DIR_NAME = "HuisconfigPC"
FW_RULE = "Huisconfig pc"

log = logging.getLogger("huisconfig-pc")


# ------------------------------------------------------------------ instellingen

def data_dir() -> Path:
    base = os.environ.get("HUISCONFIG_PC_DATA") or os.path.join(os.environ.get("APPDATA") or str(Path.home()), APP_DIR_NAME)
    return Path(base)


class Config:
    """port, threshold, name, hub en het token van de claim, in config.json (alleen de eigenaar leest het)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.d: dict = {}
        self._lock = threading.Lock()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self.d = raw
        except FileNotFoundError:
            pass
        except (ValueError, OSError) as e:
            log.error("%s niet leesbaar (%s): ik begin met lege instellingen", path, e)

    def get(self, key: str, default=None):
        with self._lock:
            return self.d.get(key, default)

    def update(self, **kw) -> None:
        with self._lock:
            self.d.update({k: v for k, v in kw.items() if v is not None})
            self._save()

    def clear(self, key: str) -> None:
        with self._lock:
            self.d.pop(key, None)
            self._save()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.d, indent=1, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)


# ------------------------------------------------------------------ idle-tijd (Windows)

def idle_seconds() -> float:
    """Seconden sinds de laatste invoer (muis, toetsenbord, aanraking) in deze Windows-sessie."""
    import ctypes
    from ctypes import wintypes

    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

    info = LASTINPUTINFO()
    info.cbSize = ctypes.sizeof(LASTINPUTINFO)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
        raise OSError("GetLastInputInfo mislukt")
    now = ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF
    return ((now - info.dwTime) & 0xFFFFFFFF) / 1000.0  # beide 32 bit: het omslaan na 49 dagen klopt zo ook


# ------------------------------------------------------------------ het apparaat (HUISDEV)

class Device:
    """De punten en de state. `idle` is een functie die de idle-tijd in seconden geeft (in de tests een nagebootste)."""

    def __init__(self, cfg: Config, idle=idle_seconds, hid: str | None = None) -> None:
        self.cfg = cfg
        self.idle = idle
        self.hid = hid or self.make_id()
        self.name = str(cfg.get("name") or socket.gethostname() or "pc")[:60]
        self.started = time.monotonic()

    @staticmethod
    def make_id() -> str:
        mac = uuid.getnode()
        return "pc-%06x" % (mac & 0xFFFFFF)

    # -- instelbaar
    @property
    def threshold(self) -> int:
        v = self.cfg.get("threshold", DEFAULT_THRESHOLD)
        return v if isinstance(v, int) and not isinstance(v, bool) and THRESHOLD_MIN <= v <= THRESHOLD_MAX else DEFAULT_THRESHOLD

    @property
    def token(self) -> str:
        t = self.cfg.get("token", "")
        return t if isinstance(t, str) else ""

    # -- beschrijving
    def points(self) -> list[dict]:
        return [
            {"id": "present", "label": "Aanwezig", "kind": "bool"},
            {"id": "idle", "label": "Tijd zonder invoer", "kind": "int", "unit": "s"},
            {"id": "threshold", "label": "Drempel aanwezig", "kind": "int", "unit": "s", "min": THRESHOLD_MIN, "max": THRESHOLD_MAX, "step": 1,
             "writable": True, "group": "instellingen"},
        ]

    def rev(self) -> str:
        body = json.dumps(self.points(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha1(body.encode()).hexdigest()[:8]

    def descriptor(self) -> dict:
        return {"proto": PROTO, "rev": self.rev(),
                "device": {"id": self.hid, "type": "pc", "name": self.name, "fw": VERSION, "mac": "%012X" % uuid.getnode(), "lib": "py-" + VERSION},
                "points": self.points(), "actions": []}

    def discovery(self, port: int) -> dict:
        return {"huisdev": PROTO, "id": self.hid, "type": "pc", "name": self.name, "fw": VERSION, "rev": self.rev(), "port": port, "claimed": bool(self.token)}

    def state(self) -> dict:
        try:
            idle = int(self.idle())
        except Exception as e:  # noqa: BLE001 - zonder meting is alles onbekend, nooit 0
            log.warning("idle-tijd onbekend: %s", e)
            pts = {"present": {"v": None}, "idle": {"v": None}}
        else:
            pts = {"present": {"v": idle < self.threshold, "age": 0}, "idle": {"v": idle, "age": 0}}
        pts["threshold"] = {"v": self.threshold, "age": 0}
        return {"proto": PROTO, "rev": self.rev(), "up": int(time.monotonic() - self.started), "points": pts, "actions": {}}

    # -- HTTP (HUISDEV §4, §7, §8); geeft (status, json)
    def handle(self, method: str, path: str, body: bytes, token: str) -> tuple[int, dict]:
        def err(status: int, code: str, reason: str = "") -> tuple[int, dict]:
            return status, {"ok": False, "error": code, "reason": reason}

        known = {"/huisdev/descriptor": "GET", "/huisdev/state": "GET", "/huisdev/claim": "POST", "/huisdev/unclaim": "POST",
                 "/huisdev/set": "POST", "/huisdev/do": "POST"}
        if path not in known:
            return err(404, "unknown_path")
        if method != known[path]:
            return err(405, "method")
        mine = self.token
        token_ok = bool(mine) and hmac.compare_digest(mine.encode(), token.encode())
        if path == "/huisdev/descriptor":
            return 200, self.descriptor()
        if path == "/huisdev/state":
            if mine and not token_ok:
                return err(401, "token")
            return 200, self.state()
        data = self._json(body)
        if path == "/huisdev/claim":
            if mine:
                return err(409, "already_claimed")
            t = data.get("token")
            if not isinstance(t, str) or not 16 <= len(t) <= 128:
                return err(422, "bad_token", "16-128 tekens")
            self.cfg.update(token=t)
            log.info("geclaimd door de add-on")
            return 200, {"ok": True}
        if path == "/huisdev/unclaim":
            if not mine:
                return err(409, "not_claimed")
            if not token_ok:
                return err(401, "token")
            self.cfg.clear("token")
            log.info("claim ingetrokken door de add-on")
            return 200, {"ok": True}
        if not mine:
            return err(403, "not_claimed", "eerst claimen")
        if not token_ok:
            return err(401, "token")
        if path == "/huisdev/do":
            a = data.get("id")
            return err(404, "unknown_action") if isinstance(a, str) else err(422, "missing_value")
        # /huisdev/set
        pid = data.get("id")
        if pid in ("present", "idle"):
            return err(403, "not_writable")
        if pid != "threshold":
            return err(404, "unknown_point")
        if "value" not in data:
            return err(422, "missing_value")
        v = data["value"]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v != int(v):
            return err(422, "bad_value")
        v = int(v)
        if not THRESHOLD_MIN <= v <= THRESHOLD_MAX:
            return err(422, "range")
        self.cfg.update(threshold=v)
        return 200, {"ok": True, "result": "applied", "reason": ""}

    @staticmethod
    def _json(raw: bytes) -> dict:
        try:
            j = json.loads(raw.decode("utf-8")) if raw else {}
        except (ValueError, UnicodeDecodeError):
            return {}
        return j if isinstance(j, dict) else {}


class _Handler(BaseHTTPRequestHandler):
    dev: Device
    server_version = "HuisconfigPC/" + VERSION
    protocol_version = "HTTP/1.0"

    def _serve(self) -> None:
        path = self.path.split("?", 1)[0]
        raw = b""
        if self.command == "POST":
            n = int(self.headers.get("Content-Length") or 0)
            if n > 65536:
                status, out = 422, {"ok": False, "error": "too_large", "reason": ""}
                return self._send(status, out)
            raw = self.rfile.read(n) if n > 0 else b""
        status, out = self.dev.handle(self.command, path, raw, self.headers.get("X-Huisdev-Token", ""))
        self._send(status, out)

    def _send(self, status: int, out: dict) -> None:
        b = json.dumps(out, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(b)

    do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = do_PATCH = _serve

    def log_message(self, fmt, *args) -> None:  # de add-on vraagt elke paar seconden: niet in het logboek
        pass


def make_server(dev: Device, port: int, host: str = "0.0.0.0") -> ThreadingHTTPServer:
    handler = type("Handler", (_Handler,), {"dev": dev})
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    return srv


# ------------------------------------------------------------------ ontdekking (UDP 47500)

def local_ipv4s() -> list[str]:
    """De IPv4-adressen van deze pc (zonder loopback en link-local): voor elk een eigen afzender, want een pc heeft er vaak meer (VPN, WSL)."""
    found: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.add(info[4][0])
    except OSError:
        pass
    try:  # het adres waarmee het LAN bereikt wordt; er gaat niets over de lijn
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.0.2.1", 9))
        found.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return sorted(ip for ip in found if not ip.startswith(("127.", "169.254.")) and ip != "0.0.0.0")


def announce(dev: Device, port: int, hub: str = "", dest_port: int = DISCOVERY_PORT) -> None:
    """Broadcast vanaf elk LAN-adres van deze pc, en als `hub` is ingesteld ook rechtstreeks naar dat adres (de add-on in een ander subnet)."""
    msg = json.dumps(dev.discovery(port)).encode()
    for ip in local_ipv4s():
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.bind((ip, 0))
            for t in ("255.255.255.255", ip.rsplit(".", 1)[0] + ".255"):  # het subnet raden we niet verder dan /24
                try:
                    sock.sendto(msg, (t, dest_port))
                except OSError:
                    pass
        except OSError:
            pass
        finally:
            sock.close()
    if hub:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.sendto(msg, (hub, dest_port))
        except OSError as e:
            log.warning("aankondiging aan %s mislukt: %s", hub, e)
        finally:
            sock.close()


def discovery_loop(dev: Device, port: int, stop: threading.Event, bind_port: int = DISCOVERY_PORT) -> None:
    """Luistert op 47500 naar `HUISDEV?…` (antwoordt met een regel JSON) en kondigt zichzelf aan bij de start en elke 5 minuten."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.settimeout(1.0)
    try:
        sock.bind(("", bind_port))
    except OSError as e:
        log.warning("UDP %d is bezet (%s): de add-on vindt deze pc alleen via de aankondigingen", bind_port, e)
        sock = None
    last, seen_rev = 0.0, ""
    while not stop.is_set():
        now = time.monotonic()
        if now - last >= ANNOUNCE_EVERY or dev.rev() != seen_rev:
            announce(dev, port, str(dev.cfg.get("hub") or ""), bind_port)
            last, seen_rev = now, dev.rev()
        if sock is None:
            stop.wait(1.0)
            continue
        try:
            data, addr = sock.recvfrom(1024)
        except socket.timeout:
            continue
        except OSError:
            stop.wait(1.0)
            continue
        if data.startswith(b"HUISDEV?"):
            try:
                sock.sendto(json.dumps(dev.discovery(port)).encode(), addr)
            except OSError:
                pass


# ------------------------------------------------------------------ draaien

def single_instance():
    """Een benoemde mutex: een tweede kopie (bv. bij het opnieuw installeren) stopt meteen. Geeft de handle terug, of None als er al een draait."""
    try:
        import ctypes
        h = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\HuisconfigPC")
        if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            return None
        return h
    except Exception:  # noqa: BLE001 - geen Windows: dan is er niets om te beschermen
        return object()


def setup_logging(console: bool) -> None:
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    if console and sys.stderr is not None:
        h: logging.Handler = logging.StreamHandler()
    else:  # pythonw heeft geen venster
        d = data_dir()
        d.mkdir(parents=True, exist_ok=True)
        h = logging.handlers.RotatingFileHandler(d / "log.txt", maxBytes=200_000, backupCount=1, encoding="utf-8")
    h.setFormatter(fmt)
    root.addHandler(h)


def run(args) -> int:
    setup_logging(console=sys.stdout is not None and not sys.executable.lower().endswith("pythonw.exe"))
    cfg = Config(data_dir() / "config.json")
    upd = {k: v for k, v in (("port", args.port), ("threshold", args.threshold), ("name", args.name), ("hub", args.hub)) if v is not None}
    if upd:
        cfg.update(**upd)
    if args.reset_claim:
        cfg.clear("token")
        print("De koppeling is gewist. Koppel opnieuw in de Huisconfig.")
        return 0
    mutex = single_instance()
    if mutex is None:
        log.info("draait al: dit exemplaar stopt")
        return 0
    dev = Device(cfg)
    port = cfg.get("port", DEFAULT_PORT)
    if not isinstance(port, int) or not 1024 <= port <= 65535:
        port = DEFAULT_PORT
    try:
        srv = make_server(dev, port)
    except OSError as e:
        log.error("poort %d is bezet: %s (kies een andere met --port)", port, e)
        return 1
    stop = threading.Event()
    threading.Thread(target=discovery_loop, args=(dev, port, stop), daemon=True).start()
    log.info("Huisconfig-pc %s: %s (%s) op poort %d, drempel %d s, %s", VERSION, dev.name, dev.hid, port, dev.threshold,
             "geclaimd" if dev.token else "wacht op een koppeling in de Huisconfig")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        srv.server_close()
    return 0


def status(args) -> int:
    cfg = Config(data_dir() / "config.json")
    dev = Device(cfg)
    st = dev.state()["points"]
    print(f"{dev.name} ({dev.hid})")
    print(f"  aanwezig: {st['present']['v']}   zonder invoer: {st['idle']['v']} s   drempel: {dev.threshold} s")
    print(f"  koppeling met de add-on: {'ja' if dev.token else 'nee'}   poort: {cfg.get('port', DEFAULT_PORT)}")
    print(f"  autostart: {'ja' if _autostart_value() else 'nee'}")
    return 0


# ------------------------------------------------------------------ installeren (Windows)

def _autostart_value() -> str | None:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            return winreg.QueryValueEx(k, RUN_NAME)[0]
    except OSError:
        return None


def _pythonw() -> str:
    exe = Path(sys.executable)
    w = exe.with_name("pythonw.exe")
    return str(w if w.exists() else exe)


def _is_admin() -> bool:
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:  # noqa: BLE001
        return False


def _firewall_args(port: int, program: str) -> list[list[str]]:
    base = ["netsh", "advfirewall", "firewall"]
    return [base + ["delete", "rule", f"name={FW_RULE}"],
            base + ["add", "rule", f"name={FW_RULE}", "dir=in", "action=allow", "protocol=TCP", f"localport={port}", f"program={program}", "profile=private,domain"],
            base + ["add", "rule", f"name={FW_RULE}", "dir=in", "action=allow", "protocol=UDP", f"localport={DISCOVERY_PORT}", f"program={program}", "profile=private,domain"]]


def firewall(port: int, program: str, remove: bool = False) -> bool:
    """De inkomende regels voor de add-on (TCP-poort van het apparaat, UDP 47500). Zonder beheerdersrechten vraagt Windows om een bevestiging (UAC)."""
    cmds = _firewall_args(port, program)[:1 if remove else 3]
    if _is_admin():
        return all(subprocess.run(c, capture_output=True).returncode in (0, 1) for c in cmds)  # 1 bij delete: de regel bestond niet
    import ctypes
    line = " & ".join(subprocess.list2cmdline(c) for c in cmds)
    rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", "cmd.exe", f'/c "{line}"', None, 0)
    return rc > 32


def install(args) -> int:
    if os.name != "nt":
        print("Dit werkt alleen op Windows.")
        return 1
    import shutil
    import winreg
    d = data_dir()
    d.mkdir(parents=True, exist_ok=True)
    cfg = Config(d / "config.json")
    upd = {k: v for k, v in (("port", args.port), ("threshold", args.threshold), ("name", args.name), ("hub", args.hub)) if v is not None}
    if upd:
        cfg.update(**upd)
    port = cfg.get("port", DEFAULT_PORT)
    target = d / "huisconfig_pc.py"
    if Path(__file__).resolve() != target.resolve():
        shutil.copyfile(__file__, target)
    stop_running()
    pythonw = _pythonw()
    cmd = f'"{pythonw}" "{target}"'
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
        winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, cmd)
    print(f"Klaar gezet in {target}")
    print("Start bij het aanmelden: ja")
    if args.no_firewall:
        print("Windows Firewall: overgeslagen. De add-on moet wel TCP-poort %d en UDP %d van deze pc kunnen bereiken." % (port, DISCOVERY_PORT))
    else:
        print("Windows Firewall: een bevestiging (UAC) volgt als je geen beheerder bent ..." if not _is_admin() else "Windows Firewall: regels worden gezet ...")
        ok = firewall(port, pythonw)
        print("  " + ("gelukt" if ok else "niet gelukt: draai --install opnieuw en bevestig, of sta Python toe als Windows erom vraagt"))
    subprocess.Popen([pythonw, str(target)], creationflags=0x00000008 | 0x08000000, close_fds=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print("Gestart. Open nu in de Huisconfig: + Module > Zelfbouw (HUISDEV), en kies deze pc.")
    return 0


def stop_running() -> None:
    """Een draaiend exemplaar stoppen: pythonw.exe met huisconfig_pc.py op de opdrachtregel."""
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe' or Name='python.exe'\" | "
          "Where-Object { $_.CommandLine -match 'huisconfig_pc\\.py' -and $_.ProcessId -ne " + str(os.getpid()) + " } | "
          "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }")
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True)


def uninstall(args) -> int:
    if os.name != "nt":
        print("Dit werkt alleen op Windows.")
        return 1
    import shutil
    import winreg
    stop_running()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, RUN_NAME)
    except OSError:
        pass
    if not args.no_firewall:
        firewall(0, "", remove=True)
    d = data_dir()
    if d.exists() and not args.keep:
        shutil.rmtree(d, ignore_errors=True)
    print("Verwijderd. Haal de pc ook uit de Huisconfig (het blok verwijderen wist de koppeling).")
    return 0


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):  # een Windows-console (cp1252) mag nooit stranden op een teken
        try:
            stream.reconfigure(errors="replace")
        except Exception:  # noqa: BLE001 - pythonw heeft geen stream
            pass
    p = argparse.ArgumentParser(description="Huisconfig-pc: aanwezigheid van deze pc als HUISDEV-apparaat", add_help=True)
    p.add_argument("--install", action="store_true")
    p.add_argument("--uninstall", action="store_true")
    p.add_argument("--no-firewall", action="store_true", help="bij --install en --uninstall: de firewallregels niet aanraken")
    p.add_argument("--keep", action="store_true", help="bij --uninstall: de instellingen en de koppeling bewaren")
    p.add_argument("--status", action="store_true")
    p.add_argument("--reset-claim", action="store_true")
    p.add_argument("--port", type=int)
    p.add_argument("--threshold", type=int)
    p.add_argument("--name")
    p.add_argument("--hub")
    args = p.parse_args(argv)
    if args.port is not None and not 1024 <= args.port <= 65535:
        p.error("--port moet tussen 1024 en 65535 liggen")
    if args.threshold is not None and not THRESHOLD_MIN <= args.threshold <= THRESHOLD_MAX:
        p.error(f"--threshold moet tussen {THRESHOLD_MIN} en {THRESHOLD_MAX} seconden liggen")
    if args.hub is not None and not re.fullmatch(r"[0-9.]{7,15}", args.hub):
        p.error("--hub is een IPv4-adres, bv. 192.168.1.10")
    if args.install:
        return install(args)
    if args.uninstall:
        return uninstall(args)
    if args.status:
        return status(args)
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
