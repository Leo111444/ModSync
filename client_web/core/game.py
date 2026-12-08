"""Обнаружение игры и операции с папкой модов. Без Qt."""
import os
import shutil
import subprocess
import time
from pathlib import Path

GAME_PROCESSES = ["7DaysToDie.exe", "7DaysToDie_EAC.exe"]


def _no_window_kwargs() -> dict:
    """Скрывает консольное окно при вызове tasklist на Windows."""
    if os.name != "nt":
        return {}
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0  # SW_HIDE
    return {
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        "startupinfo": si,
    }


def is_game_running() -> bool:
    """Проверка запущенной игры без мигающих консольных окон."""
    kw = _no_window_kwargs()
    try:
        for t in GAME_PROCESSES:
            out = subprocess.check_output(
                ["tasklist", "/FI", f"IMAGENAME eq {t}"],
                text=True, encoding="utf-8", errors="replace", **kw)
            if t.lower() in out.lower():
                return True
        return False
    except Exception:
        return False


def find_game_exe() -> Path | None:
    """Ищет 7DaysToDie.exe в типичных местах установки Steam."""
    candidates = [
        Path(r"C:\Program Files (x86)\Steam\steamapps\common\7 Days to Die\7DaysToDie.exe"),
        Path(r"C:\Program Files\Steam\steamapps\common\7 Days to Die\7DaysToDie.exe"),
    ]
    subpaths = [
        "Steam/steamapps/common",
        "SteamLibrary/steamapps/common",
        "Games/Steam/steamapps/common",
        "Games/SteamLibrary/steamapps/common",
        "steamapps/common",
    ]
    for drive in ["D", "E", "F"]:
        for sub in subpaths:
            candidates.append(Path(f"{drive}:/{sub}/7 Days to Die/7DaysToDie.exe"))
    for p in candidates:
        if p.exists():
            return p
    return None


def ensure_disabled_dir(mods_root: Path) -> Path:
    d = mods_root / "disabled_mods"
    d.mkdir(parents=True, exist_ok=True)
    return d


def move_to_disabled(mods_root: Path, src: Path, reason: str, log_cb) -> None:
    if not src.exists():
        return
    disabled = ensure_disabled_dir(mods_root)
    dst = disabled / src.name
    if dst.exists():
        ts = time.strftime("%Y%m%d_%H%M%S")
        dst = disabled / f"{src.name}_{ts}"
    log_cb(f"[MOVE] {src.name} -> disabled_mods")
    try:
        shutil.move(str(src), str(dst))
    except Exception as e:
        raise RuntimeError(f"Failed to move '{src}' to disabled_mods: {e}")


def strict_cleanup_to_disabled(mods_root: Path, server_mod_ids: set[str], log_cb,
                               protected=None) -> None:
    """
    Лишние папки и моды не удаляются, а переносятся в disabled_mods:
      a) папка без ModInfo.xml (кроме disabled_mods)
      b) мод с ModInfo.xml, которого нет в server_mod_ids
    protected(name) -> True: свой мод игрока, его не трогаем.
    Имена сверяются без учёта регистра, как их видит Windows.
    """
    if not mods_root.exists():
        return
    server = {str(x).casefold() for x in server_mod_ids}

    for entry in mods_root.iterdir():
        if not entry.is_dir():
            continue
        if entry.name.lower() == "disabled_mods":
            continue
        if protected is not None and protected(entry.name):
            continue

        if not (entry / "ModInfo.xml").exists():
            move_to_disabled(mods_root, entry, "nonmod", log_cb)
            continue

        if entry.name.casefold() not in server:
            move_to_disabled(mods_root, entry, "extra", log_cb)


def open_in_explorer(path: str | Path) -> None:
    try:
        os.startfile(str(path))
    except Exception:
        subprocess.Popen(["explorer", str(path)])


def local_top_dirs(mods_root: Path) -> set[str]:
    """Папки модов верхнего уровня, исключая disabled_mods."""
    out: set[str] = set()
    if mods_root.is_dir():
        for e in mods_root.iterdir():
            if e.is_dir() and e.name.lower() != "disabled_mods":
                out.add(e.name)
    return out
