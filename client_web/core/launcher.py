"""
Запуск 7 Days to Die и подключение к серверу. Без GUI.

Как устроено:
- С EAC игра стартует через 7DaysToDie_EAC.exe, без EAC — 7DaysToDie.exe с -noeac
  (так же делает штатный 7dLauncher и сама игра в GameUtils.RestartGame).
- Лог игры пишем в явный файл через -logfile, чтобы точно знать, что читать.
- steam://connect/ip:port срабатывает, только когда главное меню уже загружено,
  поэтому сначала ждём маркер готовности меню в логе.
"""
import os
import re
import subprocess
import time
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path

from .game import GAME_PROCESSES, is_game_running

DEFAULT_GAME_PORT = 26900
STEAM_PROCESS = "steam.exe"

GAME_LOG_DIR = Path(os.environ.get("APPDATA", str(Path.home()))) / "7DaysToDie" / "logs"

# Строки лога клиента игры (проверено на логах 3.x):
#   "[EOS] Login succeeded" -> через ~1 с "CheckSanctionsEnumerator" -> меню готово
#   "Connecting to server <ip>:<port>..." -> игра начала подключение
MENU_READY_MARKERS = ("CheckSanctionsEnumerator",)
MENU_FALLBACK_MARKERS = ("[EOS] Login succeeded", "[Steamworks.NET] Login ok")
CONNECTING_RE = re.compile(r"Connecting to server (\S+?):(\d+)")

MENU_SETTLE_SEC = 3.0       # меню появляется чуть позже маркера
FALLBACK_SETTLE_SEC = 6.0   # если дождались только входа в Steam/EOS


@dataclass
class LaunchOptions:
    eac: bool = True
    skip_intro: bool = True
    skip_news: bool = True
    extra_args: str = ""

    @classmethod
    def from_config(cls, cfg: dict) -> "LaunchOptions":
        return cls(
            eac=bool(cfg.get("launch_eac", True)),
            skip_intro=bool(cfg.get("launch_skip_intro", True)),
            skip_news=bool(cfg.get("launch_skip_news", True)),
            extra_args=str(cfg.get("launch_extra_args", "") or ""),
        )

    def to_config(self) -> dict:
        return {
            "launch_eac": self.eac,
            "launch_skip_intro": self.skip_intro,
            "launch_skip_news": self.skip_news,
            "launch_extra_args": self.extra_args,
        }


@dataclass
class LaunchPlan:
    exe: Path
    args: list[str] = field(default_factory=list)
    cwd: Path | None = None
    log_file: Path | None = None

    @property
    def command(self) -> list[str]:
        return [str(self.exe), *self.args]


def _split_extra_args(text: str) -> list[str]:
    """Свои аргументы игрока. Кавычки поддерживаются, как в командной строке Windows."""
    text = (text or "").strip()
    if not text:
        return []
    try:
        import shlex
        parts = shlex.split(text, posix=False)
    except ValueError:
        parts = text.split()
    # subprocess сам расставит кавычки; свои оставлять нельзя — игра получит их буквально
    return [p[1:-1] if len(p) >= 2 and p[0] == p[-1] == '"' else p for p in parts]


def new_log_path(now: float | None = None) -> Path:
    """Имя лога в том же формате, что у игры, чтобы её ротация логов работала."""
    stamp = time.strftime("%Y-%m-%d__%H-%M-%S", time.localtime(now))
    return GAME_LOG_DIR / f"output_log_client__{stamp}.txt"


def build_launch(game_exe: str | Path, opts: LaunchOptions, log_file: Path | None = None) -> LaunchPlan:
    """Собирает команду запуска. Бросает FileNotFoundError, если игры нет."""
    game_exe = Path(game_exe)
    game_dir = game_exe.parent
    if opts.eac:
        exe = game_dir / "7DaysToDie_EAC.exe"
    else:
        exe = game_dir / "7DaysToDie.exe"
    if not exe.exists():
        raise FileNotFoundError(str(exe))

    # -modsync: мод проверки модов сервера (Bar7ModCheck) пропускает проверку — ModSync уже синхронизировал моды.
    # Игра незнакомые аргументы игнорирует.
    args: list[str] = ["-modsync"]
    if not opts.eac:
        args.append("-noeac")
    if opts.skip_news:
        args.append("-skipnewsscreen=true")
    if opts.skip_intro:
        args.append("-skipintro")

    extra = _split_extra_args(opts.extra_args)
    # свой -logfile игрока важнее нашего, но лог всё равно нужно знать, чтобы ждать меню
    user_log = None
    for i, a in enumerate(extra):
        if a.lower() == "-logfile" and i + 1 < len(extra):
            user_log = Path(extra[i + 1])
    if user_log is not None:
        log_file = user_log
    elif log_file is not None:
        args += ["-logfile", str(log_file)]
    args += extra

    return LaunchPlan(exe=exe, args=args, cwd=game_dir, log_file=log_file)


