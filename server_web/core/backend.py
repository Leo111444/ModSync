"""
ModSync Server — ядро без GUI: UPnP, конфиг, база клиентов, манифест,
автозапуск, чтение serverconfig.xml, HTTP API.
"""
import json
import os
import socket
import sys
import threading
import time
import sqlite3
import subprocess
from dataclasses import dataclass, field
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse
import urllib.request
import urllib.error


import modsync_v2

APP_VERSION = "2.1.0"
GITHUB_REPO = "Leo111444/ModSync"

# ─── UPnP ────────────────────────────────────────────────────
def _get_gateway_ip():
    """Получить IP шлюза через route print."""
    import subprocess, re
    try:
        r = subprocess.run(["route", "print", "0.0.0.0"],
                           capture_output=True, text=True, timeout=3,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        for line in r.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 3 and parts[0] == "0.0.0.0":
                ip = parts[2]
                if ip != "0.0.0.0":
                    return ip
    except Exception:
        pass
    return "192.168.0.1"


def _ssdp_find_igd(timeout=4.0):
    """
    Ищет UPnP IGD тремя способами:
    1. SSDP multicast (стандарт)
    2. SSDP unicast напрямую к шлюзу
    3. HTTP GET известных UPnP URL на шлюзе
    """
    import socket, select, urllib.request

    gw = _get_gateway_ip()

    crlf = "\r\n"
    ssdp_msg = crlf.join([
        "M-SEARCH * HTTP/1.1",
        "HOST: 239.255.255.250:1900",
        'MAN: "ssdp:discover"',
        "MX: 2",
        "ST: urn:schemas-upnp-org:device:InternetGatewayDevice:1",
        "", "",
    ]).encode("utf-8")

    targets = [
        ("239.255.255.250", 1900),  # multicast
        (gw, 1900),                  # unicast к шлюзу
    ]

    for dest_addr, dest_port in targets:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 4)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.settimeout(min(timeout / 2, 1.5))
            sock.sendto(ssdp_msg, (dest_addr, dest_port))
            deadline = __import__("time").time() + timeout / 2
            while True:
                remain = deadline - __import__("time").time()
                if remain <= 0:
                    break
                r, _, _ = select.select([sock], [], [], remain)
                if not r:
                    break
                data, _ = sock.recvfrom(4096)
                text = data.decode("utf-8", errors="ignore")
                for line in text.splitlines():
                    if line.upper().startswith("LOCATION:"):
                        sock.close()
                        return line.split(":", 1)[1].strip()
            sock.close()
        except Exception:
            pass

    # Стратегия 3: прямой HTTP к известным UPnP путям на роутере
    upnp_paths = [
        "/rootDesc.xml", "/igddesc.xml", "/gatedesc.xml",
        "/upnp/IGD.xml", "/igd.xml", "/tr064desc.xml",
        "/xml/IGD1.xml", "/Public_UPNP_gatedesc.xml",
    ]
    for gw_port in [49000, 49152, 5000, 1900, 8080, 80]:
        for path in upnp_paths:
            try:
                url = "http://{0}:{1}{2}".format(gw, gw_port, path)
                req = urllib.request.Request(url, headers={"User-Agent": "UPnP/1.0"})
                with urllib.request.urlopen(req, timeout=0.8) as r:
                    data = r.read(512)
                    if b"WANIPConnection" in data or b"InternetGateway" in data or b"upnp" in data.lower():
                        return url
            except Exception:
                pass

    return None


def _upnp_get_control_url(location):
    """Parse UPnP device XML, return (control_url, service_type) or None."""
    import urllib.request, urllib.parse, xml.etree.ElementTree as ET
    try:
        with urllib.request.urlopen(location, timeout=5) as r:
            raw = r.read()
        root = ET.fromstring(raw)
        parsed = urllib.parse.urlparse(location)
        base = "{0}://{1}".format(parsed.scheme, parsed.netloc)
        for svc_el in root.iter():
            if not svc_el.tag.endswith("service"):
                continue
            st_el = next((c for c in svc_el if c.tag.endswith("serviceType")), None)
            cu_el = next((c for c in svc_el if c.tag.endswith("controlURL")), None)
            if st_el is None or cu_el is None:
                continue
            stype = (st_el.text or "").strip()
            ctrl  = (cu_el.text or "").strip()
            if "WANIPConnection" in stype or "WANPPPConnection" in stype:
                if not ctrl.startswith("http"):
                    ctrl = base + ctrl
                return ctrl, stype
    except Exception:
        pass
    return None


