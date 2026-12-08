"""
ModSync Server — точка входа.
Интерфейс рисует системный WebView2, логика остаётся на Python.
"""
import os
import sys
import threading
from pathlib import Path

_ROOT = Path(__file__).resolve().parent
for _p in (_ROOT, _ROOT.parent):  # modsync_v2 лежит на уровень выше
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import webview  # noqa: E402

from api import Api  # noqa: E402
from core import backend as B  # noqa: E402
from core.events import EventBus  # noqa: E402

WINDOW_TITLE = "ModSync Server"
BACKGROUND = "#0c0e13"


def setup_file_logging() -> None:
    """stdout, stderr и необработанные исключения — в server.log рядом с конфигом."""
    import datetime
    import faulthandler
    B.ensure_appdata_dirs()
    log_file = open(B.APPDATA_DIR / "server.log", "a", encoding="utf-8", buffering=1)
    log_file.write(f"\n{'=' * 60}\n[STARTUP] {datetime.datetime.now()}\n{'=' * 60}\n")
    faulthandler.enable(file=log_file)

    class Tee:
        def __init__(self, original):
            self._o = original

        def write(self, data):
            if self._o is not None:
                try:
                    self._o.write(data)
                except Exception:
                    pass
            log_file.write(data)

        def flush(self):
            if self._o is not None:
                try:
                    self._o.flush()
                except Exception:
                    pass
            log_file.flush()

        def fileno(self):
            return log_file.fileno()

    sys.stdout = Tee(sys.stdout)
    sys.stderr = Tee(sys.stderr)


ICON_PATH = Path(B.resource_path("favicon.ico"))


def _make_icon_image():
    from PIL import Image
    try:
        return Image.open(ICON_PATH)
    except Exception:
        return Image.new("RGBA", (64, 64), (91, 141, 239, 255))  # иконку потеряли при сборке — хоть что-то в трее


def _apply_dark_titlebar(title: str) -> None:
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes
        hwnd = ctypes.windll.user32.FindWindowW(None, title)
        if hwnd:
            value = ctypes.c_int(1)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                wintypes.HWND(hwnd), 20, ctypes.byref(value), ctypes.sizeof(value))
    except Exception:
        pass


class Tray:
    def __init__(self, on_show, on_quit):
        self._on_show = on_show
        self._on_quit = on_quit
        self.icon = None

    def start(self) -> None:
        try:
            import pystray
        except Exception as e:
            print(f"[TRAY] disabled: {e}", flush=True)
            return
        menu = pystray.Menu(
            pystray.MenuItem("Show", lambda *_: self._on_show(), default=True),
            pystray.MenuItem("Quit", lambda *_: self._on_quit()),
        )
        self.icon = pystray.Icon("modsync-server", _make_icon_image(), WINDOW_TITLE, menu)
        threading.Thread(target=self.icon.run, name="tray", daemon=True).start()

    def notify(self, title: str, message: str) -> None:
        if self.icon is not None:
            try:
                self.icon.notify(message, title)
            except Exception:
                pass

    def stop(self) -> None:
        if self.icon is not None:
            try:
                self.icon.stop()
            except Exception:
                pass
            self.icon = None


def main() -> None:
    setup_file_logging()
    print(f"[APP] starting ModSync Server v{B.APP_VERSION}", flush=True)

    bus = EventBus()
    api = Api(bus)
    ctl = api._ctl

    index = _ROOT / "ui" / "index.html"
    window = webview.create_window(
        WINDOW_TITLE, url=str(index), js_api=api,
        width=1240, height=820, min_size=(980, 640),
        background_color=BACKGROUND, text_select=False,
    )

    state = {"quitting": False}

    def show_window():
        window.show()
        window.on_top = True
        window.on_top = False

    def quit_app():
        if state["quitting"]:
            return
        state["quitting"] = True
        # мастер-сервер узнаёт об оффлайне до закрытия, иначе сервер висит «онлайн» 15 минут
        ctl.shutdown()
        tray.stop()
        bus.close()
        window.destroy()

    tray = Tray(show_window, quit_app)
    api._attach(window)
    bus.attach(window)

    def on_closing():
        if state["quitting"]:
            return True
        if ctl.running and tray.icon is not None:
            # работающий сервер нельзя гасить случайным крестиком — игроки не смогут скачать моды
            window.hide()
            if not ctl.cfg.get("tray_hint_shown"):
                ctl.save_config(tray_hint_shown=True)
                tray.notify(WINDOW_TITLE, ctl.tr("tray_hint"))
            return False
        state["quitting"] = True
        ctl.shutdown()
        tray.stop()
        bus.close()
        return True

    window.events.closing += on_closing

    def bootstrap(_window):
        tray.start()
        _apply_dark_titlebar(WINDOW_TITLE)

    import modsync_v2
    if modsync_v2.reset_webview_cache(B.APPDATA_DIR / "webview", B.APP_VERSION):
        print(f"[APP] WebView cache cleared for v{B.APP_VERSION}", flush=True)
    webview.start(bootstrap, window, debug=bool(os.environ.get("MODSYNC_DEBUG")),
                  gui="edgechromium", private_mode=False,
                  storage_path=str(B.APPDATA_DIR / "webview"),
                  icon=str(ICON_PATH) if ICON_PATH.exists() else None)


if __name__ == "__main__":
    main()
