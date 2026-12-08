"""
Мост между интерфейсом ModSync Server и контроллером.
Публичные методы вызываются из JS как pywebview.api.<имя>().
Всё внутреннее — с подчёркиванием, иначе pywebview выставит его в JS.
"""
import os
from pathlib import Path

import webview

from core import backend as B
from core.controller import ServerController
from core.events import EventBus, run_async
from core.guide import open_whitelist_guide
from core.i18n import TRANSLATIONS


class Api:
    def __init__(self, bus: EventBus):
        self._bus = bus
        self._ctl = ServerController(bus)
        self._window = None

    def _attach(self, window) -> None:
        self._window = window

    # ── начальное состояние ───────────────────────────────────

    def get_bootstrap(self) -> dict:
        return {"translations": TRANSLATIONS, "state": self._ctl.snapshot()}

    def ui_ready(self) -> bool:
        self._ctl.start()
        return True

    def js_error(self, message: str) -> bool:
        print(f"[JS] {message}", flush=True)
        return True

    def set_lang(self, lang: str) -> bool:
        self._ctl.set_lang(lang)
        return True

    # ── сервер ────────────────────────────────────────────────

    def start_server(self) -> dict:
        return self._ctl.start_server()

    def stop_server(self) -> dict:
        return self._ctl.stop_server()

    # ── настройки ─────────────────────────────────────────────

    def select_mods_folder(self) -> dict:
        if self._window is None:
            return {"ok": False}
        start = self._ctl.cfg.get("mods_path", "")
        result = self._window.create_file_dialog(webview.FileDialog.FOLDER, directory=start or "")
        if not result:
            return {"ok": False}
        return {"ok": True, "settings": self._ctl.set_mods_path(str(result[0]))}

    def set_mods_path(self, path: str) -> dict:
        return self._ctl.set_mods_path(path)

    def set_server_name(self, name: str) -> bool:
        self._ctl.set_server_name(name)
        return True

    def select_serverconfig(self) -> dict:
        if self._window is None:
            return {"ok": False}
        mods = self._ctl.cfg.get("mods_path", "")
        start = str(Path(mods).parent) if mods else ""
        result = self._window.create_file_dialog(
            webview.FileDialog.OPEN, directory=start, allow_multiple=False,
            file_types=("XML files (*.xml)", "All files (*.*)"))
        if not result:
            return {"ok": False}
        return self._ctl.set_serverconfig(str(result[0]))

    def set_port(self, port) -> dict:
        return self._ctl.set_port(port)

    def set_auto_port(self, on: bool) -> dict:
        return self._ctl.set_auto_port(bool(on))

    def set_game_port(self, value) -> dict:
        return self._ctl.set_game_port_override(value)

    def set_autostart(self, on: bool) -> dict:
        return self._ctl.set_autostart(bool(on))

    def set_upnp(self, on: bool) -> bool:
        self._ctl.set_upnp(bool(on))
        return True

    def set_listing(self, on: bool) -> bool:
        self._ctl.set_listing(bool(on))
        return True

    def set_auto_publish(self, on: bool) -> bool:
        self._ctl.set_auto_publish(bool(on))
        return True

    def set_exclude_patterns(self, text: str) -> list:
        return self._ctl.set_exclude_patterns(text)

    def keep_tree(self, rel: str = "") -> dict:
        return self._ctl.keep_tree(str(rel or ""))

    def set_keep_local(self, rel: str, on: bool) -> dict:
        return self._ctl.set_keep_local(str(rel or ""), bool(on))

    def add_keep_mask(self, mask: str) -> dict:
        return self._ctl.add_keep_mask(str(mask or ""))

    def set_restart_watch(self, on: bool, delay=None) -> bool:
        self._ctl.set_restart_watch(bool(on), delay)
        return True

    # ── сборка и моды ─────────────────────────────────────────

    def scan(self) -> bool:
        self._ctl.scan()
        return True

    def publish(self) -> bool:
        self._ctl.trigger_publish()
        return True

    def apply_tracked_mods(self, ids) -> dict:
        return self._ctl.apply_tracked_mods(ids if isinstance(ids, list) else [])

    # ── доступ ────────────────────────────────────────────────

    def set_auth_mode(self, mode: str) -> bool:
        self._ctl.set_auth_mode(mode)
        return True

    def set_auth_url(self, url: str) -> bool:
        self._ctl.set_auth(url=url or "")
        return True

    def set_auth_key(self, key: str) -> bool:
        self._ctl.set_auth(key=key or "")
        return True

    def sync_auth_now(self) -> dict:
        return self._ctl.sync_auth_now()

    def open_whitelist_guide(self) -> bool:
        run_async(open_whitelist_guide, name="guide", bus=self._bus)
        return True

    def ban(self, steamid: str) -> dict:
        return self._ctl.ban(steamid, reason="banned from launcher panel")

    def unban(self, steamid: str) -> dict:
        return self._ctl.unban(steamid)

    def open_steam_profile(self, steamid: str) -> bool:
        sid = "".join(ch for ch in str(steamid) if ch.isdigit())
        if not sid:
            return False
        return self._ctl.open_url(f"https://steamcommunity.com/profiles/{sid}")

    # ── прочее ────────────────────────────────────────────────

    def open_url(self, url: str) -> bool:
        return self._ctl.open_url(url)

    def open_appdata(self) -> bool:
        try:
            os.startfile(str(B.APPDATA_DIR))
            return True
        except Exception:
            return False

