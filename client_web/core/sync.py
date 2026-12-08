"""
Контроллер синхронизации: вся логика клиента ModSync без привязки к GUI.
Общается с интерфейсом только через EventBus, поэтому пригоден для webview,
консоли или тестов.
"""
import json
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path

import modsync_v2

from .config import (APP_VERSION, APPDATA_DIR, CHECK_INTERVAL_OPTIONS_MIN, DEFAULT_CHECK_INTERVAL_MIN,
                     GITHUB_REPO, MASTER_SERVER_URL, read_config, write_config)
from .events import EventBus, RepeatingTimer, run_async
from .game import (is_game_running, local_top_dirs, move_to_disabled,
                   strict_cleanup_to_disabled)
from .i18n import tr
from . import launcher


@dataclass
class DiffResult:
    server_manifest_hash: str
    download: list = field(default_factory=list)
    delete: list = field(default_factory=list)


def mod_fingerprints(manifest: dict) -> dict[str, str]:
    """Отпечаток каждого мода из манифеста: sha256 по root-хешам его файлов."""
    out: dict[str, str] = {}
    for mod in manifest.get("mods", []):
        joined = "".join(
            f["root"] for f in sorted(mod.get("files", []),
                                      key=lambda x: x["path"].casefold()))
        out[mod["name"]] = sha256(joined.encode()).hexdigest()
    return out


