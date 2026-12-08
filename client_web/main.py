"""
ModSync Launcher — точка входа.
Интерфейс рисует системный WebView2, логика остаётся на Python.
"""
import os
import sys
import threading
from pathlib import Path

# Прокси системы игнорируем — ModSync ходит напрямую
for _pv in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY",
            "all_proxy", "ALL_PROXY"):
    os.environ.pop(_pv, None)

# Путь к проекту: modsync_v2 лежит на уровень выше
_ROOT = Path(__file__).resolve().parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
_PARENT = _ROOT.parent
if str(_PARENT) not in sys.path:
    sys.path.insert(0, str(_PARENT))

import webview  # noqa: E402

from api import Api  # noqa: E402
from core.config import APP_VERSION, resource_path, setup_file_logging  # noqa: E402
from core.events import EventBus  # noqa: E402

WINDOW_TITLE = "ModSync Launcher"
BACKGROUND = "#0e1016"


ICON_PATH = resource_path("favicon.ico")


def _make_icon_image():
    from PIL import Image
    try:
        return Image.open(ICON_PATH)
    except Exception:
        return Image.new("RGBA", (64, 64), (34, 197, 94, 255))  # иконку потеряли при сборке — хоть что-то в трее


def _apply_dark_titlebar(hwnd_title: str) -> None:
    """Тёмная рамка окна на Windows 11. Без неё светлый заголовок спорит с темой."""
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes

        hwnd = ctypes.windll.user32.FindWindowW(None, hwnd_title)
        if not hwnd:
            return
        value = ctypes.c_int(1)
        # DWMWA_USE_IMMERSIVE_DARK_MODE = 20
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            wintypes.HWND(hwnd), 20, ctypes.byref(value), ctypes.sizeof(value))
    except Exception:
        pass


class Tray:
    """Иконка в трее: показать окно или выйти. Замена QSystemTrayIcon."""

    def __init__(self, api: Api):
        self.api = api
        self._icon = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        try:
            import pystray
        except Exception as e:
            print(f"[TRAY] disabled: {e}", flush=True)
            return

        image = _make_icon_image()
        menu = pystray.Menu(
            pystray.MenuItem("Show", self._on_show, default=True),
            pystray.MenuItem("Quit", self._on_quit),
        )
        self._icon = pystray.Icon("modsync", image, "ModSync Launcher", menu)
        self._thread = threading.Thread(target=self._icon.run, name="tray", daemon=True)
        self._thread.start()

    def _on_show(self, icon=None, item=None) -> None:
        if self.api._window is not None:
            self.api._window.show()
            self.api._window.on_top = True
            self.api._window.on_top = False

    def _on_quit(self, icon=None, item=None) -> None:
        self.api.quit_app()

    def notify(self, title: str, message: str) -> None:
        if self._icon is None:
            return
        try:
            self._icon.notify(message, title)
        except Exception:
            pass

    def stop(self) -> None:
        if self._icon is not None:
            try:
                self._icon.stop()
            except Exception:
                pass
            self._icon = None


def main() -> None:
    setup_file_logging()
    print(f"[APP] starting ModSync Launcher v{APP_VERSION}", flush=True)

    bus = EventBus()
    api = Api(bus)
    tray = Tray(api)

    index = _ROOT / "ui" / "index.html"
    if not index.exists():
        raise SystemExit(f"UI not found: {index}")

    window = webview.create_window(
        WINDOW_TITLE,
        url=str(index),
        js_api=api,
        width=1200,
        height=780,
        min_size=(940, 620),
        background_color=BACKGROUND,
        text_select=False,
    )
    api._attach(window, tray)
    bus.attach(window)

    # Закрытие окна прячет в трей; выйти можно только через меню трея
    state = {"quitting": False}

    def on_closing():
        if state["quitting"] or tray._icon is None:
            return True  # трея нет — закрываемся по-настоящему
        window.hide()
        if not api._sync.cfg.get("tray_hint_shown", False):
            api._sync.cfg["tray_hint_shown"] = True
            api._sync.save_config()
            tray.notify("ModSync", api._sync.tr("tray_hint"))
        return False

    def on_closed():
        state["quitting"] = True
        api._sync.shutdown()
        tray.stop()
        bus.close()

    window.events.closing += on_closing
    window.events.closed += on_closed

    # Тосты дублируем в трей, чтобы их было видно при свёрнутом окне
    def on_toast(payload):
        if isinstance(payload, dict):
            tray.notify(payload.get("title", "ModSync"), payload.get("message", ""))

    bus.subscribe("toast", on_toast)

    # игра запущена и подключается — лаунчер уходит в трей, раздача P2P продолжается
    def on_minimize(_payload):
        if tray._icon is None:
            return
        try:
            window.hide()
        except Exception:
            pass

    bus.subscribe("minimize_to_tray", on_minimize)

    def bootstrap(_window):
        tray.start()
        api._attach(window, tray)
        _apply_dark_titlebar(WINDOW_TITLE)

    import modsync_v2
    if modsync_v2.reset_webview_cache(Path(os.environ.get("APPDATA", ".")) / "ModSyncClient" / "webview",
                                      APP_VERSION):
        print(f"[APP] WebView cache cleared for v{APP_VERSION}", flush=True)
    webview.start(bootstrap, window, debug=bool(os.environ.get("MODSYNC_DEBUG")),
                  gui="edgechromium", private_mode=False,
                  storage_path=str(Path(os.environ.get("APPDATA", "."))
                                   / "ModSyncClient" / "webview"),
                  icon=str(ICON_PATH) if ICON_PATH.exists() else None)


if __name__ == "__main__":
    main()