def _process_running(image_name: str) -> bool:
    from .game import _no_window_kwargs
    try:
        out = subprocess.check_output(
            ["tasklist", "/FI", f"IMAGENAME eq {image_name}"],
            text=True, encoding="utf-8", errors="replace", **_no_window_kwargs())
        return image_name.lower() in out.lower()
    except Exception:
        return False


def is_steam_running() -> bool:
    return _process_running(STEAM_PROCESS)


def ensure_steam(log_cb, timeout: float = 60.0, cancel=None) -> bool:
    """Игре нужен запущенный Steam. Если его нет — открываем и ждём процесс."""
    if is_steam_running():
        return True
    log_cb("[LAUNCH] Steam не запущен — открываю Steam…")
    webbrowser.open("steam://open/main")
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cancel is not None and cancel.is_set():
            return False
        if is_steam_running():
            time.sleep(5.0)  # Steam нужно время на вход в аккаунт
            return True
        time.sleep(1.0)
    return False


def launch(plan: LaunchPlan) -> subprocess.Popen:
    """Запускает игру отдельным процессом, без консольного окна и без связи с лаунчером."""
    if plan.log_file is not None:
        plan.log_file.parent.mkdir(parents=True, exist_ok=True)
    flags = 0
    if os.name == "nt":
        flags = (getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                 | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200))
    return subprocess.Popen(
        plan.command, cwd=str(plan.cwd) if plan.cwd else None,
        creationflags=flags, close_fds=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def latest_game_log() -> Path | None:
    """Самый свежий лог клиента — если игру запустили не мы."""
    try:
        logs = sorted(GAME_LOG_DIR.glob("output_log_client__*.txt"),
                      key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return None
    return logs[0] if logs else None


class LogWatcher:
    """Дочитывает растущий лог игры порциями, не перечитывая его целиком."""

    def __init__(self, path: Path | None):
        self.path = path
        self._pos = 0

    def read_new(self) -> str:
        if self.path is None or not self.path.exists():
            return ""
        try:
            with open(self.path, "r", encoding="utf-8", errors="replace") as f:
                f.seek(self._pos)
                chunk = f.read()
                self._pos = f.tell()
            return chunk
        except OSError:
            return ""


def scan_menu_state(text: str) -> str:
    """ready — меню готово, login — вход выполнен, иначе пустая строка."""
    if any(m in text for m in MENU_READY_MARKERS):
        return "ready"
    if any(m in text for m in MENU_FALLBACK_MARKERS):
        return "login"
    return ""


def wait_for_menu(log_path: Path | None, timeout: float = 240.0, cancel=None,
                  sleep=time.sleep, clock=time.time) -> bool:
    """
    Ждёт готовности главного меню по логу игры.
    Возвращает False при таймауте, отмене или если игра закрылась.
    """
    watcher = LogWatcher(log_path)
    deadline = clock() + timeout
    login_seen_at = None
    started = clock()
    while clock() < deadline:
        if cancel is not None and cancel.is_set():
            return False
        state = scan_menu_state(watcher.read_new())
        if state == "ready":
            sleep(MENU_SETTLE_SEC)
            return True
        if state == "login" and login_seen_at is None:
            login_seen_at = clock()
        if login_seen_at is not None and clock() - login_seen_at >= FALLBACK_SETTLE_SEC:
            return True
        # игра не появилась или уже закрылась
        if clock() - started > 30 and not is_game_running():
            return False
        sleep(1.0)
    return False


def resolve_game_host(host: str) -> str:
    """Сервер на этой же машине: подключаемся к 127.0.0.1, внешний IP может не пройти (NAT hairpin)."""
    import socket
    host = (host or "").strip()
    if host in ("127.0.0.1", "localhost", "::1"):
        return "127.0.0.1"
    try:
        local = {"127.0.0.1"}
        for info in socket.getaddrinfo(socket.gethostname(), None):
            local.add(info[4][0])
        if socket.gethostbyname(host) in local:
            return "127.0.0.1"
    except OSError:
        pass
    return host


def connect_url(host: str, port: int) -> str:
    return f"steam://connect/{host}:{int(port)}"


def connect(host: str, port: int) -> str:
    url = connect_url(host, port)
    webbrowser.open(url)
    return url


def wait_for_connecting(log_path: Path | None, timeout: float = 20.0, cancel=None,
                        sleep=time.sleep, clock=time.time) -> bool:
    """Подтверждение, что игра приняла steam://connect и начала подключение."""
    watcher = LogWatcher(log_path)
    watcher.read_new()  # старое содержимое не считаем
    deadline = clock() + timeout
    while clock() < deadline:
        if cancel is not None and cancel.is_set():
            return False
        if CONNECTING_RE.search(watcher.read_new()):
            return True
        sleep(1.0)
    return False


__all__ = [
    "DEFAULT_GAME_PORT", "GAME_PROCESSES", "LaunchOptions", "LaunchPlan", "build_launch",
    "connect", "connect_url", "ensure_steam", "is_game_running", "is_steam_running",
    "latest_game_log", "launch", "new_log_path", "resolve_game_host", "scan_menu_state",
    "wait_for_connecting", "wait_for_menu",
]