def _upnp_soap(control_url, service, action, args):
    """Send SOAP request to UPnP service."""
    import urllib.request, xml.etree.ElementTree as ET
    arg_xml = "".join("<{0}>{1}</{0}>".format(k, v) for k, v in args.items())
    body = (
        '<?xml version="1.0"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"'
        ' s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        "<s:Body>"
        "<u:{a} xmlns:u=\"{s}\">{args}</u:{a}>"
        "</s:Body></s:Envelope>"
    ).format(a=action, s=service, args=arg_xml).encode("utf-8")
    req = urllib.request.Request(
        control_url, data=body,
        headers={
            "Content-Type": "text/xml; charset=utf-8",
            "SOAPAction": '"{0}#{1}"'.format(service, action),
        }
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        raw = resp.read()
    root = ET.fromstring(raw)
    return {el.tag.split("}")[-1]: el.text for el in root.iter()}


def upnp_add_port(port, log=None):
    """Open port via UPnP using raw SSDP + SOAP (no miniupnpc.discover)."""
    import socket

    def _log(msg):
        if log:
            log("[UPnP] " + msg)

    _log("Searching for UPnP IGD via SSDP...")
    location = _ssdp_find_igd(timeout=2.0)
    if not location:
        return False, "No UPnP router found — enable UPnP in router settings"
    _log("IGD location: " + location)

    info = _upnp_get_control_url(location)
    if not info:
        return False, "Could not parse UPnP device description"
    control_url, service_type = info
    _log("Control URL: " + control_url)
    _log("Service: " + service_type)

    try:
        resp = _upnp_soap(control_url, service_type, "GetExternalIPAddress", {})
        ext_ip = resp.get("NewExternalIPAddress") or "unknown"
        _log("External IP: " + ext_ip)
    except Exception as e:
        ext_ip = "unknown"
        _log("GetExternalIPAddress failed: " + str(e))

    try:
        lan_ip = socket.gethostbyname(socket.gethostname())
    except Exception:
        lan_ip = "0.0.0.0"

    try:
        _upnp_soap(control_url, service_type, "DeletePortMapping", {
            "NewRemoteHost": "",
            "NewExternalPort": str(port),
            "NewProtocol": "TCP",
        })
        _log("Removed old mapping for port " + str(port))
    except Exception:
        pass

    try:
        _upnp_soap(control_url, service_type, "AddPortMapping", {
            "NewRemoteHost": "",
            "NewExternalPort": str(port),
            "NewProtocol": "TCP",
            "NewInternalPort": str(port),
            "NewInternalClient": lan_ip,
            "NewEnabled": "1",
            "NewPortMappingDescription": "ModSync Server",
            "NewLeaseDuration": "0",
        })
        _log("Port {0} mapped! External: {1}:{0}".format(port, ext_ip))
        return True, ext_ip
    except Exception as e:
        return False, "AddPortMapping failed: " + str(e)


def upnp_remove_port(port: int) -> None:
    """Remove UPnP port mapping on server stop."""
    try:
        location = _ssdp_find_igd(timeout=2.0)
        if not location:
            return
        info = _upnp_get_control_url(location)
        if not info:
            return
        control_url, service_type = info
        _upnp_soap(control_url, service_type, "DeletePortMapping", {
            "NewRemoteHost": "",
            "NewExternalPort": str(port),
            "NewProtocol": "TCP",
        })
    except Exception:
        pass

def upnp_add_port(port: int, log=None) -> tuple[bool, str]:
    """Пробрасывает порт через UPnP используя SSDP + raw SOAP (без miniupnpc.discover)."""
    import socket

    def _log(msg):
        if log:
            log(f"[UPnP] {msg}")

    _log("Searching for UPnP IGD via SSDP...")
    location = _ssdp_find_igd(timeout=2.0)
    if not location:
        return False, "No UPnP router found — enable UPnP in router settings"
    _log(f"IGD location: {location}")

    info = _upnp_get_control_url(location)
    if not info:
        return False, "Could not parse UPnP device description"
    control_url, service_type = info
    _log(f"Control URL: {control_url}")
    _log(f"Service: {service_type}")

    # Получить внешний IP
    try:
        resp = _upnp_soap(control_url, service_type, "GetExternalIPAddress", {})
        ext_ip = resp.get("NewExternalIPAddress", "unknown")
        _log(f"External IP: {ext_ip}")
    except Exception as e:
        ext_ip = "unknown"
        _log(f"GetExternalIPAddress failed: {e}")

    # Получить LAN IP
    try:
        lan_ip = socket.gethostbyname(socket.gethostname())
    except Exception:
        lan_ip = "0.0.0.0"

    # Удалить старый маппинг
    try:
        _upnp_soap(control_url, service_type, "DeletePortMapping", {
            "NewRemoteHost": "",
            "NewExternalPort": port,
            "NewProtocol": "TCP",
        })
        _log(f"Removed old mapping for port {port}")
    except Exception:
        pass

    # Добавить маппинг
    try:
        _upnp_soap(control_url, service_type, "AddPortMapping", {
            "NewRemoteHost": "",
            "NewExternalPort": port,
            "NewProtocol": "TCP",
            "NewInternalPort": port,
            "NewInternalClient": lan_ip,
            "NewEnabled": 1,
            "NewPortMappingDescription": "ModSync Server",
            "NewLeaseDuration": 0,
        })
        _log(f"Port {port} mapped successfully!")
        return True, ext_ip
    except Exception as e:
        return False, f"AddPortMapping failed: {e}"


def upnp_remove_port(port: int) -> None:
    """Убирает маппинг при остановке сервера."""
    try:
        location = _ssdp_find_igd(timeout=2.0)
        if not location:
            return
        info = _upnp_get_control_url(location)
        if not info:
            return
        control_url, service_type = info
        _upnp_soap(control_url, service_type, "DeletePortMapping", {
            "NewRemoteHost": "",
            "NewExternalPort": str(port),
            "NewProtocol": "TCP",
        })
    except Exception:
        pass


def upnp_probe() -> tuple[bool, str]:
    """
    Быстрая проверка UPnP без открытия порта.
    Возвращает (ok, external_ip_or_error).
    """
    location = _ssdp_find_igd(timeout=3.0)
    if not location:
        return False, "Роутер с UPnP не найден. Включите UPnP в настройках роутера."
    info = _upnp_get_control_url(location)
    if not info:
        return False, "Роутер найден, но не удалось прочитать его описание."
    control_url, service_type = info
    try:
        resp = _upnp_soap(control_url, service_type, "GetExternalIPAddress", {})
        ext_ip = resp.get("NewExternalIPAddress", "")
        if ext_ip:
            return True, ext_ip
        return False, "Роутер найден, но не вернул внешний IP."
    except Exception as e:
        return False, f"Роутер найден, ошибка запроса IP: {e}"


# -----------------------------
# Константы / дефолты
# -----------------------------

DEFAULT_MODS_PATH = r"C:\Program Files (x86)\Steam\steamapps\common\7 Days to Die Dedicated Server\Mods"
DEFAULT_PORT = 8765

APPDATA_DIR = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "ModSyncServer"
CONFIG_PATH = APPDATA_DIR / "config.json"
DB_PATH = APPDATA_DIR / "server.sqlite"


# -----------------------------
# AppData / Config / DB
# -----------------------------

def ensure_appdata_dirs() -> None:
    APPDATA_DIR.mkdir(parents=True, exist_ok=True)


def read_config() -> dict:
    ensure_appdata_dirs()
    if CONFIG_PATH.exists():
        try:
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def write_config(cfg: dict) -> None:
    ensure_appdata_dirs()
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def db_connect() -> sqlite3.Connection:
    ensure_appdata_dirs()
    con = sqlite3.connect(DB_PATH)
    con.execute("PRAGMA journal_mode=WAL;")
    con.execute("PRAGMA synchronous=NORMAL;")
    return con



def resource_path(relative_path: str) -> str:
    """Путь к ресурсам — работает и в .py и в PyInstaller .exe."""
    import sys, os
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return os.path.join(base, relative_path)

def db_init() -> None:
    con = db_connect()
    try:
        con.execute("""
        CREATE TABLE IF NOT EXISTS clients (
            steamid TEXT PRIMARY KEY,
            last_seen INTEGER NOT NULL DEFAULT 0,
            last_ip TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'UNKNOWN',
            build_id TEXT NOT NULL DEFAULT '',
            torrent_build_id TEXT NOT NULL DEFAULT ''
        );
        """)
        # Миграция: старая схема → новая
        for col in ("build_id TEXT NOT NULL DEFAULT ''",
                    "torrent_build_id TEXT NOT NULL DEFAULT ''",
                    "p2p_enabled INTEGER NOT NULL DEFAULT -1"):
            try:
                con.execute(f"ALTER TABLE clients ADD COLUMN {col}")
            except Exception:
                pass
        for old_col in ("bytes_sent_total", "last_client_manifest_hash", "last_server_manifest_hash"):
            try:
                con.execute(f"ALTER TABLE clients DROP COLUMN {old_col}")
            except Exception:
                pass
        con.execute("""
        CREATE TABLE IF NOT EXISTS allowed_steamids (
            steamid TEXT PRIMARY KEY,
            updated_at INTEGER NOT NULL DEFAULT 0
        );
        """)
        con.execute("""
        CREATE TABLE IF NOT EXISTS blacklist (
            steamid TEXT PRIMARY KEY,
            added_at INTEGER NOT NULL DEFAULT 0,
            reason  TEXT NOT NULL DEFAULT ''
        );
        """)
        con.commit()
    finally:
        con.close()


def db_touch_client(steamid: str, ip: str, build_id: str = "", kind: str = "manifest") -> None:
    if not steamid:
        return
    now = int(time.time())
    con = db_connect()
    try:
        if kind == "torrent":
            con.execute("""
            INSERT INTO clients (steamid, last_seen, last_ip, status, build_id, torrent_build_id)
            VALUES (?, ?, ?, '', '', ?)
            ON CONFLICT(steamid) DO UPDATE SET
                last_seen=excluded.last_seen,
                last_ip=excluded.last_ip,
                torrent_build_id=excluded.torrent_build_id;
            """, (steamid, now, ip, build_id))
        else:
            con.execute("""
            INSERT INTO clients (steamid, last_seen, last_ip, status, build_id, torrent_build_id)
            VALUES (?, ?, ?, '', ?, '')
            ON CONFLICT(steamid) DO UPDATE SET
                last_seen=excluded.last_seen,
                last_ip=excluded.last_ip,
                build_id=excluded.build_id;
            """, (steamid, now, ip, build_id))
        con.commit()
    finally:
        con.close()



def db_set_client_p2p(steamid: str, ip: str, p2p_enabled: int) -> None:
    if not steamid:
        return
    now = int(time.time())
    con = db_connect()
    try:
        con.execute("""
        INSERT INTO clients (steamid, last_seen, last_ip, status, build_id, torrent_build_id, p2p_enabled)
        VALUES (?, ?, ?, '', '', '', ?)
        ON CONFLICT(steamid) DO UPDATE SET
            last_seen=excluded.last_seen,
            last_ip=excluded.last_ip,
            p2p_enabled=excluded.p2p_enabled;
        """, (steamid, now, ip, p2p_enabled))
        con.commit()
    finally:
        con.close()


def db_list_clients(limit: int = 500) -> list[dict]:
    con = db_connect()
    try:
        cur = con.execute("""
            SELECT steamid, last_seen, last_ip, status, build_id, torrent_build_id,
                   COALESCE(p2p_enabled, -1)
            FROM clients
            ORDER BY last_seen DESC
            LIMIT ?;
        """, (int(limit),))
        rows = cur.fetchall()
        return [{"steamid": r[0], "last_seen": r[1], "last_ip": r[2],
                 "status": r[3], "build_id": r[4], "torrent_build_id": r[5],
                 "p2p_enabled": r[6]} for r in rows]
    finally:
        con.close()

def db_list_allowed_steamids(limit: int = 5000) -> list[str]:
    con = db_connect()
    try:
        cur = con.execute("""
            SELECT steamid
              FROM allowed_steamids
             ORDER BY steamid ASC
             LIMIT ?;
        """, (int(limit),))
        return [r[0] for r in cur.fetchall()]
    finally:
        con.close()

def db_replace_allowed_steamids(steamids: list[str], updated_at: int) -> None:
    con = db_connect()
    try:
        con.execute("DELETE FROM allowed_steamids;")
        con.executemany(
            "INSERT INTO allowed_steamids (steamid, updated_at) VALUES (?, ?);",
            [(s, int(updated_at)) for s in steamids]
        )
        con.commit()
    finally:
        con.close()


def db_is_allowed_steamid(steamid: str) -> bool:
    if not steamid:
        return False
    con = db_connect()
    try:
        cur = con.execute("SELECT 1 FROM allowed_steamids WHERE steamid = ? LIMIT 1;", (steamid,))
        return cur.fetchone() is not None
    finally:
        con.close()


def db_allowed_stats() -> dict:
    con = db_connect()
    try:
        cur = con.execute("SELECT COUNT(*) FROM allowed_steamids;")
        count = int(cur.fetchone()[0])
        cur2 = con.execute("SELECT MAX(updated_at) FROM allowed_steamids;")
        last = cur2.fetchone()[0]
        last = int(last) if last is not None else 0
        return {"count": count, "updated_at": last}
    finally:
        con.close()

# -----------------------------
# Порт / сеть
# -----------------------------

def is_port_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def pick_port(host: str, preferred: int) -> int:
    candidates = [preferred, preferred + 1, preferred + 2, preferred + 3, preferred + 4]
    for p in candidates:
        if is_port_free(host, p):
            return p
    for p in range(20000, 21000):
        if is_port_free(host, p):
            return p
    return preferred


# -----------------------------
# Хэши / манифест
# -----------------------------

def sha256_file(path: Path) -> str:
    h = sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def compute_mod_hash(mod_dir: Path) -> tuple[str, int, int]:
    files = []
    for p in mod_dir.rglob("*"):
        if p.is_file():
            rel = p.relative_to(mod_dir).as_posix().lower()
            files.append((rel, p))
    files.sort(key=lambda x: x[0])

    h = sha256()
    total_size = 0
    files_count = 0

    for rel, p in files:
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        with p.open("rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        total_size += p.stat().st_size
        files_count += 1

    return h.hexdigest(), total_size, files_count


def build_manifest(mods_root: Path, tracked_mods: set[str] | None = None) -> dict:
    now_ts = int(time.time())
    mods_list = []

    if not mods_root.exists() or not mods_root.is_dir():
        manifest = {
            "manifest_version": 1,
            "generated_at": now_ts,
            "mods_root": str(mods_root),
            "mods": [],
            "note": "Mods path not found or not a directory"
        }
        manifest["manifest_hash"] = sha256(json.dumps(manifest, sort_keys=True).encode("utf-8")).hexdigest()
        return manifest

    for entry in mods_root.iterdir():
        if not entry.is_dir():
            continue
        modinfo = entry / "ModInfo.xml"
        if not modinfo.exists():
            continue

        mod_id = entry.name

        if tracked_mods is not None and mod_id not in tracked_mods:
            continue

        try:
            mod_hash, size_bytes, files_count = compute_mod_hash(entry)
        except Exception:
            mod_hash, size_bytes, files_count = "ERROR", 0, 0

        try:
            modinfo_hash = sha256_file(modinfo)
        except Exception:
            modinfo_hash = "ERROR"

        mods_list.append({
            "id": mod_id,
            "hash": mod_hash,
            "size_bytes": size_bytes,
            "files_count": files_count,
            "modinfo_hash": modinfo_hash,
        })

    mods_list.sort(key=lambda x: x["id"].lower())

    manifest = {
        "manifest_version": 1,
        "generated_at": now_ts,
        "mods_root": str(mods_root),
        "mods": mods_list,
    }
    manifest["manifest_hash"] = sha256(json.dumps(manifest, sort_keys=True).encode("utf-8")).hexdigest()
    return manifest


def discover_mod_ids(mods_root: Path) -> list[str]:
    """
    Возвращает список всех ModName, где есть Mods/<ModName>/ModInfo.xml
    """
    out = []
    if not mods_root.exists() or not mods_root.is_dir():
        return out

    for entry in mods_root.iterdir():
        if entry.is_dir() and (entry / "ModInfo.xml").exists():
            out.append(entry.name)

    out.sort(key=lambda x: x.lower())
    return out


# -----------------------------
# Autoruns defs
# -----------------------------

def _task_name_for_port(port: int) -> str:
    return f"ModSync_{port}"


def _build_task_command() -> str:
    """
    Что запускать в планировщике:
      - если упаковано в EXE (PyInstaller): запускаем sys.executable
      - иначе: запускаем python.exe + путь до server_web/main.py
    """
    exe = Path(sys.executable).resolve()
    if getattr(sys, "frozen", False):
        # уже EXE
        return f'"{exe}"'
    else:
        script = Path(getattr(sys.modules.get('__main__'), '__file__', '') or sys.argv[0]).resolve()
        return f'"{exe}" "{script}"'


_AUTOSTART_REG_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def task_exists(task_name: str) -> bool:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _AUTOSTART_REG_KEY) as k:
            winreg.QueryValueEx(k, task_name)
            return True
    except FileNotFoundError:
        return False


def create_autostart_task(task_name: str, command: str) -> tuple[bool, str]:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _AUTOSTART_REG_KEY,
                            access=winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, task_name, 0, winreg.REG_SZ, command)
        return True, "ok"
    except Exception as e:
        return False, str(e)