class SyncController:
    """Хранит состояние синхронизации и выполняет все сетевые операции."""

    def __init__(self, bus: EventBus):
        self.bus = bus
        self.cfg = read_config()
        self.lang = self.cfg.get("lang", "ru")

        # состояние торрент-движка
        self.v2_engine = None
        self.v2_manifest: dict | None = None
        self.v2_build: dict | None = None
        self.v2_updating = False

        # результат последней проверки
        self.last_diff: DiffResult | None = None
        self.server_mods: list[dict] = []
        self.server_manifest_hash = ""
        self.local_mods_map: dict[str, str] = {}
        self.servers: list[dict] = []
        # «не перезаписывать»: файлы, оставленные как есть, хотя на сервере они другие
        self.kept_files: list[str] = []
        self.kept_by_mod: dict[str, int] = {}

        # защита от повторов
        self.fixing_extras = False
        self._last_extras_fix_hash = ""
        self._last_toast = ("", 0.0)
        self._ping_last = 0.0
        self._is_busy = False
        self._startup_check_done = False

        # авто-конвейер
        self._auto_pipeline_running = False
        self._auto_target_hash = ""
        self._auto_download_started = False
        self._auto_last_start_ts = 0.0

        # трекинг прогресса
        self._v2_last_state = ""
        self._v2_last_logged_pct = -1
        self._v2_build_poll_counter = 0
        self._v2_build_check_inflight = False

        # сценарий «Играть»: ожидание конца загрузки и отмена
        self._update_done = threading.Event()
        self._update_ok = False
        self._play_cancel = threading.Event()
        self._play_lock = threading.Lock()
        self._play_running = False
        self.play_step = "idle"

        # хеши локальных файлов: сверка содержимого без полного перечитывания модов
        self.hash_cache = modsync_v2.HashCache(APPDATA_DIR / "hash_cache.json")

        # таймеры (замена QTimer)
        self.poll_timer = RepeatingTimer(1.0, self._v2_poll, "v2-poll", bus)
        self.game_timer = RepeatingTimer(10.0, self.refresh_game_status, "game-status", bus)
        self.autocheck_timer = RepeatingTimer(1800.0, self.on_autocheck_tick, "autocheck", bus)
        self.heartbeat_timer = RepeatingTimer(60.0, self.send_heartbeat, "heartbeat", bus)

    # ------------------------------------------------------------------
    # вспомогательное
    # ------------------------------------------------------------------

    def tr(self, key: str, **kwargs) -> str:
        return tr(self.lang, key, **kwargs)

    def log(self, msg: str) -> None:
        self.bus.log(msg)

    def save_config(self) -> None:
        write_config(self.cfg)

    def toast(self, message: str, title: str | None = None) -> None:
        """Тост с подавлением дублей в пределах 3 секунд."""
        title = title or self.tr("toast_title")
        now = time.time()
        key = f"{title}||{message}"
        last_key, last_ts = self._last_toast
        if key == last_key and (now - last_ts) < 3.0:
            return
        self._last_toast = (key, now)
        self.bus.toast(title, message)

    def set_busy(self, busy: bool) -> None:
        self._is_busy = busy
        self.bus.busy(busy)
        if not busy:
            self.push_action_state()

    def error(self, msg: str) -> None:
        self.bus.error(msg)
        self.bus.status("error")

    def _resolve_base(self, base: str) -> str:
        """
        Обход NAT hairpin: если сервер отвечает на localhost с тем же портом,
        ходим туда вместо внешнего адреса.
        """
        try:
            parsed = urllib.parse.urlparse(base)
            host = parsed.hostname or ""
            port = parsed.port
            if not port or host in ("127.0.0.1", "localhost", "::1"):
                return base
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                    pass
                return urllib.parse.urlunparse(parsed._replace(netloc=f"127.0.0.1:{port}"))
            except OSError:
                pass
        except Exception:
            pass
        return base

    def base_url(self) -> str:
        return self._resolve_base(self.cfg.get("server_url", "").strip()).rstrip("/")

    def sid_q(self) -> str:
        """?steamid=… для торрента и манифеста: в режиме вайтлиста без него сервер отвечает 403."""
        steamid = self.cfg.get("steamid", "").strip()
        return f"?steamid={urllib.parse.quote(steamid)}" if steamid else ""

    # ------------------------------------------------------------------
    # состояние для интерфейса
    # ------------------------------------------------------------------

    def action_state(self) -> dict:
        """Какие кнопки доступны прямо сейчас."""
        has_diff = self.last_diff is not None
        has_download = has_diff and len(self.last_diff.download) > 0
        has_delete = has_diff and len(self.last_diff.delete) > 0
        game_running = is_game_running()
        return {
            "busy": self._is_busy,
            "game_running": game_running,
            "updating": self.v2_updating,
            "can_check": not self._is_busy,
            "can_download": has_download and not game_running and not self.v2_updating,
            "can_fix": has_delete and not game_running and not self._is_busy,
            "can_cancel": self.v2_updating,
        }

    def push_action_state(self) -> None:
        self.bus.emit("actions", self.action_state())

    def setup_done(self) -> bool:
        """
        Мастер первого запуска пройден. Кто уже пользовался клиентом
        (принял правила и указал игру), мастер не видит.
        """
        if self.cfg.get("setup_done"):
            return True
        if self.cfg.get("accepted_rules") and self.cfg.get("game_exe"):
            self.cfg["setup_done"] = True
            self.save_config()
            return True
        return False

    def complete_setup(self) -> None:
        self.cfg["setup_done"] = True
        self.cfg["accepted_rules"] = True
        self.save_config()

    def snapshot(self) -> dict:
        """Полное состояние для первичной отрисовки интерфейса."""
        interval = int(self.cfg.get("check_interval_min", DEFAULT_CHECK_INTERVAL_MIN))
        if interval not in CHECK_INTERVAL_OPTIONS_MIN:
            interval = DEFAULT_CHECK_INTERVAL_MIN
        return {
            "version": APP_VERSION,
            "lang": self.lang,
            "config": {
                "server_url": self.cfg.get("server_url", ""),
                "steamid": self.cfg.get("steamid", ""),
                "game_exe": self.cfg.get("game_exe", ""),
                "mods_dir": self.cfg.get("mods_dir", ""),
                "auto_check_enabled": bool(self.cfg.get("auto_check_enabled", True)),
                "check_interval_min": interval,
                "auto_mode": bool(self.cfg.get("auto_mode", False)),
                "p2p_share": bool(self.cfg.get("p2p_share", True)),
                "manual_server": bool(self.cfg.get("manual_server", False)),
                "accepted_rules": bool(self.cfg.get("accepted_rules", False)),
                "setup_done": self.setup_done(),
            },
            "server": self.current_server(),
            "launch": self.launch_options_dict(),
            "play_step": self.play_step,
            "intervals": CHECK_INTERVAL_OPTIONS_MIN,
            "servers": self.servers,
            "game_running": is_game_running(),
            "actions": self.action_state(),
            "rows": self.build_rows(),
            "local_keep": self.local_keep_state(),
        }

    def build_rows(self) -> list[dict]:
        """
        Строки таблицы сравнения. Переводы не подставляются — отдаём ключи,
        чтобы интерфейс мог сменить язык без повторного запроса к серверу.
        """
        if self.last_diff is None and not self.server_mods and not self.local_mods_map:
            return []

        server_map = {m["id"]: m for m in self.server_mods
                      if isinstance(m, dict) and m.get("id")}
        local_map = dict(self.local_mods_map)
        server_ids, local_ids = set(server_map), set(local_map)

        dl_ids: set[str] = set()
        del_ids: set[str] = set()
        if self.last_diff is not None:
            dl_ids = {str(x.get("id", "")).strip() for x in self.last_diff.download
                      if isinstance(x, dict)}
            del_ids = {str(x).strip() for x in self.last_diff.delete}

        keep = self.local_keep()
        rows = []
        for mid in sorted(server_ids | local_ids, key=str.casefold):
            sh = str(server_map.get(mid, {}).get("hash", "")) if mid in server_map else ""
            lh = str(local_map.get(mid, "")) if mid in local_map else ""

            if mid in server_ids and mid in local_ids:
                status = "rs_ok" if sh == lh else "rs_outdated"
                if status == "rs_ok" and self.kept_by_mod.get(mid):
                    status = "rs_kept"  # всё актуально, кроме файлов «не перезаписывать»
            elif mid in server_ids:
                status = "rs_missing"
            elif modsync_v2.keep_protects_top(mid, keep):
                status = "rs_local"  # свой мод игрока: не переносится в disabled_mods
            else:
                status = "rs_extra"

            if mid in dl_ids:
                action = "ra_update"
            elif mid in del_ids:
                action = "ra_move"
            else:
                action = "ra_none"

            rows.append({
                "id": mid,
                "server_hash": sh,
                "local_hash": lh,
                "status": status,
                "action": action,
                "kept": int(self.kept_by_mod.get(mid, 0)),
            })
        return rows

    def push_rows(self) -> None:
        self.bus.emit("rows", self.build_rows())

    # ------------------------------------------------------------------
    # запуск и остановка
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Запускает фоновые задачи после готовности интерфейса."""
        self.game_timer.start()
        self.heartbeat_timer.start()
        self.apply_autocheck_settings()
        self.refresh_game_status()
        self.log(f"[APP] ModSync Launcher v{APP_VERSION}")
        run_async(self.fetch_server_list, name="server-list", bus=self.bus)
        run_async(self.check_github_release, name="gh-check", bus=self.bus)
        if bool(self.cfg.get("p2p_share", True)):
            run_async(self._delayed_seed_start, name="seed-start", bus=self.bus)

    def _delayed_seed_start(self) -> None:
        time.sleep(0.5)
        self.try_start_seed_engine()

    def shutdown(self) -> None:
        for t in (self.poll_timer, self.game_timer, self.autocheck_timer, self.heartbeat_timer):
            t.stop()
        if self.v2_engine is not None:
            try:
                self.v2_engine.stop()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # список серверов и статус игры
    # ------------------------------------------------------------------

    def fetch_server_list(self) -> None:
        """Забирает список серверов с мастер-сервера (в фоне)."""
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            req = urllib.request.Request(
                MASTER_SERVER_URL + "/ms/servers",
                headers={"User-Agent": f"ModSync-Launcher/{APP_VERSION}"})
            with opener.open(req, timeout=8) as resp:
                raw = json.loads(resp.read())
            if isinstance(raw, list):
                servers = raw
            elif isinstance(raw, dict):
                servers = raw.get("servers", [])
            else:
                servers = []
            self.log(f"[MS] Got {len(servers)} servers from master")
        except Exception as e:
            self.log(f"[MS] Server list fetch failed: {e}")
            servers = []

        entries = []
        for s in servers:
            host = s.get("host", "")
            port = s.get("port", 8765)
            try:
                game_port = int(s.get("game_port") or 0)
            except (TypeError, ValueError):
                game_port = 0
            eac = s.get("eac")
            has_password = s.get("has_password")
            entries.append({
                "url": f"http://{host}:{port}",
                "name": s.get("server_name") or host,
                "host": host,
                "port": port,
                "online": bool(s.get("online", 0)),
                "whitelist": bool(s.get("whitelist", 0)),
                # старые серверы игровые поля не присылают: 0 и None значат «неизвестно»
                "game_port": game_port if 0 < game_port < 65536 else 0,
                "eac": None if eac is None else bool(eac),
                "has_password": None if has_password is None else bool(has_password),
            })
        self.servers = entries
        self.bus.emit("servers", entries)

        if entries:
            saved = self.cfg.get("server_url", "").strip()
            manual = bool(self.cfg.get("manual_server", False))
            if not manual and not any(e["url"] == saved for e in entries):
                self.cfg["server_url"] = entries[0]["url"]
                self.save_config()
                self.bus.emit("config", {"server_url": self.cfg["server_url"]})
        self.bus.emit("server_info", self.current_server())

        # пока мастер настройки не пройден, сами ничего не проверяем
        if entries and self.setup_done():
            if not self._startup_check_done:
                self._startup_check_done = True
                self.start_check("auto")

    def check_github_release(self) -> None:
        def ver(s):
            try:
                return tuple(int(x) for x in s.split("."))
            except Exception:
                return (0,)
        try:
            url = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
            req = urllib.request.Request(url, headers={"User-Agent": f"ModSync-Launcher/{APP_VERSION}"})
            with urllib.request.urlopen(req, timeout=10) as r:
                data = json.loads(r.read())
            tag = data.get("tag_name", "").lstrip("vV")
            if tag and ver(tag) > ver(APP_VERSION):
                self.bus.emit("github", {"state": "update", "version": tag})
            else:
                self.bus.emit("github", {"state": "uptodate", "version": tag})
        except Exception as e:
            self.log(f"[APP] GitHub check failed: {e}")
            self.bus.emit("github", {"state": "error"})

    def refresh_game_status(self) -> None:
        running = is_game_running()
        self.bus.emit("game_status", {"running": running})
        self.push_action_state()

        # игра закрылась, а обновление ждало — продолжаем конвейер
        if (not running and bool(self.cfg.get("auto_mode", False))
                and bool(self.cfg.get("pending_update", False))):
            pending_hash = str(self.cfg.get("pending_update_hash", "")).strip()
            if pending_hash:
                self.log(f"[AUTO] game closed -> resume pending update {pending_hash[:8]}")
                self.cfg["pending_update"] = False
                self.save_config()
                self.start_check("auto")

    # ------------------------------------------------------------------
    # автопроверка
    # ------------------------------------------------------------------

    def apply_autocheck_settings(self) -> None:
        enabled = bool(self.cfg.get("auto_check_enabled", True))
        interval_min = int(self.cfg.get("check_interval_min", DEFAULT_CHECK_INTERVAL_MIN))
        if interval_min not in CHECK_INTERVAL_OPTIONS_MIN:
            interval_min = DEFAULT_CHECK_INTERVAL_MIN
        if enabled:
            self.autocheck_timer.start(interval_min * 60)
            self.log(f"[AUTO] enabled, interval={interval_min} min")
        else:
            self.autocheck_timer.stop()
            self.log("[AUTO] disabled")

    def on_autocheck_tick(self) -> None:
        if self.v2_updating:
            return
        if not self.cfg.get("server_url") or not self.cfg.get("steamid"):
            return
        try:
            data = modsync_v2.fetch_json(self.base_url() + "/api/v2/build")
            if not data.get("ok") or not data.get("build_id"):
                return
            new_hash = str(data.get("build_id", "")).strip()
            old_hash = str(self.cfg.get("last_server_manifest_hash", "")).strip()
            if not new_hash or new_hash == old_hash:
                self.log("[AUTO] no changes")
                return

            auto_mode = bool(self.cfg.get("auto_mode", False))
            if auto_mode and is_game_running():
                self.cfg["pending_update"] = True
                self.cfg["pending_update_hash"] = new_hash
                self.save_config()
                self.log(f"[AUTO] pending update (game running): {new_hash[:8]}")
                self.toast(self.tr("toast_auto_pending"))
                return
            if not auto_mode:
                self.cfg["last_seen_server_manifest_hash"] = new_hash
                self.save_config()
                self.toast(self.tr("toast_auto_available"))
                return

            self.cfg["pending_update"] = True
            self.cfg["pending_update_hash"] = new_hash
            self.save_config()
            self.toast(self.tr("toast_auto_update"))
            self.log("[AUTO] Starting full update pipeline")
            self.start_check("auto")
        except Exception:
            pass

    # ------------------------------------------------------------------
    # пинг и проверка обновлений
    # ------------------------------------------------------------------

    def ping(self) -> None:
        now = time.time()
        if now - self._ping_last < 1.0:
            return
        self._ping_last = now
        base = self.cfg.get("server_url", "").strip()
        if not base:
            self.error(self.tr("err_server_empty"))
            return

        def worker():
            self.set_busy(True)
            self.bus.status(self.tr("st_ping"))
            try:
                data = modsync_v2.fetch_json(self._resolve_base(base).rstrip("/") + "/api/v2/info")
                self.log(f"[PING] {data}")
                self.bus.status(self.tr("st_ping_ok"))
            except Exception as e:
                self.error(str(e))
            finally:
                self.set_busy(False)

        run_async(worker, name="ping", bus=self.bus)

    def start_check(self, context: str = "manual") -> None:
        """Запускает проверку обновлений. context: manual или auto."""
        if context not in ("manual", "auto"):
            context = "manual"

        if context == "auto":
            now = time.time()
            if self._auto_pipeline_running and (now - self._auto_last_start_ts) < 30:
                self.log("[AUTO] pipeline already running -> skip start_check")
                return
            if (now - self._auto_last_start_ts) < 2.0:
                self.log("[AUTO] start_check throttled")
                return
            self._auto_pipeline_running = True
            self._auto_last_start_ts = now
            self._auto_download_started = False
            self._auto_target_hash = str(self.cfg.get("pending_update_hash", "")).strip()
            if bool(self.cfg.get("pending_update", False)):
                self.cfg["pending_update"] = False
                self.save_config()

        if context == "manual":
            self.last_diff = None

        prereq = self._check_prereqs()
        if prereq is None:
            return
        run_async(self._check_worker, *prereq, context, name="check", bus=self.bus)

    def _check_prereqs(self) -> tuple[str, str, str] | None:
        """Адрес сервера, SteamID и папка модов; при нехватке показывает ошибку."""
        base = self.cfg.get("server_url", "").strip()
        steamid = self.cfg.get("steamid", "").strip()
        mods_dir = self.cfg.get("mods_dir", "").strip()
        if not base:
            self.error(self.tr("err_server_empty"))
            return None
        if not steamid:
            self.error(self.tr("err_steamid_empty"))
            return None
        if not mods_dir:
            self.error(self.tr("err_mods_dir_empty"))
            return None
        return base, steamid, mods_dir

    def _check_worker(self, base: str, steamid: str, mods_dir: str, context: str) -> bool:
        """Возвращает True, если проверка прошла без ошибок."""
        self.log("[CHECK] Подключаюсь к серверу…")
        self.set_busy(True)
        ok = False
        try:
            b = self._resolve_base(base).rstrip("/")
            sid_q = f"?steamid={steamid}" if steamid else ""

            self.bus.status(self.tr("st_get_build"))
            build = modsync_v2.fetch_json(b + "/api/v2/build")
            if not build.get("ok") or not build.get("build_id"):
                raise RuntimeError("Сервер не имеет опубликованной сборки")
            self.v2_build = build

            self.bus.status(self.tr("st_get_manifest"))
            manifest = json.loads(
                modsync_v2.fetch_bytes(b + "/api/v2/manifest" + sid_q).decode("utf-8"))
            self.v2_manifest = manifest

            self.bus.status(self.tr("st_scan_files"))
            mods_root = Path(mods_dir)
            qd = self._local_diff(manifest, mods_root)

            mod_fp = mod_fingerprints(manifest)
            self.server_mods = [{"id": name, "hash": fp, "size_bytes": 0, "files_count": 0}
                                for name, fp in mod_fp.items()]
            self.server_manifest_hash = str(build["build_id"]).strip()
            if self.server_manifest_hash:
                self.cfg["last_seen_server_manifest_hash"] = self.server_manifest_hash
                self.save_config()

            bad_mods = set(qd["by_mod_missing"]) | set(qd["by_mod_changed"])
            self.local_mods_map = self._build_local_map(mods_root, mod_fp, bad_mods)
            orphan_tops = self._orphan_tops(qd, mod_fp)
            self._store_kept(qd)

            self.log("[CHECK] Сканирование модов…")
            self.log(f"[V2] build {build['build_id']}: файлов не хватает {len(qd['missing'])}, "
                     f"изменено {len(qd['changed'])}, лишних {len(qd['orphans'])}"
                     + (f", не перезаписано {len(qd['kept'])}" if qd["kept"] else ""))

            self.apply_diff({
                "server_manifest_hash": build["build_id"],
                "download": [{"id": m} for m in sorted(bad_mods, key=str.casefold)],
                "delete": orphan_tops,
                "_context": context,
            })

            if self.last_diff and (self.last_diff.download or self.last_diff.delete):
                self.bus.status(self.tr("st_update_ready"))
            else:
                self.bus.status(self.tr("st_up_to_date"))
                self._mark_build_applied(build["build_id"])
                if self.cfg.get("p2p_share", True) and self.v2_engine is None:
                    try:
                        torrent_bytes = modsync_v2.fetch_bytes(b + "/api/v2/torrent" + sid_q)
                        self.on_seed_ready(torrent_bytes, b, mods_dir)
                    except Exception as e:
                        self.log(f"[V2] не удалось получить торрент: {e}")
            ok = True
        except urllib.error.HTTPError as e:
            self.error(f"HTTP {e.code}: {e.reason}")
        except urllib.error.URLError as e:
            self.error(f"URL error: {e.reason}")
        except Exception as e:
            self.error(str(e))
        finally:
            self.set_busy(False)
        return ok

    def _local_diff(self, manifest: dict, mods_root) -> dict:
        """Сверка с манифестом по размеру и содержимому; ход хеширования — в статусе."""
        def progress(done: int, total: int):
            if total:
                self.bus.status(self.tr("st_hashing", pct=int(done * 100 / total)))
        return modsync_v2.quick_local_diff(manifest, Path(mods_root), hash_cache=self.hash_cache,
                                           progress_cb=progress, local_keep=self.local_keep())

    def _orphan_tops(self, qd: dict, mod_fp: dict) -> list[str]:
        """
        Папки модов, которых нет на сервере. Имена сверяются без учёта регистра:
        Windows их не различает, и мод «modx» при серверном «ModX» лишним не считается.
        Свои моды игрока («не перезаписывать») сюда не попадают.
        """
        server = {name.casefold() for name in mod_fp}
        keep = self.local_keep()
        tops = {p.split("/", 1)[0] for p in qd["orphans"]}
        return sorted((t for t in tops
                       if t.casefold() not in server and not modsync_v2.keep_protects_top(t, keep)),
                      key=str.casefold)

    def _store_kept(self, qd: dict) -> None:
        self.kept_files = list(qd.get("kept") or [])
        self.kept_by_mod = dict(qd.get("by_mod_kept") or {})
        self.bus.emit("local_keep", self.local_keep_state())

    # ------------------------------------------------------------------
    # «не перезаписывать»: свои моды и свои файлы игрока
    # ------------------------------------------------------------------

    def local_keep(self) -> list[str]:
        return modsync_v2.normalize_keep_entries(self.cfg.get("local_keep") or [])

    def effective_keep(self, manifest: dict | None = None) -> list[str]:
        return modsync_v2.effective_keep(manifest if manifest is not None else self.v2_manifest,
                                         self.local_keep())

    def _server_index(self) -> tuple[set[str], set[str], list[str]] | None:
        """Файлы и папки текущей сборки (в нижнем регистре) и её keep_local; None — сборка не получена."""
        m = self.v2_manifest
        if not m:
            return None
        files, dirs = set(), set()
        for p in modsync_v2.manifest_paths(m):
            files.add(p)
            parts = p.split("/")
            for i in range(1, len(parts)):
                dirs.add("/".join(parts[:i]))
        return files, dirs, modsync_v2.normalize_keep_entries(m.get("keep_local") or [])

    def local_keep_state(self) -> dict:
        """Отмеченные игроком пути для вкладки «Мои изменения»."""
        idx = self._server_index()
        mods_dir = self.cfg.get("mods_dir", "").strip()
        entries = []
        for rel in self.local_keep():
            key = rel.casefold()
            if idx is None:
                on_server = None
            else:
                files, dirs, _ = idx
                on_server = key in files or key in dirs
            differs = sum(1 for f in self.kept_files
                          if f.casefold() == key or f.casefold().startswith(key + "/"))
            exists = bool(mods_dir) and (Path(mods_dir) / rel).exists()
            entries.append({"rel": rel, "on_server": on_server, "differs": differs, "exists": exists})
        return {
            "entries": entries,
            "server_keep": [] if idx is None else idx[2],
            "manifest_known": idx is not None,
        }

    def local_tree(self, rel: str = "") -> dict:
        """Содержимое папки внутри Mods для дерева «Мои изменения»."""
        mods_dir = self.cfg.get("mods_dir", "").strip()
        norm = modsync_v2.normalize_keep_entries([rel])
        rel = norm[0] if norm else ""
        if not mods_dir:
            return {"rel": rel, "items": [], "error": "no_mods_dir"}
        root = Path(mods_dir)
        base = root / rel if rel else root
        try:
            base.resolve().relative_to(root.resolve())
        except ValueError:
            return {"rel": rel, "items": [], "error": "bad_path"}
        idx = self._server_index()
        keep = self.local_keep()
        keep_keys = {k.casefold() for k in keep}
        items = []
        try:
            children = sorted(base.iterdir(), key=lambda p: (not p.is_dir(), p.name.casefold()))
        except OSError:
            children = []
        for p in children:
            if not rel and p.name.lower() == "disabled_mods":
                continue
            if not rel and not p.is_dir():
                continue  # файлы в корне Mods игра не читает
            child = f"{rel}/{p.name}" if rel else p.name
            key = child.casefold()
            is_dir = p.is_dir()
            if idx is None:
                on_server = None
                server_keep = False
            else:
                files, dirs, skeep = idx
                on_server = key in (dirs if is_dir else files)
                server_keep = modsync_v2.keep_match(child, skeep)
            parent_marked = any(key.startswith(k + "/") for k in keep_keys)
            differs = sum(1 for f in self.kept_files
                          if f.casefold() == key or f.casefold().startswith(key + "/"))
            try:
                size = 0 if is_dir else p.stat().st_size
            except OSError:
                size = 0
            items.append({
                "name": p.name, "rel": child, "is_dir": is_dir, "size": size,
                "on_server": on_server, "server_keep": server_keep,
                "marked": key in keep_keys, "inherited": parent_marked,
                "differs": differs,
            })
        return {"rel": rel, "items": items}

    def set_local_keep(self, rel: str, on: bool) -> dict:
        rel = str(rel or "").replace("\\", "/").strip("/ ")
        if not rel:
            return self.local_keep_state()
        key = rel.casefold()
        keep = self.local_keep()
        if on:
            # отмеченная папка покрывает всё внутри — вложенные записи лишние
            keep = [k for k in keep if not k.casefold().startswith(key + "/")]
            if not any(k.casefold() == key for k in keep):
                keep.append(rel)
        else:
            keep = [k for k in keep if k.casefold() != key]
        self.cfg["local_keep"] = modsync_v2.normalize_keep_entries(keep)
        self.save_config()
        self.log(f"[KEEP] {'+' if on else '-'} {rel}")
        run_async(self._after_keep_change, name="keep-refresh", bus=self.bus)
        return self.local_keep_state()

    def restore_server_version(self, rel: str) -> dict:
        """Снять отметку и сразу привести файлы к серверной версии."""
        rel = str(rel or "").replace("\\", "/").strip("/ ")
        key = rel.casefold()
        keep = [k for k in self.local_keep()
                if k.casefold() != key and not k.casefold().startswith(key + "/")]
        self.cfg["local_keep"] = keep
        self.save_config()
        self.log(f"[KEEP] Вернуть серверную версию: {rel}")
        prereq = self._check_prereqs()
        if prereq is not None:
            def worker():
                if self._check_worker(*prereq, "manual") and self.last_diff and self.last_diff.download:
                    if is_game_running():
                        self.error(self.tr("err_game_running_apply"))
                    else:
                        self.download_bundle()
            run_async(worker, name="keep-restore", bus=self.bus)
        return self.local_keep_state()

    def _after_keep_change(self) -> None:
        """Пересчитать таблицу и перезапустить раздачу с новыми приоритетами файлов."""
        mods_dir = self.cfg.get("mods_dir", "").strip()
        manifest = self.v2_manifest
        if manifest and mods_dir and not self.v2_updating and not self._is_busy:
            try:
                mods_root = Path(mods_dir)
                qd = self._local_diff(manifest, mods_root)
                mod_fp = mod_fingerprints(manifest)
                bad_mods = set(qd["by_mod_missing"]) | set(qd["by_mod_changed"])
                self.local_mods_map = self._build_local_map(mods_root, mod_fp, bad_mods)
                self._store_kept(qd)
                self.apply_diff({
                    "server_manifest_hash": (self.v2_build or {}).get("build_id", ""),
                    "download": [{"id": m} for m in sorted(bad_mods, key=str.casefold)],
                    "delete": self._orphan_tops(qd, mod_fp),
                    "_context": "internal",
                })
            except Exception as e:
                self.log(f"[KEEP] пересчёт не удался: {e}")
        else:
            self.bus.emit("local_keep", self.local_keep_state())
        # раздача держит старые приоритеты: при проверке кусков она перезаписала бы
        # только что отмеченный файл — перезапускаем
        if (not self.v2_updating and self.v2_engine is not None
                and self.v2_engine.handle is not None and self.cfg.get("p2p_share", True)):
            self.v2_engine.stop()
            self.try_start_seed_engine()

    def _mark_build_applied(self, build_id: str) -> None:
        """
        Моды совпадают со сборкой. Раньше номер запоминался только после загрузки,
        и после проверки, где качать нечего, автопроверка каждый раз писала «доступны обновления».
        """
        build_id = str(build_id or "").strip()
        if not build_id or self.cfg.get("last_server_manifest_hash") == build_id:
            return
        self.cfg["last_server_manifest_hash"] = build_id
        self.cfg["pending_update"] = False
        self.cfg["pending_update_hash"] = ""
        self.save_config()

    def _build_local_map(self, mods_root: Path, mod_fp: dict, bad_mods: set) -> dict:
        """Карта локальных модов: отпечаток сервера, local-differs или extra."""
        local_map = {}
        for top in local_top_dirs(mods_root):
            if top in mod_fp:
                local_map[top] = mod_fp[top] if top not in bad_mods else "local-differs"
            else:
                local_map[top] = "extra"
        return local_map

    # ------------------------------------------------------------------
    # обработка результата сравнения
    # ------------------------------------------------------------------

    def apply_diff(self, diff: dict) -> None:
        server_hash = str(diff.get("server_manifest_hash", "")).strip()
        context = str(diff.get("_context", "manual"))
        download = diff.get("download", []) or []
        delete = diff.get("delete", []) or []

        self.last_diff = DiffResult(server_hash, download, delete)
        self.log(f"[DIFF] download={len(download)} delete={len(delete)} "
                 f"server_manifest_hash={server_hash}")
        self.push_rows()

        if context != "internal":
            if download or delete:
                self.toast(self.tr("toast_updates_available",
                                   dl=len(download), rm=len(delete)))
            elif context == "manual":
                self.toast(self.tr("toast_up_to_date"))

            # только лишние моды — убираем автоматически, один раз на сборку
            if not download and delete:
                if not is_game_running():
                    if not self.fixing_extras and server_hash != self._last_extras_fix_hash:
                        self._last_extras_fix_hash = server_hash
                        self.log("[AUTO] Only extras found -> moving to disabled_mods automatically")
                        self.fix_extras()
                else:
                    self.log("[AUTO] Extras found but game is running -> fix postponed")
                    self.toast(self.tr("toast_extras_detected"))

        if bool(self.cfg.get("auto_mode", False)) and context == "auto":
            if is_game_running() or not self._auto_pipeline_running:
                self.push_action_state()
                return
            if not self._auto_target_hash:
                self._auto_target_hash = server_hash
            if self._auto_target_hash and server_hash and server_hash != self._auto_target_hash:
                self.push_action_state()
                return
            if download and not self._auto_download_started:
                self._auto_download_started = True
                self.log("[AUTO] Updates found -> auto download")
                self.download_bundle()

        self.push_action_state()
        if not self.poll_timer.active:
            self.poll_timer.start()

    # ------------------------------------------------------------------
    # лишние моды
    # ------------------------------------------------------------------

    def fix_extras(self) -> None:
        if self.fixing_extras:
            self.log("[AUTO] Extras fix already running -> skip")
            return
        if is_game_running():
            self.error(self.tr("err_game_running_fix"))
            return
        if not self.last_diff or not self.last_diff.delete:
            return
        if not self.v2_manifest:
            self.error("Нет данных сборки — выполни проверку")
            return
        mods_dir = self.cfg.get("mods_dir", "").strip()
        if not mods_dir:
            self.error(self.tr("err_missing_server_url"))
            return

        self.fixing_extras = True
        run_async(self._fix_extras_worker, mods_dir, name="fix-extras", bus=self.bus)

    def _fix_extras_worker(self, mods_dir: str) -> None:
        self.set_busy(True)
        try:
            mods_root = Path(mods_dir)
            server_ids = {m.get("id") for m in self.server_mods
                          if isinstance(m, dict) and m.get("id")}
            keep = self.local_keep()

            for mod_id in list(self.last_diff.delete):
                if modsync_v2.keep_protects_top(str(mod_id), keep):
                    continue
                p = mods_root / str(mod_id)
                if p.exists():
                    move_to_disabled(mods_root, p, "server_removed", self.log)

            strict_cleanup_to_disabled(mods_root, server_ids, self.log,
                                       protected=lambda name: modsync_v2.keep_protects_top(name, keep))

            manifest = self.v2_manifest or {}
            qd = self._local_diff(manifest, mods_root)
            mod_fp = mod_fingerprints(manifest)
            bad_mods = set(qd["by_mod_missing"]) | set(qd["by_mod_changed"])
            orphan_tops = self._orphan_tops(qd, mod_fp)
            self._store_kept(qd)
            self.local_mods_map = self._build_local_map(mods_root, mod_fp, bad_mods)

            self.apply_diff({
                "server_manifest_hash": (self.v2_build or {}).get("build_id", ""),
                "download": [{"id": m} for m in sorted(bad_mods, key=str.casefold)],
                "delete": orphan_tops,
                "_context": "internal",
            })
            if not bad_mods and not orphan_tops:
                self.toast(self.tr("toast_extras_moved"))
                self._mark_build_applied((self.v2_build or {}).get("build_id", ""))
        except Exception as e:
            self.error(str(e))
        finally:
            self.fixing_extras = False
            self.set_busy(False)

    # ------------------------------------------------------------------
    # загрузка
    # ------------------------------------------------------------------

    def _finish_update(self, ok: bool) -> None:
        """Сигнал для сценария «Играть»: обновление закончилось успехом или нет."""
        self._update_ok = ok
        self._update_done.set()

    def download_bundle(self) -> bool:
        """
        Обновление одним действием: сверка по хешам и докачка дельты в папку Mods.
        Возвращает True, если загрузка запущена.
        """
        if not self.last_diff:
            return False
        if is_game_running():
            self.error(self.tr("err_game_running_apply"))
            return False
        if self.v2_updating:
            return True
        if not self.v2_manifest or not self.v2_build:
            self.error("Нет данных сборки — выполни проверку")
            return False

        base = self.base_url()
        mods_dir = self.cfg.get("mods_dir", "").strip()
        if not base or not mods_dir:
            self.error(self.tr("err_server_empty"))
            return False

        if self.v2_engine is None:
            try:
                self.v2_engine = modsync_v2.ClientEngine(listen_port=0, log_cb=self.log)
            except Exception as e:
                self.error(str(e))
                return False

        self._update_done.clear()
        self.v2_updating = True
        self._v2_build_poll_counter = 0
        self._v2_build_check_inflight = False
        self.push_action_state()
        run_async(self._download_worker, base, mods_dir, name="download", bus=self.bus)
        self.poll_timer.start()
        return True

    def _download_worker(self, base: str, mods_dir: str) -> None:
        engine = self.v2_engine
        share = bool(self.cfg.get("p2p_share", True))
        self.set_busy(True)
        self.bus.status(self.tr("st_get_torrent"))
        try:
            torrent_bytes = modsync_v2.fetch_bytes(base + "/api/v2/torrent" + self.sid_q())
            engine.set_share(share)
            engine.update(torrent_bytes, Path(mods_dir), base, share=share,
                          keep=self.effective_keep())
            self.bus.status(self.tr("st_checking"))
            # дальше прогресс отслеживает poll_timer
        except Exception as e:
            self.v2_updating = False
            self.push_action_state()
            self.error(str(e))
            self.set_busy(False)
            self._finish_update(False)

    def cancel_update(self) -> None:
        if not self.v2_updating:
            return
        self.v2_updating = False
        if self.v2_engine is not None:
            try:
                self.v2_engine.stop()
            except Exception:
                pass
        self._finish_update(False)
        self.set_busy(False)
        self.bus.status(self.tr("st_cancelled"))
        self.log("[V2] Загрузка отменена пользователем")
        self.push_action_state()

    def on_build_changed_midflight(self, new_build: dict) -> None:
        """
        Сервер опубликовал новую сборку во время загрузки: прежний рой мёртв,
        сид ушёл на новый infohash — перезапускаемся на актуальный торрент.
        """
        if not self.v2_updating:
            return
        self.toast(self.tr("toast_build_changed"))
        if self.v2_engine is not None:
            try:
                self.v2_engine.stop()
            except Exception:
                pass
        self.v2_updating = False
        base = self.base_url()

        def refetch():
            try:
                b = new_build or modsync_v2.fetch_json(base + "/api/v2/build")
                m = json.loads(modsync_v2.fetch_bytes(
                    base + "/api/v2/manifest" + self.sid_q()).decode("utf-8"))
                self.v2_build = b
                self.v2_manifest = m
            except Exception as e:
                self.error(f"Не удалось получить новую сборку: {e}")
                self.set_busy(False)
                self._finish_update(False)
                return
            if not self.download_bundle():
                self._finish_update(False)

        run_async(refetch, name="rebuild", bus=self.bus)

    # ------------------------------------------------------------------
    # опрос движка
    # ------------------------------------------------------------------

    def _v2_poll(self) -> None:
        if self.v2_engine is None:
            if self.cfg.get("p2p_share", True):
                self.bus.emit("p2p", {"key": "st_seed_starting", "level": "warn"})
            else:
                self.bus.emit("p2p", {"key": "st_p2p_disabled", "level": "idle"})
            return

        for msg in self.v2_engine.pump_alerts():
            self.log(msg)

        p = self.v2_engine.progress()
        if not p.get("active"):
            if self.v2_updating:
                return  # торрент ещё добавляется в рабочем потоке
            self.bus.emit("p2p", {"key": "st_seed_starting", "level": "warn"})
            return

        pct = int(p["progress"] * 100)
        speed_mbs = p["download_rate"] / (1024 * 1024)

        if self.v2_updating:
            self._poll_downloading(p, pct, speed_mbs)
        else:
            self._poll_seeding(p)

    def _poll_downloading(self, p: dict, pct: int, speed_mbs: float) -> None:
        state = p["state"]
        peers = p["peers"]

        # раз в ~20 секунд проверяем, не сменилась ли сборка на сервере
        self._v2_build_poll_counter += 1
        if self._v2_build_poll_counter >= 20 and not self._v2_build_check_inflight:
            self._v2_build_poll_counter = 0
            self._v2_build_check_inflight = True
            base = self.base_url()
            cur_id = (self.v2_build or {}).get("build_id", "")

            def check_build():
                try:
                    b = modsync_v2.fetch_json(base + "/api/v2/build", timeout=6)
                    new_id = b.get("build_id", "")
                    if new_id and cur_id and new_id != cur_id:
                        self.log(f"[V2] Сборка изменилась во время загрузки: "
                                 f"{cur_id} -> {new_id}, перезапускаю на новую")
                        self.on_build_changed_midflight(b)
                except Exception:
                    pass
                finally:
                    self._v2_build_check_inflight = False

            run_async(check_build, name="build-check", bus=self.bus)

        if state != self._v2_last_state:
            self._v2_last_state = state
            self.log(f"[V2] состояние: {state}")
            self._v2_last_logged_pct = -1
            if state == "downloading" and self.v2_engine and self.v2_engine.handle:
                try:
                    self.v2_engine.handle.force_reannounce(0, -1)
                    self.log("[V2] Запрашиваю свежий список пиров…")
                except Exception:
                    pass

        if state == "checking":
            self.bus.status(self.tr("st_verify", pct=pct))
            self.bus.emit("p2p", {"key": "p2p_verifying", "pct": pct, "level": "warn"})
            log_pct = (pct // 25) * 25
            if log_pct > self._v2_last_logged_pct:
                self._v2_last_logged_pct = log_pct
                self.log(f"[V2] Проверка файлов: {pct}%")
        else:
            self.bus.status(self.tr("st_downloading", pct=pct,
                                    spd=f"{speed_mbs:.1f}", peers=peers))
            self.bus.emit("p2p", {"key": "p2p_downloading", "pct": pct, "peers": peers,
                                  "level": "ok" if peers > 0 else "warn"})
            log_pct = (pct // 10) * 10
            if log_pct > self._v2_last_logged_pct:
                self._v2_last_logged_pct = log_pct
                self.log(f"[V2] Загрузка: {pct}% · {speed_mbs:.1f} МБ/с · {peers} пир")

        self.bus.progress(pct, speed_mbs)
        self._push_mod_progress()

        if p.get("done"):
            self._on_download_done()

    def _push_mod_progress(self) -> None:
        """Прогресс по каждому моду — данные для полосок в таблице."""
        try:
            mp = self.v2_engine.mod_progress()
        except Exception:
            return
        if not mp:
            return
        self.bus.emit("mod_progress", {
            name: {"done": done, "total": total,
                   "pct": int(done * 100 / total) if total else 0}
            for name, (done, total) in mp.items()
        })

    def _poll_seeding(self, p: dict) -> None:
        up_mbs = p["upload_rate"] / (1024 * 1024)
        peers = p["peers"]
        st = self.v2_engine.seeding_status()
        if st["port_open"]:
            if peers > 0 or up_mbs > 0.05:
                self.bus.emit("p2p", {"key": "st_seed_ok", "method": st["port_method"],
                                      "spd": f"{up_mbs:.1f}", "peers": peers, "level": "ok"})
            else:
                self.bus.emit("p2p", {"key": "st_seed_ok_idle",
                                      "method": st["port_method"], "level": "ok"})
        elif not st["port_mapping_done"]:
            self.bus.emit("p2p", {"key": "st_seed_checking", "level": "warn"})
        else:
            self.bus.emit("p2p", {"key": "st_seed_no_port", "level": "off"})

    def _on_download_done(self) -> None:
        self.v2_updating = False
        self.push_action_state()
        mods_dir = Path(self.cfg.get("mods_dir", "").strip())
        manifest = self.v2_manifest or {}
        build = self.v2_build or {}
        run_async(self._finalize_worker, manifest, mods_dir, build,
                  name="finalize", bus=self.bus)

    def _finalize_worker(self, manifest: dict, mods_dir: Path, build: dict) -> None:
        verified = False
        try:
            self.bus.status(self.tr("st_applying"))
            modsync_v2.finalize_build(manifest, mods_dir, log_cb=self.log,
                                      local_keep=self.local_keep())

            qd = self._local_diff(manifest, mods_dir)
            self._store_kept(qd)
            verified = not qd["need_update"]
            if qd["need_update"]:
                self.log(f"[VERIFY] NOT OK: missing={len(qd['missing'])} "
                         f"changed={len(qd['changed'])}")
                for p in (qd["missing"][:5] + qd["changed"][:5]):
                    self.log(f"[VERIFY]   -> {p}")
                self.toast(self.tr("toast_verify_failed"))
                self.bus.status(self.tr("st_verify_failed"))
            else:
                self.log("[VERIFY] OK: client is up-to-date")
                self.toast(self.tr("toast_update_applied"))
                self.bus.status(self.tr("st_up_to_date"))
                self.cfg["last_server_manifest_hash"] = build.get("build_id", "")
                self.cfg["pending_update"] = False
                self.cfg["pending_update_hash"] = ""
                self.save_config()

            if self._auto_pipeline_running:
                self._auto_pipeline_running = False
                self._auto_target_hash = ""
                self._auto_download_started = False

            if self.v2_engine is not None:
                self.v2_engine.on_completed_apply_share_policy()

            # пересчитать карту локальных модов, иначе таблица покажет старые статусы
            mod_fp = mod_fingerprints(manifest)
            bad_mods = set(qd["by_mod_missing"]) | set(qd["by_mod_changed"])
            self.local_mods_map = self._build_local_map(mods_dir, mod_fp, bad_mods)

            self.apply_diff({
                "server_manifest_hash": build.get("build_id", ""),
                "download": [{"id": m} for m in sorted(bad_mods, key=str.casefold)],
                "delete": [],
                "_context": "internal",
            })
        except Exception as e:
            verified = False
            self.error(str(e))
        finally:
            self.set_busy(False)
            self._finish_update(verified)

    # ------------------------------------------------------------------
    # лаунчер: сервер для подключения и сценарий «Играть»
    # ------------------------------------------------------------------

    def current_server(self) -> dict:
        """
        Куда подключаться в игре. Игровой порт: ручная правка игрока,
        затем данные мастер-сервера, затем стандартный 26900.
        """
        url = self.cfg.get("server_url", "").strip()
        entry = next((s for s in self.servers if s.get("url") == url), None)
        host = (urllib.parse.urlparse(url).hostname or "") if url else ""

        overrides = self.cfg.get("game_port_overrides") or {}
        try:
            override = int(overrides.get(url) or 0)
        except (TypeError, ValueError):
            override = 0

        if override and 0 < override < 65536:
            game_port, port_source = override, "manual"
        elif entry and entry.get("game_port"):
            game_port, port_source = entry["game_port"], "master"
        else:
            game_port, port_source = launcher.DEFAULT_GAME_PORT, "default"

        return {
            "url": url,
            "name": (entry or {}).get("name") or host,
            "host": host,
            "online": (entry or {}).get("online"),
            "listed": entry is not None,
            "game_port": game_port,
            "port_source": port_source,
            "eac": (entry or {}).get("eac"),
            "has_password": (entry or {}).get("has_password"),
            "whitelist": (entry or {}).get("whitelist"),
        }

    def set_game_port_override(self, port: int | None) -> None:
        url = self.cfg.get("server_url", "").strip()
        overrides = dict(self.cfg.get("game_port_overrides") or {})
        if port and 0 < int(port) < 65536:
            overrides[url] = int(port)
        else:
            overrides.pop(url, None)
        self.cfg["game_port_overrides"] = overrides
        self.save_config()
        self.bus.emit("server_info", self.current_server())

    def launch_options(self) -> launcher.LaunchOptions:
        return launcher.LaunchOptions.from_config(self.cfg)

    def set_launch_options(self, patch: dict) -> dict:
        opts = self.launch_options()
        for key in ("eac", "skip_intro", "skip_news"):
            if key in patch:
                setattr(opts, key, bool(patch[key]))
        if "extra_args" in patch:
            opts.extra_args = str(patch["extra_args"] or "")[:500]
        self.cfg.update(opts.to_config())
        self.save_config()
        return self.launch_options_dict()

    def launch_options_dict(self) -> dict:
        o = self.launch_options()
        return {"eac": o.eac, "skip_intro": o.skip_intro,
                "skip_news": o.skip_news, "extra_args": o.extra_args}

    def _play_step(self, step: str, **extra) -> None:
        self.play_step = step
        self.bus.emit("play_state", {"step": step, **extra})

    def _play_cancelled(self) -> bool:
        if self._play_cancel.is_set():
            self._play_step("cancelled")
            self.log("[PLAY] Отменено")
            return True
        return False

    def play(self, force: bool = False, connect_only: bool = False) -> bool:
        """
        Запускает сценарий в фоне. force — пропустить предупреждение о режиме EAC.
        connect_only — игра уже открыта, нужно только подключиться.
        """
        with self._play_lock:
            if self._play_running:
                return False
            self._play_running = True
        self._play_cancel.clear()
        run_async(self._play_worker, force, connect_only, name="play", bus=self.bus)
        return True

    def cancel_play(self) -> None:
        self._play_cancel.set()
        if self.v2_updating:
            self.cancel_update()

    def _play_worker(self, force: bool, connect_only: bool) -> None:
        try:
            self._run_play(force, connect_only)
        except Exception as e:
            self._play_step("error", message=str(e))
            self.error(str(e))
        finally:
            with self._play_lock:
                self._play_running = False
            # конечные шаги остаются видны в интерфейсе; прочие значат, что сценарий прервался
            if self.play_step not in ("error", "cancelled", "eac_mismatch", "done",
                                      "menu_timeout", "connect_unconfirmed"):
                self._play_step("idle")

    def _run_play(self, force: bool, connect_only: bool) -> None:
        server = self.current_server()
        opts = self.launch_options()
        game_running = is_game_running()

        if not server["host"]:
            self._play_step("error", message=self.tr("err_server_empty"))
            self.error(self.tr("err_server_empty"))
            return

        # режим EAC сервера известен и не совпадает — подключение не пройдёт
        if not force and server["eac"] is not None and server["eac"] != opts.eac and not game_running:
            self._play_step("eac_mismatch", server_eac=server["eac"], launch_eac=opts.eac)
            return

        if not connect_only:
            if not self._play_sync(game_running):
                return
            if self._play_cancelled():
                return

        log_path = None
        if not is_game_running():
            game_exe = self.cfg.get("game_exe", "").strip()
            if not game_exe:
                self._play_step("error", message=self.tr("err_game_not_set"))
                self.error(self.tr("err_game_not_set"))
                return

            self._play_step("starting_steam")
            if not launcher.ensure_steam(self.log, cancel=self._play_cancel):
                if self._play_cancelled():
                    return
                self._play_step("error", message=self.tr("err_steam_not_running"))
                self.error(self.tr("err_steam_not_running"))
                return

            plan = launcher.build_launch(game_exe, opts, launcher.new_log_path())
            self._play_step("launching")
            self.log(f"[PLAY] Запуск: {plan.exe.name} {' '.join(plan.args)}")
            launcher.launch(plan)
            log_path = plan.log_file
        else:
            log_path = launcher.latest_game_log()

        if self._play_cancelled():
            return

        self._play_step("waiting_menu")
        if not launcher.wait_for_menu(log_path, cancel=self._play_cancel):
            if self._play_cancelled():
                return
            if not is_game_running():
                self._play_step("error", message=self.tr("err_game_closed"))
                self.log("[PLAY] Игра закрылась до загрузки меню")
                return
            # меню не распознали, но игра работает — даём игроку подключиться вручную
            self._play_step("menu_timeout")
            self.log("[PLAY] Не дождался меню по логу — подключение вручную")
            return

        self._play_connect(server, log_path)

    def _play_sync(self, game_running: bool) -> bool:
        """Проверка и обновление модов перед запуском. False — сценарий остановлен."""
        prereq = self._check_prereqs()
        if prereq is None:
            self._play_step("error", code="prereq")
            return False

        self._play_step("checking")
        if not self._check_worker(*prereq, "play"):
            self._play_step("error", code="check")
            return False

        # уборка лишних модов запускается проверкой в фоне — ждём её
        while self.fixing_extras and not self._play_cancel.is_set():
            time.sleep(0.3)
        if self._play_cancelled():
            return False

        if self.last_diff and self.last_diff.download:
            if game_running:
                self._play_step("error", message=self.tr("err_game_running_apply"))
                self.error(self.tr("err_game_running_apply"))
                return False
            self._play_step("updating")
            if not self.download_bundle():
                self._play_step("error", code="download")
                return False
            while not self._update_done.wait(0.5):
                if self._play_cancel.is_set():
                    self.cancel_update()
                    break
            if self._play_cancelled():
                return False
            if not self._update_ok:
                self._play_step("error", message=self.tr("toast_verify_failed"))
                return False
        return True

    def _play_connect(self, server: dict, log_path) -> None:
        host = launcher.resolve_game_host(server["host"])
        port = server["game_port"]
        self._play_step("connecting", host=host, port=port)
        for attempt in (1, 2):
            url = launcher.connect(host, port)
            self.log(f"[PLAY] {url} (попытка {attempt})")
            if launcher.wait_for_connecting(log_path, timeout=20, cancel=self._play_cancel):
                self.log("[PLAY] Игра подключается к серверу")
                self._play_step("done", host=host, port=port)
                self.bus.emit("minimize_to_tray", None)
                return
            if self._play_cancelled():
                return
        # лог не подтвердил подключение — возможно, лог пишется в другой файл
        self._play_step("connect_unconfirmed", host=host, port=port)
        self.bus.emit("minimize_to_tray", None)

    # ------------------------------------------------------------------
    # раздача
    # ------------------------------------------------------------------

    def set_share(self, share: bool) -> None:
        self.cfg["p2p_share"] = bool(share)
        self.save_config()
        if self.v2_engine is not None:
            self.v2_engine.set_share(bool(share))
        self.log("[V2] Раздача: " + ("вкл" if share else "выкл"))
        if share and self.v2_engine is None:
            self.try_start_seed_engine()
        run_async(self.send_heartbeat, name="heartbeat", bus=self.bus)

    def try_start_seed_engine(self) -> None:
        """Запускает раздачу сразу, если моды уже актуальны."""
        b = self.cfg.get("server_url", "").strip().rstrip("/")
        mods_dir = self.cfg.get("mods_dir", "").strip()
        if not b or not mods_dir:
            return

        # без SteamID сервер в режиме вайтлиста отвечает 403 — раздача при старте не включалась
        sid_q = self.sid_q()

        def worker():
            try:
                torrent_bytes = modsync_v2.fetch_bytes(b + "/api/v2/torrent" + sid_q)
                # keep_local сервера нужен до старта раздачи: без него libtorrent при
                # проверке кусков перезаписал бы файлы, которые игрок правит сам
                if self.v2_manifest is None:
                    try:
                        self.v2_manifest = json.loads(
                            modsync_v2.fetch_bytes(b + "/api/v2/manifest" + sid_q).decode("utf-8"))
                    except Exception as e:
                        self.log(f"[V2] манифест для раздачи не получен: {e}")
                self.on_seed_ready(torrent_bytes, b, mods_dir)
            except Exception as e:
                self.log(f"[V2] не удалось получить торрент: {e}")

        run_async(worker, name="seed", bus=self.bus)

    def on_seed_ready(self, torrent_bytes: bytes, base_url: str, mods_dir: str) -> None:
        if self.v2_updating:
            return  # идёт загрузка — не трогаем
        if self.v2_engine is not None and self.v2_engine.handle is not None:
            return  # уже активен
        try:
            if self.v2_engine is None:
                self.v2_engine = modsync_v2.ClientEngine(listen_port=0, log_cb=self.log)
            # seed_mode=True: файлы только что проверены quick_local_diff,
            # хэш-проверку libtorrent можно пропустить. Если есть файлы «не перезаписывать»,
            # движок сам перейдёт на полную проверку с приоритетом 0 для них.
            self.v2_engine.update(torrent_bytes, Path(mods_dir), base_url,
                                  share=True, seed_mode=True, keep=self.effective_keep())
            self.log("[V2] P2P раздача запущена")
            self.poll_timer.start()
        except Exception as e:
            self.log(f"[V2] ошибка старта раздачи: {e}")

    def send_heartbeat(self) -> None:
        if self.v2_updating:
            return
        base = self.cfg.get("server_url", "").strip().rstrip("/")
        steamid = self.cfg.get("steamid", "").strip()
        if not base or not steamid:
            return
        payload = {
            "steamid": steamid,
            "p2p": bool(self.cfg.get("p2p_share", True)),
            "bt_port": self.v2_engine.port if self.v2_engine is not None else 0,
        }
        try:
            req = urllib.request.Request(
                base + "/api/v2/heartbeat",
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"})
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            opener.open(req, timeout=5)
        except Exception:
            pass
