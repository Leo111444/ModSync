"""Шина событий Python -> JS и повторяющиеся таймеры. Замена pyqtSignal и QTimer."""
import json
import threading
import time
import traceback


class EventBus:
    """
    Доставляет события в webview. Потокобезопасна: evaluate_js можно звать
    из любого потока, поэтому отдельный переход в UI-поток не нужен.
    Пока окно не готово, события копятся в буфере и отправляются после старта.
    """

    def __init__(self, max_buffer: int = 500):
        self._window = None
        self._buffer: list[tuple[str, object]] = []
        self._lock = threading.RLock()
        self._max_buffer = max_buffer
        self._closed = False
        self._subscribers: dict[str, list] = {}

    def subscribe(self, name: str, fn) -> None:
        """Подписка на стороне Python: нужна, например, чтобы дублировать тосты в трей."""
        with self._lock:
            self._subscribers.setdefault(name, []).append(fn)

    def attach(self, window) -> None:
        """Подключает окно и сбрасывает накопленные события."""
        with self._lock:
            self._window = window
            pending, self._buffer = self._buffer, []
        for name, payload in pending:
            self._dispatch(name, payload)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._window = None

    def emit(self, name: str, payload=None) -> None:
        with self._lock:
            if self._closed:
                return
            subs = list(self._subscribers.get(name, ()))
        for fn in subs:
            try:
                fn(payload)
            except Exception:
                pass
        with self._lock:
            if self._window is None:
                self._buffer.append((name, payload))
                if len(self._buffer) > self._max_buffer:
                    del self._buffer[: len(self._buffer) - self._max_buffer]
                return
        self._dispatch(name, payload)

    def _dispatch(self, name: str, payload) -> None:
        with self._lock:
            window = self._window
            if window is None or self._closed:
                return
        try:
            # ensure_ascii=True: кириллица и U+2028 превращаются в \uXXXX,
            # поэтому строка всегда остаётся валидным JS-литералом
            data = json.dumps({"event": name, "payload": payload},
                              ensure_ascii=True, default=str)
            window.evaluate_js(f"window.__ms_event && window.__ms_event({data})")
        except Exception:
            # окно могло закрыться между проверкой и вызовом — это не ошибка
            pass

    # --- типизированные помощники, зеркалят прежние сигналы UiBridge ---

    def log(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        print(f"[{ts}] {msg}", flush=True)  # уходит в client.log через Tee
        self.emit("log", {"ts": ts, "msg": msg})

    def status(self, msg: str) -> None:
        self.emit("status", msg)

    def error(self, msg: str) -> None:
        self.log(f"[ERROR] {msg}")
        self.emit("error", msg)

    def busy(self, value: bool) -> None:
        self.emit("busy", bool(value))

    def toast(self, title: str, message: str) -> None:
        self.emit("toast", {"title": title, "message": message})

    def progress(self, pct: int, speed_mbs: float) -> None:
        self.emit("progress", {"pct": int(pct), "speed": float(speed_mbs)})


class RepeatingTimer:
    """
    Повторяющийся таймер на потоке-демоне. Замена QTimer.
    Интервал можно менять на ходу; wait() прерывается сразу.
    """

    def __init__(self, interval_sec: float, fn, name: str = "timer", bus: EventBus | None = None):
        self._interval = float(interval_sec)
        self._fn = fn
        self._name = name
        self._bus = bus
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.RLock()

    @property
    def active(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive() and not self._stop.is_set()

    def start(self, interval_sec: float | None = None) -> None:
        with self._lock:
            if interval_sec is not None:
                self._interval = float(interval_sec)
            if self.active:
                self._wake.set()  # применить новый интервал немедленно
                return
            self._stop.clear()
            self._wake.clear()
            self._thread = threading.Thread(target=self._run, name=self._name, daemon=True)
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._stop.set()
            self._wake.set()
            self._thread = None

    def _run(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                interval = self._interval
            self._wake.wait(timeout=interval)
            self._wake.clear()
            if self._stop.is_set():
                return
            try:
                self._fn()
            except Exception:
                msg = traceback.format_exc()
                if self._bus is not None:
                    self._bus.log(f"[ERROR] {self._name}: {msg.splitlines()[-1]}")
                print(f"[{self._name}] {msg}", flush=True)


def run_async(fn, *args, name: str = "worker", bus: EventBus | None = None, **kwargs):
    """Запускает функцию в фоновом потоке, сообщая об исключениях в лог."""

    def wrapper():
        try:
            fn(*args, **kwargs)
        except Exception as e:
            if bus is not None:
                bus.error(str(e))
            print(f"[{name}] {traceback.format_exc()}", flush=True)

    t = threading.Thread(target=wrapper, name=name, daemon=True)
    t.start()
    return t


class OneShotTimer:
    """
    Однократный таймер с перезапуском. Замена QTimer.setSingleShot:
    повторный start() отменяет прежний отсчёт и начинает новый.
    """

    def __init__(self, fn, name: str = "oneshot", bus: EventBus | None = None):
        self._fn = fn
        self._name = name
        self._bus = bus
        self._timer: threading.Timer | None = None
        self._lock = threading.Lock()

    @property
    def active(self) -> bool:
        with self._lock:
            return self._timer is not None and self._timer.is_alive()

    def start(self, delay_sec: float) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
            self._timer = threading.Timer(delay_sec, self._fire)
            self._timer.name = self._name
            self._timer.daemon = True
            self._timer.start()

    def stop(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None

    def _fire(self) -> None:
        with self._lock:
            self._timer = None
        try:
            self._fn()
        except Exception:
            msg = traceback.format_exc()
            if self._bus is not None:
                self._bus.log(f"[ERROR] {self._name}: {msg.splitlines()[-1]}")
            print(f"[{self._name}] {msg}", flush=True)