def delete_autostart_task(task_name: str) -> tuple[bool, str]:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _AUTOSTART_REG_KEY,
                            access=winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, task_name)
        return True, "ok"
    except FileNotFoundError:
        return True, "ok"
    except Exception as e:
        return False, str(e)

# -----------------------------
def db_blacklist_add(steamid: str, reason: str = "") -> None:
    con = db_connect()
    try:
        con.execute(
            "INSERT OR REPLACE INTO blacklist (steamid, added_at, reason) VALUES (?, ?, ?)",
            (steamid, int(time.time()), reason)
        )
        con.commit()
    finally:
        con.close()


def db_blacklist_remove(steamid: str) -> None:
    con = db_connect()
    try:
        con.execute("DELETE FROM blacklist WHERE steamid=?", (steamid,))
        con.commit()
    finally:
        con.close()


def db_blacklist_contains(steamid: str) -> bool:
    con = db_connect()
    try:
        row = con.execute("SELECT 1 FROM blacklist WHERE steamid=?", (steamid,)).fetchone()
        return row is not None
    finally:
        con.close()


def db_blacklist_list() -> list[dict]:
    con = db_connect()
    try:
        rows = con.execute(
            "SELECT steamid, added_at, reason FROM blacklist ORDER BY added_at DESC"
        ).fetchall()
        return [{"steamid": r[0], "added_at": r[1], "reason": r[2]} for r in rows]
    finally:
        con.close()


