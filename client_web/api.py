"""
Мост между интерфейсом в webview и логикой синхронизации.
Каждый публичный метод вызывается из JS как pywebview.api.<имя>().
"""
from pathlib import Path

import webview

from core import steam
from core.config import (APP_VERSION, APPDATA_DIR, CHECK_INTERVAL_OPTIONS_MIN,
                         CONFIG_PATH, DEFAULT_CHECK_INTERVAL_MIN)
from core.events import EventBus, run_async
from core.game import find_game_exe, is_game_running, open_in_explorer
from core.i18n import TRANSLATIONS
from core.sync import SyncController


class Api:
    """Публичная поверхность для JS. Методы возвращают простые типы."""

    def __init__(self, bus: EventBus):
        self._bus = bus
        self._sync = SyncController(bus)
        self._window: webview.Window | None = None
        self._tray = None

    # ------------------------------------------------------------------
    # подключение окна и трея
    # ------------------------------------------------------------------

    def _attach(self, window, tray=None) -> None:
        self._window = window
        self._tray = tray

    # ------------------------------------------------------------------
    # начальное состояние
    # ------------------------------------------------------------------

    def get_bootstrap(self) -> dict:
        """Всё, что нужно интерфейсу при первой отрисовке."""
        return {
            "translations": TRANSLATIONS,
            "state": self._sync.snapshot(),
            "version": APP_VERSION,
            "config_path": str(CONFIG_PATH),
            "appdata": str(APPDATA_DIR),
            "intervals": CHECK_INTERVAL_OPTIONS_MIN,
        }

    def ui_ready(self) -> bool:
        """JS сообщает, что отрисовался — запускаем фоновые задачи."""
        self._sync.start()
        return True

    def js_error(self, message: str) -> bool:
        """Ошибки JavaScript попадают в client.log — иначе их не увидеть без devtools."""
        print(f"[JS] {message}", flush=True)
        return True

    # ------------------------------------------------------------------
    # настройки
    # ------------------------------------------------------------------

    def set_lang(self, lang: str) -> bool:
        lang = "ru" if lang not in ("ru", "en") else lang
        self._sync.lang = lang
        self._sync.cfg["lang"] = lang
        self._sync.save_config()
        return True

    def set_server_url(self, url: str) -> bool:
        self._sync.cfg["server_url"] = (url or "").strip()
        self._sync.save_config()
        self._sync.log(f"[CFG] server={self._sync.cfg['server_url']}")
        self._bus.emit("server_info", self._sync.current_server())
        return True

    # ------------------------------------------------------------------
    # лаунчер
    # ------------------------------------------------------------------

    def play(self, force: bool = False) -> bool:
        return self._sync.play(force=bool(force))

    def connect_to_server(self) -> bool:
        """Игра уже открыта: только подключиться к выбранному серверу."""
        return self._sync.play(force=True, connect_only=True)

    def cancel_play(self) -> bool:
        self._sync.cancel_play()
        return True

    def set_launch_options(self, patch: dict) -> dict:
        return self._sync.set_launch_options(patch if isinstance(patch, dict) else {})

    def set_game_port(self, port) -> dict:
        try:
            value = int(port) if str(port).strip() else None
        except (TypeError, ValueError):
            value = None
        self._sync.set_game_port_override(value)
        return self._sync.current_server()

    # ------------------------------------------------------------------
    # мастер первого запуска
    # ------------------------------------------------------------------

    def detect_steam_account(self) -> dict:
        """SteamID из локальных файлов Steam — без входа через браузер."""
        import modsync_v2
        try:
            accounts = modsync_v2.read_steam_accounts() or []
        except Exception:
            accounts = []
        if not accounts:
            return {"found": False}
        acc = accounts[0]
        return {"found": True, "steamid": acc.get("steamid", ""),
                "name": acc.get("persona") or acc.get("name") or ""}

    def complete_setup(self) -> bool:
        self._sync.complete_setup()
        self._sync.log("[SETUP] Первичная настройка завершена")
        # проверку при старте мастер откладывал — запускаем её сейчас.
        # Без SteamID проверка сразу показала бы ошибку, поэтому ждём нажатия «Играть».
        if self._sync.cfg.get("steamid", "").strip():
            self._sync.start_check("manual")
        return True

    def restart_setup(self) -> bool:
        self._sync.cfg["setup_done"] = False
        self._sync.save_config()
        return True

    def set_manual_server(self, manual: bool) -> bool:
        self._sync.cfg["manual_server"] = bool(manual)
        self._sync.save_config()
        return True

    def set_steamid(self, steamid: str) -> bool:
        self._sync.cfg["steamid"] = (steamid or "").strip()
        self._sync.save_config()
        return True

    def set_autocheck(self, enabled: bool, interval_min: int | None = None) -> bool:
        self._sync.cfg["auto_check_enabled"] = bool(enabled)
        if interval_min is not None:
            iv = int(interval_min)
            if iv not in CHECK_INTERVAL_OPTIONS_MIN:
                iv = DEFAULT_CHECK_INTERVAL_MIN
            self._sync.cfg["check_interval_min"] = iv
        self._sync.save_config()
        self._sync.apply_autocheck_settings()
        return True

    def set_auto_mode(self, enabled: bool) -> bool:
        self._sync.cfg["auto_mode"] = bool(enabled)
        self._sync.save_config()
        self._sync.log(f"[AUTO] auto_mode={'ON' if enabled else 'OFF'}")
        self._sync.toast(self._sync.tr("toast_automode_on" if enabled else "toast_automode_off"))
        return True

    def set_share(self, enabled: bool) -> bool:
        self._sync.set_share(bool(enabled))
        return True

    # ------------------------------------------------------------------
    # пути к игре
    # ------------------------------------------------------------------

    def _apply_game_path(self, exe_path: Path) -> dict:
        mods_dir = exe_path.parent / "Mods"
        self._sync.cfg["game_exe"] = str(exe_path)
        self._sync.cfg["mods_dir"] = str(mods_dir)
        self._sync.save_config()
        self._sync.log(f"[GAME] exe={exe_path}")
        self._sync.log(f"[GAME] mods={mods_dir}")
        payload = {"game_exe": str(exe_path), "mods_dir": str(mods_dir)}
        self._bus.emit("config", payload)
        return payload

    def auto_find_game(self) -> dict:
        found = find_game_exe()
        if found is None:
            return {"found": False}
        self._sync.log(f"[GAME] Auto-detected: {found}")
        return {"found": True, **self._apply_game_path(found)}

    def select_game_exe(self) -> dict:
        if self._window is None:
            return {"found": False}
        result = self._window.create_file_dialog(
            webview.FileDialog.OPEN, allow_multiple=False,
            file_types=("Executable (*.exe)", "All files (*.*)"))
        if not result:
            return {"found": False}
        path = Path(result[0])
        if path.name.lower() not in ("7daystodie.exe", "7daystodie_eac.exe"):
            self._sync.log(f"[GAME] Выбран неожиданный файл: {path.name}")
        return {"found": True, **self._apply_game_path(path)}

    def select_mods_dir(self) -> dict:
        if self._window is None:
            return {"found": False}
        start = self._sync.cfg.get("mods_dir", "") or self._sync.cfg.get("game_exe", "")
        result = self._window.create_file_dialog(
            webview.FileDialog.FOLDER, directory=str(Path(start).parent) if start else "")
        if not result:
            return {"found": False}
        mods_dir = str(result[0])
        self._sync.cfg["mods_dir"] = mods_dir
        self._sync.save_config()
        self._sync.log(f"[GAME] mods={mods_dir}")
        self._bus.emit("config", {"mods_dir": mods_dir})
        return {"found": True, "mods_dir": mods_dir}

    # ------------------------------------------------------------------
    # Steam
    # ------------------------------------------------------------------

    def steam_login(self) -> bool:
        def on_success(steamid: str):
            self._sync.cfg["steamid"] = steamid
            self._sync.save_config()
            self._sync.log(f"[AUTH] SteamID set: {steamid}")
            self._bus.emit("config", {"steamid": steamid})
            self._sync.toast(self._sync.tr("toast_steam_ok"))

        def on_error(msg: str):
            self._sync.error(f"Steam login failed: {msg}")

        steam.start_login(on_success, on_error, self._sync.log)
        self._sync.toast(self._sync.tr("toast_steam_opening"))
        return True

    def steam_change_account(self) -> bool:
        self._sync.cfg["steamid"] = ""
        self._sync.save_config()
        self._sync.log("[AUTH] SteamID cleared. Login again if needed.")
        self._bus.emit("config", {"steamid": ""})
        self._sync.toast(self._sync.tr("toast_steam_cleared"))
        return True

    # ------------------------------------------------------------------
    # действия синхронизации
    # ------------------------------------------------------------------

    def ping(self) -> bool:
        self._sync.ping()
        return True

    def check_updates(self) -> bool:
        self._sync.start_check("manual")
        return True

    def download(self) -> bool:
        self._sync.download_bundle()
        return True

    def cancel_update(self) -> bool:
        self._sync.cancel_update()
        return True

    def fix_extras(self) -> bool:
        self._sync.fix_extras()
        return True

    # ------------------------------------------------------------------
    # «Мои изменения»: свои моды и свои файлы
    # ------------------------------------------------------------------

    def local_tree(self, rel: str = "") -> dict:
        return self._sync.local_tree(str(rel or ""))

    def local_keep_state(self) -> dict:
        return self._sync.local_keep_state()

    def set_local_keep(self, rel: str, on: bool) -> dict:
        return self._sync.set_local_keep(str(rel or ""), bool(on))

    def restore_server_version(self, rel: str) -> dict:
        return self._sync.restore_server_version(str(rel or ""))

    def open_local_path(self, rel: str) -> bool:
        mods_dir = self._sync.cfg.get("mods_dir", "").strip()
        if not mods_dir:
            return False
        root = Path(mods_dir)
        path = root / str(rel or "")
        try:
            path.resolve().relative_to(root.resolve())
        except ValueError:
            return False
        if not path.exists():
            return False
        open_in_explorer(path if path.is_dir() else path.parent)
        return True

    def refresh_servers(self) -> bool:
        run_async(self._sync.fetch_server_list, name="server-list", bus=self._bus)
        return True

    # ------------------------------------------------------------------
    # проводник и ссылки
    # ------------------------------------------------------------------

    def open_mods_folder(self) -> bool:
        path = self._sync.cfg.get("mods_dir", "").strip() or str(APPDATA_DIR)
        open_in_explorer(path)
        return True

    def open_mod_folder(self, mod_id: str) -> bool:
        mods_dir = self._sync.cfg.get("mods_dir", "").strip()
        if not mods_dir or not mod_id:
            return False
        path = Path(mods_dir) / mod_id
        if not path.exists():
            self._sync.log(f"[INFO] Folder not found: {path}")
            return False
        open_in_explorer(path)
        return True

    def open_url(self, url: str) -> bool:
        import webbrowser
        if url.startswith(("http://", "https://")):
            webbrowser.open(url)
            return True
        return False

    # ------------------------------------------------------------------
    # окно
    # ------------------------------------------------------------------

    def quit_app(self) -> bool:
        self._sync.shutdown()
        if self._tray is not None:
            try:
                self._tray.stop()
            except Exception:
                pass
        if self._window is not None:
            self._window.destroy()
        return True

    def game_running(self) -> bool:
        return is_game_running()
