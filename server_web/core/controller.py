"""
Контроллер ModSync Server: логика прежнего окна ServerWindow без виджетов.
Состояние отдаётся в интерфейс событиями через EventBus.
"""
import json
import os
import socket
import subprocess
import threading
import time
import urllib.request
import webbrowser
from hashlib import sha256
from pathlib import Path

import modsync_v2

from . import backend as B
from .events import EventBus, OneShotTimer, RepeatingTimer, run_async
from .i18n import tr
from .watcher import ModsWatcher, top_level_mod

RESTART_WATCH_INTERVAL_SEC = 30
CLIENTS_REFRESH_SEC = 3
V2_TICK_SEC = 2
AUTH_TICK_SEC = 3600
RESCAN_DEBOUNCE_SEC = 1.5


class ServerController:
    def __init__(self, bus: EventBus):
        self.bus = bus
        B.ensure_appdata_dirs()
        B.db_init()
        self.cfg = B.read_config()
        self.lang = self.cfg.get("lang", "ru")

        mods_path = self.cfg.get("mods_path", B.DEFAULT_MODS_PATH)
        mods_root = Path(mods_path)
        tracked = self.cfg.get("tracked_mods", None)
        if tracked is None:
            tracked_set = set(B.discover_mod_ids(mods_root))  # мягкий дефолт: все найденные
        else:
            tracked_set = {str(x).strip() for x in tracked if str(x).strip()}

        self.state = B.ServerState(
            manifest=B.build_manifest(mods_root, tracked_set),
            cache_cfg={"auth": {
                "auth_url": self.cfg.get("auth_url", ""),
                "auth_key": self.cfg.get("auth_key", ""),
                "auth_refresh_hours": int(self.cfg.get("auth_refresh_hours", 24)),
                "auth_fail_open": bool(self.cfg.get("auth_fail_open", False)),
                "auth_mode": self.cfg.get("auth_mode", "whitelist"),
            }},
            tracked_mods=tracked_set,
        )
        self.state.v2 = modsync_v2.V2State(B.APPDATA_DIR)
        self.state.publish_trigger = self.trigger_publish

        # лог ядра (HTTP-сервер, публикация) идёт в ту же шину
        self.log_bridge = B.LogBridge()
        self.log_bridge.log_signal.connect(self.log)

        self.http_thread: B.HttpServerThread | None = None
        self.host = "0.0.0.0"
        self.port = int(self.cfg.get("port", B.DEFAULT_PORT))
        self.lan_ip = ""
        self.running_ip = ""
        self.external_ip = ""

        self.ms_client: modsync_v2.MasterClient | None = None
        self.ms_status = {"state": "off"}

        self.upnp_enabled = bool(self.cfg.get("upnp_enabled", False))
        self.upnp_failed = False
        self.upnp_port: int | None = None
        self.upnp_status = {"state": "on" if self.upnp_enabled else "off"}

        self.publish_thread: threading.Thread | None = None
        self.publish_pct = -1
        self.scanning = False
        self.gh = {"state": "checking"}

        # автопубликация: адаптивная задержка
        self._fs_events: list[float] = []
        self._pending_since: float | None = None
        self._mass_mode = False
        self._fs_lock = threading.Lock()

        # размер и mtime файлов отслеживаемых модов на момент скана или публикации.
        # Публикация и раздача открывают файлы через жёсткие ссылки снимка, и Windows
        # присылает события без реальных правок — без этой сверки автопубликация шла по кругу.
        self._fs_baseline: dict[str, tuple[int, int]] = {}
        self._known_tops: set[str] = set()
        self._baseline_lock = threading.Lock()

        self.watcher = ModsWatcher(self.on_fs_changed, self.log)
        self.rescan_timer = OneShotTimer(self.scan, "rescan", bus)
        self.auto_pub_timer = OneShotTimer(self._on_auto_pub_fire, "auto-publish", bus)
        self.restart_pub_timer = OneShotTimer(self._on_restart_republish, "restart-publish", bus)

        self.clients_timer = RepeatingTimer(CLIENTS_REFRESH_SEC, self.push_clients, "clients", bus)
        self.v2_timer = RepeatingTimer(V2_TICK_SEC, self.on_v2_tick, "v2-tick", bus)
        self.auth_timer = RepeatingTimer(AUTH_TICK_SEC, self.on_auth_tick, "auth", bus)
        self.restart_timer = RepeatingTimer(RESTART_WATCH_INTERVAL_SEC, self._check_server_restart,
                                            "restart-watch", bus)
        self._restart_watch_pid: int | None = None

        self._last_clients_json = ""
        self._refresh_baseline()

    # ------------------------------------------------------------------
    # общее
    # ------------------------------------------------------------------

    def tr(self, key: str, **kwargs) -> str:
        return tr(self.lang, key, **kwargs)

    def log(self, msg: str) -> None:
        self.bus.log(msg)

    def save_config(self, **patch) -> None:
        """Слияние, а не перезапись: прежний save_config терял посторонние ключи."""
        self.cfg.update(patch)
        self.cfg["tracked_mods"] = sorted(self.state.tracked_mods, key=str.lower)
        self.cfg["auth_url"] = self.state.cache_cfg["auth"].get("auth_url", "")
        self.cfg["auth_key"] = self.state.cache_cfg["auth"].get("auth_key", "")
        self.cfg["auth_mode"] = self.state.cache_cfg["auth"].get("auth_mode", "whitelist")
        self.cfg["port"] = self.port
        self.cfg["lang"] = self.lang
        self.cfg.setdefault("auto_start_server", True)
        B.write_config(self.cfg)

    @property
    def mods_root(self) -> Path:
        return Path(self.cfg.get("mods_path", "") or B.DEFAULT_MODS_PATH)

    @property
    def running(self) -> bool:
        return self.http_thread is not None

    def is_whitelist_mode(self) -> bool:
        return self.state.cache_cfg["auth"].get("auth_mode", "whitelist") == "whitelist"

    # ------------------------------------------------------------------
    # снимок состояния
    # ------------------------------------------------------------------

    def settings_dict(self) -> dict:
        sc = B.read_serverconfig_props(self.cfg.get("mods_path", ""), self.cfg.get("serverconfig_path", ""))
        auth = self.state.cache_cfg["auth"]
        return {
            "mods_path": self.cfg.get("mods_path", B.DEFAULT_MODS_PATH),
            "server_name": self.cfg.get("server_name", ""),
            "server_name_auto": sc["server_name"],
            "serverconfig_path": sc["path"],
            "port": self.port,
            "auto_port": bool(self.cfg.get("auto_port", False)),
            "game_port_override": self.cfg.get("game_port_override", "") or "",
            "game_port_auto": sc["game_port"],
            "eac": sc["eac"],
            "has_password": sc["has_password"],
            "autostart": B.task_exists(B._task_name_for_port(self.port)),
            "upnp_enabled": self.upnp_enabled,
            "ms_listing": bool(self.cfg.get("ms_listing", False)),
            "auto_publish": bool(self.cfg.get("auto_publish", False)),
            "restart_watch": bool(self.cfg.get("restart_watch", False)),
            "restart_publish_delay": self.restart_delay(),
            "exclude_patterns": self.exclude_patterns,
            "exclude_patterns_default": list(modsync_v2.DEFAULT_EXCLUDE_PATTERNS),
            "keep_local": self.keep_local,
            "keep_local_published": self.keep_local_published(),
            "auth_mode": auth.get("auth_mode", "whitelist"),
            "auth_url": auth.get("auth_url", ""),
            "auth_key_set": bool(auth.get("auth_key", "")),
            "auth_refresh_hours": int(auth.get("auth_refresh_hours", 24)),
            "lang": self.lang,
        }

    def server_status(self) -> dict:
        return {
            "running": self.running,
            "lan": self.running_ip,
            "external": f"{self.external_ip}:{self.port}" if self.running and self.external_ip else "",
            "port": self.port,
            "torrent_port": self.port + 1,
        }

    def build_status(self) -> dict:
        s = self.state.v2.build.snapshot()
        eng = self.state.v2.engine
        seed = {}
        if eng is not None:
            st = eng.stats()
            if st.get("active"):
                seed = {"peers": st["peers"], "uploaded_mb": st["total_upload"] / (1024 * 1024),
                        "rate_kb": st["upload_rate"] / 1024}
        return {
            "publishing": bool(s.get("publishing")),
            "has_published": bool(s.get("has_published")),
            "dirty": bool(s.get("draft_dirty")),
            "build_id": s.get("build_id", ""),
            "file_count": s.get("file_count", 0),
            "progress": self.publish_pct,
            "seed": seed,
        }

    def snapshot(self) -> dict:
        return {
            "version": B.APP_VERSION,
            "lang": self.lang,
            "settings": self.settings_dict(),
            "status": self.server_status(),
            "build": self.build_status(),
            "ms": self.ms_status,
            "upnp": self.upnp_status,
            "mods": self.mods_rows(),
            "clients": self.clients_rows(),
            "whitelist": self.whitelist_info(),
            "blacklist": self.blacklist_rows(),
            "gh": self.gh,
            "appdata": str(B.APPDATA_DIR),
        }

    def push_settings(self) -> None:
        self.bus.emit("settings", self.settings_dict())

    def push_status(self) -> None:
        self.bus.emit("status", self.server_status())

    # ------------------------------------------------------------------
    # запуск приложения
    # ------------------------------------------------------------------

    def start(self) -> None:
        self.log(f"[APP] ModSync Server v{B.APP_VERSION}")
        self.log(f"[APP] Config: {B.CONFIG_PATH}")
        self.log(f"[APP] DB:     {B.DB_PATH}")
        self.watcher.watch(self.mods_root)
        self.clients_timer.start()
        self.v2_timer.start()
        self.auth_timer.start()
        run_async(self.check_github_release, name="gh-check", bus=self.bus)
        if self.upnp_enabled:
            self.upnp_status = {"state": "probing"}
            self.bus.emit("upnp", self.upnp_status)
            run_async(self._upnp_probe_bg, name="upnp-probe", bus=self.bus)
        if bool(self.cfg.get("restart_watch", False)):
            self._start_restart_watch()
        if bool(self.cfg.get("auto_start_server", True)):
            self.start_server()

    def shutdown(self) -> None:
        """Выход из приложения: мастер-сервер узнаёт об уходе в оффлайн до остановки."""
        self._stop_restart_watch()
        for t in (self.clients_timer, self.v2_timer, self.auth_timer):
            t.stop()
        for t in (self.rescan_timer, self.auto_pub_timer, self.restart_pub_timer):
            t.stop()
        self.watcher.stop()
        if self.ms_client is not None:
            try:
                self.ms_client.send_offline()
            except Exception:
                pass
        try:
            self.stop_server()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # сервер: старт и стоп
    # ------------------------------------------------------------------

    def start_server(self) -> dict:
        if self.running:
            return {"ok": True}
        port = self.port
        if not B.is_port_free("0.0.0.0", port):
            chosen = B.pick_port("0.0.0.0", port)
            if chosen == port:
                msg = f"Port {port} is busy and no free port found"
                self.bus.error(msg)
                return {"ok": False, "error": msg}
            self.log(f"[PORT] Port {port} is busy. Auto-chosen {chosen}.")
            self.port = port = chosen

        self.scan()

        self.http_thread = B.HttpServerThread("0.0.0.0", port, self.state, self.log_bridge)
        self.http_thread.start()

        try:
            real_ip = socket.gethostbyname(socket.gethostname())
        except Exception:
            real_ip = "127.0.0.1"
        self.lan_ip = real_ip
        self.running_ip = f"{real_ip}:{port}"
        t_port = port + 1
        self.log(f"[APP] Server started on {self.running_ip} (torrent port: {t_port})")

        run_async(self._fetch_external_ip_bg, port, name="ext-ip", bus=self.bus)

        if self.upnp_enabled and not self.upnp_failed:
            self._do_upnp_open(port)

        try:
            eng = self.state.v2.ensure_engine(t_port, log_cb=self.log)
            tor = self.state.v2.build.get_torrent()
            snap_root = self.state.v2.build.get_snapshot_save_root()
            if tor is not None and snap_root is not None:
                eng.seed_from(tor, snap_root)
            else:
                self.log("[V2] Нет опубликованной сборки — нажми «Опубликовать»")
            if self.upnp_enabled and not self.upnp_failed:
                self._do_upnp_open(t_port)
        except Exception as e:
            self.log(f"[V2] Движок не запустился: {e}")

        self._ms_start()

        if bool(self.cfg.get("auto_publish", False)):
            threading.Timer(3.0, self.trigger_publish).start()

        self.save_config()
        self.push_status()
        self.push_settings()
        return {"ok": True}

    def stop_server(self) -> dict:
        if not self.running:
            return {"ok": True}
        self.http_thread.stop()
        self.http_thread = None
        if self.state.v2.engine is not None:
            self.state.v2.engine.stop()
        self.running_ip = ""
        self.external_ip = ""
        self.log("[APP] Server stopped.")

        if self.ms_client is not None:
            self.ms_client.stop()
            self.ms_client = None
        self.ms_status = {"state": "off" if not self.cfg.get("ms_listing") else "stopped"}
        self.bus.emit("ms", self.ms_status)

        if self.upnp_port is not None:
            run_async(B.upnp_remove_port, self.upnp_port, name="upnp-remove", bus=self.bus)
            self.upnp_port = None
            self.log(self.tr("upnp_removed"))
            self.upnp_failed = False
            self.upnp_status = {"state": "on"}
            self.bus.emit("upnp", self.upnp_status)
            self.save_config(upnp_failed=False)

        self.push_status()
        return {"ok": True}

    def _fetch_external_ip_bg(self, port: int) -> None:
        try:
            req = urllib.request.Request("https://api.ipify.org",
                                         headers={"User-Agent": f"ModSync/{B.APP_VERSION}"})
            with urllib.request.urlopen(req, timeout=6) as resp:
                ext_ip = resp.read().decode().strip()
            if not ext_ip:
                return
            self.external_ip = ext_ip
            self.state.external_ip = ext_ip
            self.state.v2.external_ip = ext_ip
            if self.state.v2.engine is not None:
                self.state.v2.engine.set_announce_ip(ext_ip)
            self.log(self.tr("log_ext_ip", ip=ext_ip))
            self.push_status()
        except Exception as e:
            self.log(f"[APP] External IP fetch failed: {e}")

    # ------------------------------------------------------------------
    # настройки сервера
    # ------------------------------------------------------------------

    def set_mods_path(self, path: str) -> dict:
        path = (path or "").strip()
        self.cfg["mods_path"] = path
        auto = B.read_server_name_from_config(path)
        if auto and not self.cfg.get("server_name", "").strip():
            self.cfg["server_name"] = auto
        self.save_config()
        self.watcher.watch(self.mods_root)
        self.scan()
        self.push_settings()
        return self.settings_dict()

    def set_server_name(self, name: str) -> None:
        self.save_config(server_name=(name or "").strip()[:128])

    def set_serverconfig(self, path: str) -> dict:
        props = B._parse_serverconfig(Path(path))
        if props is None:
            return {"ok": False, "error": self.tr("err_serverconfig_read")}
        self.cfg["serverconfig_path"] = path
        name = props.get("ServerName", "")
        if name:
            self.cfg["server_name"] = name
        self.save_config()
        self._ms_heartbeat()
        self.push_settings()
        return {"ok": True, "name_found": bool(name)}

    def set_port(self, port) -> dict:
        if self.running:
            return {"ok": False, "error": self.tr("err_stop_first")}
        try:
            port = int(port)
            if not 0 < port < 65536:
                raise ValueError
        except (TypeError, ValueError):
            return {"ok": False, "error": self.tr("err_port_number")}
        self.port = port
        self.save_config()
        self.push_settings()
        return {"ok": True}

    def set_auto_port(self, on: bool) -> dict:
        if self.running:
            return {"ok": False, "error": self.tr("err_stop_first")}
        if on:
            chosen = B.pick_port("0.0.0.0", self.port)
            self.port = chosen
            self.log(f"[PORT] Auto: selected free port {chosen}")
        self.save_config(auto_port=bool(on))
        self.push_settings()
        return {"ok": True}

    def set_game_port_override(self, value) -> dict:
        text = str(value or "").strip()
        if text and not (text.isdigit() and 0 < int(text) < 65536):
            return {"ok": False, "error": self.tr("err_port_number")}
        self.save_config(game_port_override=int(text) if text else "")
        self._ms_heartbeat()
        self.push_settings()
        return {"ok": True}

    def game_info(self) -> dict:
        """Игровой порт, EAC и пароль для мастер-сервера. Зовётся из потока heartbeat."""
        props = B.read_serverconfig_props(self.cfg.get("mods_path", ""), self.cfg.get("serverconfig_path", ""))
        override = str(self.cfg.get("game_port_override", "") or "")
        if override.isdigit() and 0 < int(override) < 65536:
            props["game_port"] = int(override)
        return {"game_port": props["game_port"], "eac": props["eac"], "has_password": props["has_password"]}

    def set_autostart(self, on: bool) -> dict:
        tn = B._task_name_for_port(self.port)
        if on:
            cmd = B._build_task_command()
            ok, msg = B.create_autostart_task(tn, cmd)
            self.log(f"[AUTOSTART] Installed task: {tn} -> {cmd}" if ok else f"[AUTOSTART] ERROR install: {msg}")
        else:
            ok, msg = B.delete_autostart_task(tn)
            self.log(f"[AUTOSTART] Removed task: {tn}" if ok else f"[AUTOSTART] ERROR remove: {msg}")
        if not ok:
            self.bus.error(msg)
        self.push_settings()
        return {"ok": ok}

    def set_lang(self, lang: str) -> None:
        self.lang = "en" if lang == "en" else "ru"
        self.save_config()

    # ------------------------------------------------------------------
    # UPnP
    # ------------------------------------------------------------------

    def set_upnp(self, on: bool) -> None:
        self.upnp_enabled = bool(on)
        self.upnp_failed = False
        if on:
            self.log(self.tr("upnp_enabled_log"))
            self.upnp_status = {"state": "probing"}
            run_async(self._upnp_probe_bg, name="upnp-probe", bus=self.bus)
        else:
            self.log(self.tr("upnp_disabled_log"))
            self.upnp_status = {"state": "off"}
        self.bus.emit("upnp", self.upnp_status)
        self.save_config(upnp_enabled=self.upnp_enabled, upnp_failed=False)

    def _upnp_probe_bg(self) -> None:
        ok, result = B.upnp_probe()
        if ok:
            self.log(f"[UPnP] ✅ Роутер найден, внешний IP: {result} — порт будет пробит при старте сервера")
            self.upnp_status = {"state": "ready", "ip": result}
        else:
            self.log(f"[UPnP] ⚠ {result}")
            self.upnp_status = {"state": "error", "message": result, "port": self.port}
            self.upnp_failed = True
            self.save_config(upnp_failed=True)
        self.bus.emit("upnp", self.upnp_status)

    def _do_upnp_open(self, port: int) -> None:
        self.log(self.tr("upnp_opening", port=port))

        def run():
            ok, result = B.upnp_add_port(port, log=self.log)
            if ok:
                self.upnp_port = port
                self.log(self.tr("upnp_ok", port=port, ip=result))
                self.log(self.tr("upnp_players", ip=result, port=port))
                self.upnp_status = {"state": "mapped", "ip": result, "port": port}
            else:
                self.upnp_port = None
                self.upnp_failed = True
                self.save_config(upnp_failed=True)
                self.log(self.tr("upnp_fail", reason=result))
                self.log(self.tr("upnp_manual", port=port))
                self.upnp_status = {"state": "failed", "message": result, "port": port}
            self.bus.emit("upnp", self.upnp_status)

        run_async(run, name="upnp-open", bus=self.bus)

    # ------------------------------------------------------------------
    # сканирование и выбор модов
    # ------------------------------------------------------------------

    def scan(self) -> None:
        if self.scanning:
            return
        mods_path = self.cfg.get("mods_path", "").strip()
        if not mods_path:
            self.bus.error(self.tr("err_mods_path_empty"))
            return
        self.scanning = True
        self.bus.emit("scanning", True)
        self.log(f"[SCAN] (async) Building manifest from: {mods_path}")

        def worker():
            try:
                tracked = set(self.state.tracked_mods)
                m = B.build_manifest(Path(mods_path), tracked_mods=tracked)
            except Exception as e:
                m = {"manifest_version": 1, "generated_at": int(time.time()),
                     "mods_root": mods_path, "mods": [], "error": str(e)}
                m["manifest_hash"] = sha256(json.dumps(m, sort_keys=True).encode("utf-8")).hexdigest()
            self.state.set_manifest(m)
            self._refresh_baseline()
            self.log(f"[SCAN] Done. mods={len(m.get('mods', []))}, manifest_hash={m.get('manifest_hash')}")
            self.scanning = False
            self.bus.emit("scanning", False)
            self.bus.emit("mods", self.mods_rows())
            self.save_config()

        run_async(worker, name="scan", bus=self.bus)

    def mods_rows(self) -> dict:
        manifest_mods = {m["id"]: m for m in self.state.get_manifest().get("mods", []) if m.get("id")}
        all_ids = sorted(set(B.discover_mod_ids(self.mods_root)) | set(manifest_mods), key=str.lower)
        rows = []
        sel_bytes = 0
        for mod_id in all_ids:
            info = manifest_mods.get(mod_id, {})
            tracked = mod_id in self.state.tracked_mods
            size = int(info.get("size_bytes", 0) or 0)
            if tracked:
                sel_bytes += size
            rows.append({"id": mod_id, "tracked": tracked,
                         "files": int(info.get("files_count", 0) or 0), "size": size})
        return {"rows": rows, "total": len(rows),
                "selected": sum(1 for r in rows if r["tracked"]),
                "selected_bytes": sel_bytes, "selected_human": B.human_bytes(sel_bytes)}

    def apply_tracked_mods(self, ids: list) -> dict:
        new_set = {str(x).strip() for x in (ids or []) if str(x).strip()}
        self.state.tracked_mods = new_set
        self.log(f"[MODS] Apply tracking: {len(new_set)} mods selected")
        self.save_config()
        self.scan()
        return {"ok": True}

    # ------------------------------------------------------------------
    # наблюдение за файлами и автопубликация
    # ------------------------------------------------------------------

    @staticmethod
    def _key(path) -> str:
        return os.path.normcase(os.path.normpath(str(path)))

    @property
    def exclude_patterns(self) -> list[str]:
        return modsync_v2.normalize_exclude_patterns(self.cfg.get("exclude_patterns"))

    def set_exclude_patterns(self, text: str) -> list[str]:
        lines = [ln.strip() for ln in str(text or "").replace(",", "\n").splitlines()]
        patterns = modsync_v2.normalize_exclude_patterns([ln for ln in lines if ln])
        if patterns != self.exclude_patterns:
            self.save_config(exclude_patterns=patterns)
            self.log(f"[V2] Маски исключения: {', '.join(patterns) or '—'}")
            self._refresh_baseline()
            self.state.v2.build.mark_dirty()  # состав следующей сборки меняется
            self.bus.emit("build", self.build_status())
        self.push_settings()
        return patterns

    # ------------------------------------------------------------------
    # «не перезаписывать у игроков»
    # ------------------------------------------------------------------

    @property
    def keep_local(self) -> list[str]:
        return modsync_v2.normalize_keep_entries(self.cfg.get("keep_local_patterns") or [])

    def keep_local_published(self) -> bool:
        """Список уже в опубликованной сборке — иначе игроки его ещё не получили."""
        manifest = self.state.v2.build.manifest or {}
        published = modsync_v2.normalize_keep_entries(manifest.get("keep_local") or [])
        return {p.casefold() for p in published} == {p.casefold() for p in self.keep_local}

    def _save_keep_local(self, entries: list[str]) -> dict:
        entries = modsync_v2.normalize_keep_entries(entries)
        if [e.casefold() for e in entries] != [e.casefold() for e in self.keep_local]:
            self.save_config(keep_local_patterns=entries)
            self.log(f"[V2] Не перезаписывать у игроков: {', '.join(entries) or '—'}")
            self.state.v2.build.mark_dirty()
            self.bus.emit("build", self.build_status())
            if bool(self.cfg.get("auto_publish", False)):
                # файлы те же — автопубликация по изменениям его не заметит
                self.auto_pub_timer.stop()
                self.trigger_publish()
        self.push_settings()
        return {"ok": True, "keep_local": self.keep_local,
                "published": self.keep_local_published()}

    def set_keep_local(self, rel: str, on: bool) -> dict:
        rel = str(rel or "").replace("\\", "/").strip("/ ")
        if not rel:
            return {"ok": False, "error": "empty"}
        key = rel.casefold()
        entries = self.keep_local
        if on:
            # отмеченная папка покрывает вложенные записи
            entries = [e for e in entries if not e.casefold().startswith(key + "/")]
            if not any(e.casefold() == key for e in entries):
                entries.append(rel)
        else:
            entries = [e for e in entries if e.casefold() != key]
        return self._save_keep_local(entries)

    def add_keep_mask(self, mask: str) -> dict:
        mask = str(mask or "").strip()
        if not mask:
            return {"ok": False, "error": self.tr("err_keep_mask_empty")}
        return self._save_keep_local(self.keep_local + [mask])

    def keep_tree(self, rel: str = "") -> dict:
        """Содержимое папки отслеживаемых модов для дерева «Не перезаписывать у игроков»."""
        root = self.mods_root
        norm = modsync_v2.normalize_keep_entries([rel])
        rel = norm[0] if norm else ""
        base = root / rel if rel else root
        try:
            base.resolve().relative_to(root.resolve())
        except (ValueError, OSError):
            return {"rel": rel, "items": []}
        tracked = set(self.state.tracked_mods)
        exclude = self.exclude_patterns
        keep = self.keep_local
        keep_keys = {k.casefold() for k in keep}
        items = []
        try:
            children = sorted(base.iterdir(), key=lambda p: (not p.is_dir(), p.name.casefold()))
        except OSError:
            children = []
        for p in children:
            name = p.name
            nl = name.lower()
            if nl == "disabled_mods" or nl.startswith(".") or nl in modsync_v2.JUNK_NAMES:
                continue
            is_dir = p.is_dir()
            if not rel and (not is_dir or name not in tracked):
                continue  # в сборку идут только отслеживаемые моды
            child = f"{rel}/{name}" if rel else name
            key = child.casefold()
            try:
                size = 0 if is_dir else p.stat().st_size
            except OSError:
                size = 0
            items.append({
                "name": name, "rel": child, "is_dir": is_dir, "size": size,
                "marked": key in keep_keys,
                "inherited": any(key.startswith(k + "/") for k in keep_keys),
                "by_mask": key not in keep_keys and modsync_v2.keep_match(child, [k for k in keep if "*" in k or "?" in k]),
                "excluded": modsync_v2.path_excluded(child, exclude, is_dir=is_dir),
            })
        return {"rel": rel, "items": items}

    def _rel(self, path) -> str:
        try:
            return Path(path).relative_to(self.mods_root).as_posix()
        except ValueError:
            return ""

    def _same_as_published(self, path: str, size: int) -> bool:
        """
        Файл переписан, но байты те же, что в опубликованной сборке. Сравнение идёт
        с копией в снапшоте (маленькие файлы копируются при публикации); у hardlink
        сравнивать не с чем — такой файл считается изменённым.
        """
        import filecmp
        snap = self.state.v2.build.get_snapshot_mods()
        rel = self._rel(path)
        if snap is None or not rel:
            return False
        snap_f = snap / rel
        try:
            if snap_f.stat().st_size != size or os.path.samefile(path, snap_f):
                return False
            return filecmp.cmp(path, snap_f, shallow=False)
        except OSError:
            return False

    def _refresh_baseline(self) -> None:
        """Снимок размеров и mtime файлов отслеживаемых модов."""
        root = self.mods_root
        tracked = set(self.state.tracked_mods)
        exclude = self.exclude_patterns
        baseline: dict[str, tuple[int, int]] = {}
        tops: set[str] = set()
        try:
            entries = list(root.iterdir()) if root.is_dir() else []
        except OSError:
            entries = []
        for entry in entries:
            if not entry.is_dir() or entry.name.lower() == "disabled_mods":
                continue
            tops.add(entry.name)
            if entry.name not in tracked:
                continue
            for dirpath, dirnames, filenames in os.walk(entry):
                dirnames[:] = [d for d in dirnames if d.lower() != "disabled_mods"]
                for name in filenames:
                    full = os.path.join(dirpath, name)
                    if modsync_v2.path_excluded(self._rel(full), exclude):
                        continue
                    try:
                        st = os.stat(full)
                    except OSError:
                        continue
                    baseline[self._key(full)] = (st.st_size, st.st_mtime_ns)
        with self._baseline_lock:
            self._fs_baseline = baseline
            self._known_tops = tops

    def _real_changes(self, paths: list[str]) -> tuple[list[str], bool]:
        """
        Пути, где файл действительно изменился, появился или удалён,
        и признак, что изменился набор папок модов в корне.
        События по папкам и по файлам с прежними размером и mtime отбрасываются.
        """
        root = self.mods_root
        tracked = set(self.state.tracked_mods)
        exclude = self.exclude_patterns
        changed: list[str] = []
        with self._baseline_lock:
            for p in paths:
                top = top_level_mod(root, p)
                if not top or top not in tracked:
                    continue
                if modsync_v2.path_excluded(self._rel(p), exclude, is_dir=os.path.isdir(p)):
                    continue  # сохранения модов и логи в сборку не идут
                key = self._key(p)
                try:
                    st = os.stat(p)
                except OSError:
                    if self._fs_baseline.pop(key, None) is not None:
                        changed.append(p)  # файл удалён
                    elif any(k.startswith(key + os.sep) for k in self._fs_baseline):
                        # удалена папка внутри мода — снимаем все её файлы
                        for k in [k for k in self._fs_baseline if k.startswith(key + os.sep)]:
                            del self._fs_baseline[k]
                        changed.append(p)
                    continue
                if os.path.isdir(p):
                    continue
                sig = (st.st_size, st.st_mtime_ns)
                prev = self._fs_baseline.get(key)
                if prev != sig:
                    self._fs_baseline[key] = sig
                    # мод переписал конфиг теми же байтами — только время изменилось
                    if prev is not None and prev[0] == st.st_size and self._same_as_published(p, st.st_size):
                        continue
                    changed.append(p)
            try:
                tops_now = {e.name for e in root.iterdir()
                            if e.is_dir() and e.name.lower() != "disabled_mods"} if root.is_dir() else set()
            except OSError:
                tops_now = self._known_tops
            tops_changed = tops_now != self._known_tops
            self._known_tops = tops_now
        return changed, tops_changed

    def on_fs_changed(self, paths: list[str]) -> None:
        changed, tops_changed = self._real_changes(paths)
        if tops_changed:
            self.rescan_timer.start(RESCAN_DEBOUNCE_SEC)  # появился или пропал мод — обновить список
        # изменения только в неотслеживаемых модах и события без реальных правок сборку не трогают
        if not changed:
            return
        self.rescan_timer.start(RESCAN_DEBOUNCE_SEC)

        self.state.v2.build.mark_dirty()
        if not bool(self.cfg.get("auto_publish", False)):
            self.bus.emit("build", self.build_status())
            return

        # обычная правка: 5 с тишины; массовое копирование (>10 пачек за минуту): 30 с;
        # если изменения идут непрерывно больше 10 минут — публикуем принудительно
        with self._fs_lock:
            now = time.time()
            self._fs_events.append(now)
            self._fs_events = [t for t in self._fs_events if now - t < 60]
            if self._pending_since is None:
                self._pending_since = now
            mass = len(self._fs_events) > 10
            if mass and not self._mass_mode:
                self._mass_mode = True
                self.log(self.tr("log_mass_start", n=len(self._fs_events)))
            elif not mass and self._mass_mode:
                self._mass_mode = False
            forced = now - self._pending_since > 600
            if forced:
                self._pending_since = None
                self._mass_mode = False
                self._fs_events = []

        if forced:
            self.log(self.tr("log_pub_forced"))
            self.auto_pub_timer.stop()
            self.trigger_publish()
            return
        self.auto_pub_timer.start(30 if mass else 5)
        self.bus.emit("build", self.build_status())

    def _on_auto_pub_fire(self) -> None:
        with self._fs_lock:
            self._pending_since = None
            self._mass_mode = False
            self._fs_events = []
        self.publish_if_changed("auto")

    def publish_if_changed(self, reason: str) -> None:
        """
        Автоматические публикации (по изменению файлов и после рестарта игрового сервера)
        сначала сверяют содержимое с опубликованной сборкой. Ручная кнопка публикует всегда.
        """
        def worker():
            build = self.state.v2.build
            if build.snapshot()["has_published"]:
                changes = build.changes_since_publish(
                    self.mods_root, tracked_mods=set(self.state.tracked_mods) or None,
                    exclude_patterns=self.exclude_patterns)
                if not changes:
                    build.clear_dirty()
                    self.log(self.tr("log_pub_skipped_same", reason=self.tr(f"pub_reason_{reason}")))
                    self.bus.emit("build", self.build_status())
                    return
                self.log(self.tr("log_pub_changes", n=len(changes), files=", ".join(changes[:5])))
            self.trigger_publish()

        run_async(worker, name="publish-check", bus=self.bus)

    def set_auto_publish(self, on: bool) -> None:
        self.save_config(auto_publish=bool(on))
        self.log(self.tr("log_auto_pub_on" if on else "log_auto_pub_off"))

    def trigger_publish(self) -> None:
        """Публикация в фоне: кнопка, POST /api/v2/publish, автопубликация, рестарт сервера."""
        if self.publish_thread is not None and self.publish_thread.is_alive():
            self.log("[V2] Публикация уже идёт")
            return
        mods_root = self.mods_root
        port = self.port
        self.publish_pct = 0
        self.bus.emit("build", self.build_status())

        def progress(idx: int, total: int):
            if total > 0:
                pct = int(idx * 100 / total)
                if pct != self.publish_pct:
                    self.publish_pct = pct
                    self.bus.emit("publish_progress", pct)

        def worker():
            try:
                ip = self.running_ip.split(":")[0] if self.running_ip else ""
                lan_ip = self.lan_ip or ip
                tracker_url = f"http://{ip}:{port}/announce" if ip else ""
                tracker_url_local = f"http://{lan_ip}:{port}/announce" if ip else ""
                res = self.state.v2.build.publish(
                    mods_root,
                    server_name=self.cfg.get("server_name", ""),
                    tracker_url=tracker_url,
                    tracker_url_local=tracker_url_local,
                    webseed_url="",  # только BitTorrent P2P
                    tracked_mods=set(self.state.tracked_mods) if self.state.tracked_mods else None,
                    log_cb=self.log,
                    progress_cb=progress,
                    exclude_patterns=self.exclude_patterns,
                    keep_local=self.keep_local,
                )
                self.push_settings()  # отметка «список опубликован»
                if self.state.v2.engine is not None:
                    snap_root = self.state.v2.build.get_snapshot_save_root()
                    if snap_root is not None:
                        self.state.v2.engine.seed_from(self.state.v2.build.get_torrent(), snap_root)
                self.log(f"[V2] Готово: {res['build_id']}")
                # старые снапшоты раньше чистились только при запуске программы и копились неделями;
                # сид отпускает прежние файлы не сразу
                threading.Timer(5.0, self.state.v2.build.purge_trash).start()
                if self.ms_client is not None:
                    self.ms_client.upload_manifest(res.get("files") or [])
            except Exception as e:
                self.log(f"[V2] Ошибка публикации: {e}")
            finally:
                self.publish_pct = -1
                self.bus.emit("build", self.build_status())

        self.publish_thread = threading.Thread(target=worker, name="publish", daemon=True)
        self.publish_thread.start()

    def on_v2_tick(self) -> None:
        eng = self.state.v2.engine
        if eng is not None:
            for msg in eng.pump_alerts():
                self.log(msg)
        self.bus.emit("build", self.build_status())

    # ------------------------------------------------------------------
    # отслеживание рестарта игрового сервера
    # ------------------------------------------------------------------

    def restart_delay(self) -> int:
        try:
            return max(10, min(int(self.cfg.get("restart_publish_delay", 60)), 900))
        except (TypeError, ValueError):
            return 60

    def set_restart_watch(self, on: bool, delay=None) -> None:
        patch = {"restart_watch": bool(on)}
        if delay is not None:
            try:
                patch["restart_publish_delay"] = max(10, min(int(delay), 900))
            except (TypeError, ValueError):
                pass
        if bool(on) != bool(self.cfg.get("restart_watch", False)):
            self.log(self.tr("log_rw_on" if on else "log_rw_off"))
        self.save_config(**patch)
        if on:
            self._start_restart_watch()
        else:
            self._stop_restart_watch()
        self.push_settings()

    @staticmethod
    def _get_7dtd_pid() -> int | None:
        try:
            result = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq 7DaysToDieServer.exe", "/FO", "CSV", "/NH"],
                capture_output=True, text=True, timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            for line in result.stdout.strip().splitlines():
                parts = line.strip('"').split('","')
                if len(parts) >= 2:
                    try:
                        return int(parts[1])
                    except ValueError:
                        pass
        except Exception:
            pass
        return None

    def _start_restart_watch(self) -> None:
        if self.restart_timer.active:
            return
        self._restart_watch_pid = self._get_7dtd_pid()
        self.restart_timer.start()

    def _stop_restart_watch(self) -> None:
        self.restart_timer.stop()
        self.restart_pub_timer.stop()
        self._restart_watch_pid = None

    def _check_server_restart(self) -> None:
        new_pid = self._get_7dtd_pid()
        old_pid = self._restart_watch_pid
        if new_pid is None:
            self._restart_watch_pid = None
            return
        if old_pid is None:
            self._restart_watch_pid = new_pid  # сервер только что обнаружен — не публикуем
            return
        if new_pid != old_pid:
            self._restart_watch_pid = new_pid
            delay = self.restart_delay()
            self.log(self.tr("log_rw_restarted", pid=new_pid, delay=delay))
            self.restart_pub_timer.start(delay)

    def _on_restart_republish(self) -> None:
        self.log(self.tr("log_rw_republish"))
        # моды переписывают конфиги при старте; публикуем, только если байты реально другие
        self.publish_if_changed("restart")

    # ------------------------------------------------------------------
    # мастер-сервер
    # ------------------------------------------------------------------

    def _ms_build_info(self):
        s = self.state.v2.build.snapshot()
        return s.get("build_id", ""), s.get("infohash_v2", ""), self.running

    def _ms_save_token(self, token: str | None) -> None:
        if token:
            self.cfg["ms_token"] = token
        else:
            self.cfg.pop("ms_token", None)
        self.save_config()

    def _ms_heartbeat(self) -> None:
        if self.ms_client is not None:
            self.ms_client.force_heartbeat()

    def _ms_start(self) -> None:
        if not bool(self.cfg.get("ms_listing", False)):
            self.ms_status = {"state": "off"}
            self.bus.emit("ms", self.ms_status)
            return
        self.ms_client = modsync_v2.MasterClient(log_cb=self.log)
        self.ms_status = {"state": "connecting"}
        self.bus.emit("ms", self.ms_status)
        client = self.ms_client

        def do_start():
            client.start(
                token=None,  # всегда свежая регистрация — мастер сам удалит дубль по host+port
                get_server_name=lambda: self.cfg.get("server_name", "").strip() or "ModSync Server",
                port=self.port,
                listing=True,
                get_build_info=self._ms_build_info,
                save_token_cb=self._ms_save_token,
                whitelist_mode=self.is_whitelist_mode(),
                get_game_info=self.game_info,
            )
            if client is not self.ms_client:
                return  # сервер успели остановить
            token = client._token
            self.log("[MS] Зарегистрирован на мастер-сервере" if token else "[MS] Не удалось зарегистрироваться")
            self.ms_status = ({"state": "registered", "token_tail": token[-6:]} if token
                              else {"state": "error"})
            self.bus.emit("ms", self.ms_status)

        run_async(do_start, name="ms-start", bus=self.bus)

    def set_listing(self, on: bool) -> None:
        if not on:
            self.cfg.pop("ms_token", None)
        self.save_config(ms_listing=bool(on))
        if on and self.running:
            self._ms_start()
        elif not on:
            if self.ms_client is not None:
                run_async(self.ms_client.unregister, name="ms-unregister", bus=self.bus)
                self.ms_client.stop()
                self.ms_client = None
            self.ms_status = {"state": "off"}
            self.bus.emit("ms", self.ms_status)
        self.push_settings()

    # ------------------------------------------------------------------
    # доступ: режим, вайтлист, баны, клиенты
    # ------------------------------------------------------------------

    def set_auth_mode(self, mode: str) -> None:
        mode = "open" if mode == "open" else "whitelist"
        self.state.cache_cfg["auth"]["auth_mode"] = mode
        self.save_config()
        self.log(f"[AUTH] Mode set to: {mode.upper()}")
        if self.ms_client is not None:
            self.ms_client.set_whitelist_mode(mode == "whitelist")
        self.push_settings()

    def set_auth(self, url: str | None = None, key: str | None = None) -> None:
        auth = self.state.cache_cfg["auth"]
        if url is not None:
            auth["auth_url"] = url.strip()
        if key is not None:
            auth["auth_key"] = key.strip()
        self.save_config()
        self.push_settings()

    def sync_auth_now(self) -> dict:
        auth = self.state.cache_cfg["auth"]
        url = auth.get("auth_url", "")
        self.log(f"[AUTH] Sync from: {url}")
        r = B.fetch_allowed_steamids_from_site(url, auth.get("auth_key", ""))
        if r.get("ok"):
            B.db_replace_allowed_steamids(r["steamids"], int(r["updated_at"]))
            self.log(f"[AUTH] OK: {len(r['steamids'])} steamids")
        else:
            self.log(f"[AUTH] ERROR: {r.get('error')}")
        self.bus.emit("whitelist", self.whitelist_info())
        return {"ok": bool(r.get("ok")), "error": r.get("error", ""),
                "count": len(r.get("steamids", []))}

    def on_auth_tick(self) -> None:
        auth = self.state.cache_cfg["auth"]
        refresh_hours = int(auth.get("auth_refresh_hours", 24))
        url = str(auth.get("auth_url", "")).strip()
        if refresh_hours <= 0 or not url:
            return
        last = int(B.db_allowed_stats()["updated_at"] or 0)
        if last > 0 and (int(time.time()) - last) < refresh_hours * 3600:
            return
        r = B.fetch_allowed_steamids_from_site(url, auth.get("auth_key", ""))
        if r.get("ok"):
            B.db_replace_allowed_steamids(r["steamids"], int(r["updated_at"]))
            self.log(f"[AUTH] Auto-sync OK: {len(r['steamids'])} steamids")
            self.bus.emit("whitelist", self.whitelist_info())
        else:
            self.log(f"[AUTH] Auto-sync ERROR: {r.get('error')}")

    def whitelist_info(self) -> dict:
        st = B.db_allowed_stats()
        return {"count": st["count"], "updated_at": int(st["updated_at"] or 0),
                "steamids": B.db_list_allowed_steamids(limit=5000)}

    def blacklist_rows(self) -> list[dict]:
        return B.db_blacklist_list()

    def ban(self, steamid: str, reason: str = "manual") -> dict:
        sid = (steamid or "").strip()
        if not sid:
            return {"ok": False, "error": self.tr("err_steamid_empty")}
        B.db_blacklist_add(sid, reason=reason)
        self.log(f"[BAN] Added to blacklist: {sid}")
        self.bus.emit("blacklist", self.blacklist_rows())
        return {"ok": True}

    def unban(self, steamid: str) -> dict:
        sid = (steamid or "").strip()
        B.db_blacklist_remove(sid)
        self.log(f"[BAN] Removed from blacklist: {sid}")
        self.bus.emit("blacklist", self.blacklist_rows())
        return {"ok": True}

    def clients_rows(self) -> list[dict]:
        items = B.db_list_clients(limit=500)
        cur_build = self.state.v2.build.snapshot().get("build_id", "")
        banned = {r["steamid"] for r in B.db_blacklist_list()}
        rows = []
        for it in items:
            client_build = it.get("build_id", "") or ""
            torrent_build = it.get("torrent_build_id", "") or ""
            # manifest текущей сборки → OK; torrent текущей сборки → качает; иначе устарел
            if not client_build and not torrent_build:
                status = "unknown"
            elif cur_build and torrent_build == cur_build:
                status = "syncing"
            elif cur_build and client_build == cur_build:
                status = "ok"
            else:
                status = "outdated"
            rows.append({
                "steamid": it.get("steamid", ""),
                "last_seen": int(it.get("last_seen", 0) or 0),
                "ip": it.get("last_ip", ""),
                "status": status,
                "build": client_build[:8],
                "build_current": bool(client_build) and client_build == cur_build,
                "p2p": it.get("p2p_enabled", -1),
                "banned": it.get("steamid", "") in banned,
            })
        return rows

    def push_clients(self) -> None:
        rows = self.clients_rows()
        data = json.dumps(rows, sort_keys=True)
        if data != self._last_clients_json:  # не гоняем одинаковую таблицу каждые 3 с
            self._last_clients_json = data
            self.bus.emit("clients", rows)

    # ------------------------------------------------------------------
    # GitHub
    # ------------------------------------------------------------------

    def check_github_release(self) -> None:
        def ver(s):
            try:
                return tuple(int(x) for x in s.split("."))
            except Exception:
                return (0,)
        try:
            url = f"https://api.github.com/repos/{B.GITHUB_REPO}/releases/latest"
            req = urllib.request.Request(url, headers={"User-Agent": f"ModSync/{B.APP_VERSION}"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read())
            tag = data.get("tag_name", "").lstrip("vV")
            if tag and ver(tag) > ver(B.APP_VERSION):
                self.gh = {"state": "update", "version": tag,
                           "url": data.get("html_url", f"https://github.com/{B.GITHUB_REPO}/releases/latest")}
            else:
                self.gh = {"state": "uptodate"}
        except Exception as e:
            self.log(f"[APP] GitHub check failed: {e}")
            self.gh = {"state": "error"}
        self.bus.emit("gh", self.gh)

    @staticmethod
    def open_url(url: str) -> bool:
        if str(url).startswith(("http://", "https://")):
            webbrowser.open(url)
            return True
        return False