# Cache utils
# -----------------------------

DEFAULT_GAME_PORT = 26900


def _parse_serverconfig(cfg_path: Path) -> dict | None:
    """Читает свойства serverconfig.xml в словарь {имя: значение}."""
    import xml.etree.ElementTree as ET
    try:
        root = ET.parse(cfg_path).getroot()
    except Exception:
        return None
    return {prop.get("name"): (prop.get("value") or "").strip()
            for prop in root.iter("property") if prop.get("name")}


def read_serverconfig_props(mods_path: str, explicit_path: str = "") -> dict:
    """
    Данные сервера для лаунчера клиентов: имя, игровой порт, EAC, наличие пароля.
    Ищет явно выбранный serverconfig.xml, затем рядом с папкой Mods.
    Сам пароль наружу не отдаётся — только признак, что он задан.
    """
    candidates = []
    if explicit_path:
        candidates.append(Path(explicit_path))
    if mods_path:
        candidates += [
            Path(mods_path).parent / "serverconfig.xml",
            Path(mods_path).parent.parent / "serverconfig.xml",
        ]
    for cfg_path in candidates:
        if not cfg_path.exists():
            continue
        props = _parse_serverconfig(cfg_path)
        if props is None:
            continue
        try:
            game_port = int(props.get("ServerPort") or DEFAULT_GAME_PORT)
        except ValueError:
            game_port = DEFAULT_GAME_PORT
        return {
            "found": True,
            "path": str(cfg_path),
            "server_name": props.get("ServerName", ""),
            "game_port": game_port,
            "eac": props.get("EACEnabled", "true").lower() == "true",
            "has_password": bool(props.get("ServerPassword", "")),
        }
    return {"found": False, "path": "", "server_name": "",
            "game_port": DEFAULT_GAME_PORT, "eac": True, "has_password": False}


