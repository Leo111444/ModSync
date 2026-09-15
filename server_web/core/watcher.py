"""
Наблюдение за папкой модов. Замена QFileSystemWatcher.

QFileSystemWatcher следил только за явно перечисленными папками и присылал
одно событие на папку. watchdog на Windows следит рекурсивно (ReadDirectoryChangesW),
но присылает событие на каждый файл. Чтобы адаптивная задержка автопубликации
работала как раньше, события склеиваются в пачки: одна пачка — одно изменение.
"""
import threading
from pathlib import Path

try:
    from watchdog.events import FileSystemEventHandler
    from watchdog.observers import Observer
except Exception:  # watchdog не установлен — наблюдение отключается, остальное работает
    Observer = None
    FileSystemEventHandler = object

COALESCE_SEC = 1.0
IGNORED_DIRS = {"disabled_mods"}


class _Handler(FileSystemEventHandler):
    def __init__(self, watcher: "ModsWatcher"):
        super().__init__()
        self._watcher = watcher

    def on_any_event(self, event):
        if getattr(event, "event_type", "") in ("opened", "closed_no_write"):
            return  # чтение файлов модов само по себе ничего не меняет
        self._watcher._on_raw_event(getattr(event, "src_path", ""))
        dest = getattr(event, "dest_path", "")
        if dest:
            self._watcher._on_raw_event(dest)


class ModsWatcher:
    """
    on_change(paths) вызывается из фонового потока не чаще раза в COALESCE_SEC
    со всеми изменёнными путями пачки. Фильтр по отслеживаемым модам делает
    вызывающая сторона — она знает актуальный список.
    """

    def __init__(self, on_change, log_cb=None):
        self._on_change = on_change
        self._log = log_cb or (lambda m: None)
        self._observer = None
        self._root: Path | None = None
        self._lock = threading.Lock()
        self._paths: set[str] = set()
        self._pending = False
        self._timer: threading.Timer | None = None

    @property
    def available(self) -> bool:
        return Observer is not None

    def watch(self, mods_root: Path) -> bool:
        self.stop()
        if Observer is None:
            self._log("[WATCH] watchdog не установлен — изменения модов не отслеживаются")
            return False
        if not mods_root.is_dir():
            self._log(f"[WATCH] Папка модов не найдена: {mods_root}")
            return False
        observer = Observer()
        observer.schedule(_Handler(self), str(mods_root), recursive=True)
        observer.daemon = True
        observer.start()
        with self._lock:
            self._observer = observer
            self._root = mods_root
        self._log(f"[WATCH] Слежу за {mods_root} (рекурсивно)")
        return True

    def stop(self) -> None:
        with self._lock:
            observer, self._observer = self._observer, None
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._pending = False
        if observer is not None:
            try:
                observer.stop()
                observer.join(timeout=3)
            except Exception:
                pass

    def _on_raw_event(self, path: str) -> None:
        if not path:
            return
        root = self._root
        if root is not None:
            try:
                parts = Path(path).relative_to(root).parts
            except ValueError:
                return
            if any(p.lower() in IGNORED_DIRS for p in parts):
                return
        with self._lock:
            self._paths.add(path)
            if self._pending:
                return
            self._pending = True
            self._timer = threading.Timer(COALESCE_SEC, self._flush)
            self._timer.daemon = True
            self._timer.start()

    def _flush(self) -> None:
        with self._lock:
            paths, self._paths = sorted(self._paths), set()
            self._pending = False
            self._timer = None
        try:
            self._on_change(paths)
        except Exception as e:
            self._log(f"[WATCH] ERROR: {e}")


def top_level_mod(mods_root: Path, path: str) -> str:
    """Имя папки мода верхнего уровня для пути; пустая строка — сам корень Mods."""
    try:
        rel = Path(path).relative_to(mods_root)
    except ValueError:
        return ""
    return rel.parts[0] if rel.parts else ""


__all__ = ["ModsWatcher", "top_level_mod", "COALESCE_SEC"]
