"""Пути, конфиг, логирование. Без Qt."""
import json
import os
import sys
from pathlib import Path

APP_VERSION = "2.1.0"
GITHUB_REPO = "Leo111444/ModSync"
MASTER_SERVER_URL = "https://bar7dtd.ru"

APPDATA_DIR = Path(os.environ.get("APPDATA", str(Path.home()))) / "ModSyncClient"
CONFIG_PATH = APPDATA_DIR / "config.json"

DEFAULT_GAME_EXE_STEAM = r"C:\Program Files (x86)\Steam\steamapps\common\7 Days to Die\7DaysToDie.exe"

CHECK_INTERVAL_OPTIONS_MIN = [10, 30, 60]
DEFAULT_CHECK_INTERVAL_MIN = 30


def ensure_dirs() -> None:
    APPDATA_DIR.mkdir(parents=True, exist_ok=True)


def resource_path(rel: str) -> Path:
    """Работает и в режиме .py, и в режиме PyInstaller .exe."""
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return Path(base) / rel
    return Path(__file__).resolve().parent.parent / rel


def read_config() -> dict:
    ensure_dirs()
    if CONFIG_PATH.exists():
        try:
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def write_config(cfg: dict) -> None:
    ensure_dirs()
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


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


def setup_file_logging() -> None:
    """Перенаправляет stdout/stderr и необработанные исключения в файл."""
    log_path = APPDATA_DIR / "client.log"
    APPDATA_DIR.mkdir(parents=True, exist_ok=True)
    log_file = open(log_path, "a", encoding="utf-8", buffering=1)

    import datetime
    import faulthandler
    log_file.write(f"\n{'=' * 60}\n[STARTUP] {datetime.datetime.now()}\n{'=' * 60}\n")
    log_file.flush()
    faulthandler.enable(file=log_file)

    class Tee:
        def __init__(self, original, file):
            self._o = original  # в windowed-сборке PyInstaller бывает None
            self._f = file

        def write(self, data):
            if self._o is not None:
                try:
                    self._o.write(data)
                except Exception:
                    pass
            self._f.write(data)
            self._f.flush()

        def flush(self):
            if self._o is not None:
                try:
                    self._o.flush()
                except Exception:
                    pass
            self._f.flush()

        def fileno(self):
            return self._f.fileno()

    sys.stdout = Tee(sys.stdout, log_file)
    sys.stderr = Tee(sys.stderr, log_file)

    def _excepthook(exc_type, exc_value, exc_tb):
        import traceback
        msg = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        log_file.write(f"[UNCAUGHT EXCEPTION]\n{msg}\n")
        log_file.flush()
        sys.__excepthook__(exc_type, exc_value, exc_tb)

    sys.excepthook = _excepthook