def read_server_name_from_config(mods_path: str, explicit_path: str = "") -> str | None:
    """Ищет serverconfig.xml рядом с папкой Mods и возвращает значение ServerName."""
    return read_serverconfig_props(mods_path, explicit_path)["server_name"] or None


def human_bytes(n: int) -> str:
    units = ["B", "KB", "MB", "GB", "TB"]
    x = float(max(n, 0))
    i = 0
    while x >= 1024 and i < len(units) - 1:
        x /= 1024
        i += 1
    if i == 0:
        return f"{int(x)} {units[i]}"
    return f"{x:.2f} {units[i]}"


def fetch_allowed_steamids_from_site(auth_url: str, auth_key: str, timeout_sec: int = 6) -> dict:
    """
    Дёргает твой сайт: GET /api/modsync/allowed_steamids
    Header: X-ModSync-Key: <auth_key>
    Возвращает dict: {"ok": True/False, "steamids": [...], "updated_at": int, "error": "..."}
    """
    if not auth_url:
        return {"ok": False, "error": "auth_url is empty"}

    req = urllib.request.Request(auth_url, method="GET")
    if auth_key:
        req.add_header("X-ModSync-Key", auth_key)

    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            raw = resp.read()
            data = json.loads(raw.decode("utf-8", errors="replace"))
            if not isinstance(data, dict) or not data.get("ok"):
                return {"ok": False, "error": f"bad response: {data}"}

            steamids = data.get("steamids", [])
            updated_at = int(data.get("updated_at", int(time.time())))

            # нормализуем
            if not isinstance(steamids, list):
                return {"ok": False, "error": "steamids is not a list"}
            steamids = [str(x).strip() for x in steamids if str(x).strip()]

            return {"ok": True, "steamids": steamids, "updated_at": updated_at}
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": f"HTTP {e.code}: {e.reason}"}
    except urllib.error.URLError as e:
        return {"ok": False, "error": f"URL error: {e.reason}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}

# -----------------------------
# Состояние / Bridges
# -----------------------------

@dataclass
class ServerState:
    manifest: dict
    lock: threading.Lock = field(default_factory=threading.Lock)
    cache_cfg: dict = field(default_factory=dict)
    tracked_mods: set[str] = field(default_factory=set)
    v2: object = None                # modsync_v2.V2State
    publish_trigger: object = None   # колбэк ServerWindow.trigger_publish
    external_ip: str = ""            # внешний IP сервера (заполняется после старта)

    def get_manifest(self) -> dict:
        with self.lock:
            return self.manifest

    def set_manifest(self, m: dict) -> None:
        with self.lock:
            self.manifest = m

    def get_mods_root(self) -> Path:
        m = self.get_manifest()
        return Path(m.get("mods_root", DEFAULT_MODS_PATH))

class _Signal:
    """Замена сигнала Qt: хранит подписчиков и зовёт их в том же потоке."""

    def __init__(self):
        self._subs = []

    def connect(self, fn):
        self._subs.append(fn)

    def emit(self, *args):
        for fn in list(self._subs):
            try:
                fn(*args)
            except Exception:
                pass


class LogBridge:
    """Совместим с прежним LogBridge: ядро пишет в log_signal.emit(msg)."""

    def __init__(self):
        self.log_signal = _Signal()


# -----------------------------
# HTTP handler
# -----------------------------

class ApiHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    state: ServerState = None
    log: LogBridge = None

    def _log(self, msg: str) -> None:
        if self.log:
            self.log.log_signal.emit(msg)

    def _send_json(self, data: dict, code: int = 200) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _get_client_ip(self) -> str:
        return self.client_address[0] if self.client_address else ""

    def _get_cfg(self) -> dict:
        # state.cache_cfg уже есть; добавим сюда auth_cfg
        # хранится в state.cache_cfg["auth"] (мы добавим в GUI/State)
        return self.state.cache_cfg.get("auth", {})

    def require_auth(self, steamid: str) -> tuple[bool, str]:
        """
        Режим Open:      принимаем любой непустой steamid, если не в blacklist
        Режим Whitelist: текущее поведение с внешним эндпоинтом
        Blacklist проверяется в обоих режимах всегда.
        """
        cfg = self._get_cfg()

        if not steamid:
            return False, "steamid is required"

        # Blacklist — проверяем всегда, в любом режиме
        if db_blacklist_contains(steamid):
            return False, "steamid is blacklisted"

        auth_mode = str(cfg.get("auth_mode", "whitelist")).strip().lower()

        # ── OPEN MODE ──────────────────────────────────────
        if auth_mode == "open":
            return True, "open mode"

        # ── WHITELIST MODE ─────────────────────────────────
        fail_open = bool(cfg.get("auth_fail_open", False))

        if db_is_allowed_steamid(steamid):
            return True, "ok"

        auth_url = str(cfg.get("auth_url", "")).strip()
        auth_key = str(cfg.get("auth_key", "")).strip()

        r = fetch_allowed_steamids_from_site(auth_url, auth_key)
        if r.get("ok"):
            db_replace_allowed_steamids(r["steamids"], int(r["updated_at"]))
            if db_is_allowed_steamid(steamid):
                return True, "ok_after_refresh"
            return False, "steamid not allowed"
        else:
            if fail_open:
                return True, f"fail_open ({r.get('error')})"
            return False, f"auth refresh failed: {r.get('error')}"

    def log_message(self, fmt, *args):
        msg = fmt % args
        # /announce шумит каждые 30 мин от каждого пира — отправляем в TRACKER (приглушённый цвет)
        if "/announce" in self.path:
            self._log(f"[TRACKER] {self.address_string()} - {msg}")
        else:
            self._log(f"[HTTP] {self.address_string()} - {msg}")

    def do_GET(self):
        parsed = urlparse(self.path)

        if self.state.v2 is not None:
            if modsync_v2.handle_v2_get(
                self, parsed, self.state.v2,
                self.state.get_mods_root(), self.require_auth,
                touch_client_cb=lambda sid, ip, kind="manifest": db_touch_client(
                    sid, ip,
                    (self.state.v2.build.snapshot().get("build_id", "") if self.state.v2 else ""),
                    kind,
                ),
            ):
                return

        self._send_json({"ok": False, "error": "Not found"}, code=404)

    def do_POST(self):
        parsed = urlparse(self.path)

        if parsed.path == "/api/v2/heartbeat":
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length)) if length else {}
                steamid = str(body.get("steamid", "")).strip()
                p2p = int(bool(body.get("p2p", False)))
                bt_port = int(body.get("bt_port", 0))
                ip = self._get_client_ip()
                if steamid:
                    db_set_client_p2p(steamid, ip, p2p)
                # Если клиент на LAN и сообщил BT-порт — регистрируем его внешний адрес
                if (bt_port > 0 and modsync_v2._is_private_ip(ip)
                        and self.state.external_ip
                        and self.state.v2 is not None):
                    self.state.v2.tracker.set_peer_external(
                        ip, bt_port, self.state.external_ip, bt_port)
                self._send_json({"ok": True})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, code=400)
            return

        if self.state.v2 is not None and self.state.publish_trigger is not None:
            if modsync_v2.handle_v2_post(self, parsed, self.state.v2,
                                          self.state.publish_trigger):
                return

        self._send_json({"ok": False, "error": "Not found"}, code=404)


class QuietHTTPServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


class HttpServerThread(threading.Thread):
    def __init__(self, host: str, port: int, state: ServerState, log: LogBridge):
        super().__init__(daemon=True)
        self.host = host
        self.port = port
        self.state = state
        self.log = log
        self.httpd: QuietHTTPServer | None = None

    def run(self):
        try:
            self.httpd = QuietHTTPServer((self.host, self.port), ApiHandler)
            # Disable Nagle's algorithm — send data immediately without buffering
            self.httpd.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            # Increase send buffer to 8 MB for fast file transfers
            self.httpd.socket.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8 * 1024 * 1024)
            self.httpd.RequestHandlerClass.state = self.state
            self.httpd.RequestHandlerClass.log = self.log
            self.log.log_signal.emit(f"[SERVER] HTTP server started on http://{self.host}:{self.port}")
            self.httpd.serve_forever(poll_interval=0.1)  # was 0.5 — faster connection acceptance
        except Exception as e:
            self.log.log_signal.emit(f"[SERVER] ERROR: {e}")

    def stop(self):
        if self.httpd:
            self.log.log_signal.emit("[SERVER] Stopping HTTP server...")
            self.httpd.shutdown()
            self.httpd.server_close()
            self.log.log_signal.emit("[SERVER] HTTP server stopped.")


