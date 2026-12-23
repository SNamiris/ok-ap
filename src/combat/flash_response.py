from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from threading import Event, RLock, Thread, current_thread


class FlashResponse:
    """Respond on the first matching sample and suppress repeats of the same flash."""

    def __init__(self, hz: float) -> None:
        self._lock = RLock()
        self.interval = 1 / hz
        self.window = max(0.2, self.interval * 1.5)
        self._frame: object = None
        self._sampled_at = -float("inf")
        self._color: str | None = None
        self._seen_at = -float("inf")
        self._confirmed = False

    def set_hz(self, hz: float) -> None:
        with self._lock:
            self.interval = 1 / hz
            self.window = max(0.2, self.interval * 1.5)

    def reset_confirmation(self) -> None:
        """Allow the current flash to be retried on the next matching sample if input failed."""
        with self._lock:
            self._confirmed = False

    def reset(self) -> None:
        """Reset all observation state."""
        with self._lock:
            self._frame = None
            self._sampled_at = -float("inf")
            self._color = None
            self._seen_at = -float("inf")
            self._confirmed = False

    def observe[FrameT](
        self,
        frame: FrameT | None,
        now: float,
        detect: Callable[[FrameT], str | None],
    ) -> str | None:
        with self._lock:
            if frame is None or frame is self._frame or now - self._sampled_at < self.interval:
                return None
            self._frame = frame
            self._sampled_at = now
            color = detect(frame)
            if color is None:
                if now - self._seen_at > self.window:
                    self._color = None
                    self._confirmed = False
                return None
            if color != self._color or now - self._seen_at > self.window:
                self._color = color
                self._confirmed = False
            self._seen_at = now
            if self._confirmed:
                return None
            self._confirmed = True
            return color


class FlashSignalKind(StrEnum):
    PAUSE = "pause"
    RESUME = "resume"
    SET_MODE = "set_mode"
    TRIGGER = "trigger"
    RESET = "reset"
    SET_HZ = "set_hz"
    STOP = "stop"


@dataclass(frozen=True)
class FlashSignal:
    """Thread-safe control/event signal sent into FlashDefenseMonitor."""

    kind: FlashSignalKind
    color: str | None = None
    allow_red: bool | None = None
    allow_yellow: bool | None = None
    hz: float | None = None
    reason: str = ""


class FlashDefenseMonitor[FrameT]:
    """Dedicated background monitor for high-frequency dodge/parry detection and signal handling."""

    def __init__(
        self,
        response: FlashResponse,
        *,
        get_frame: Callable[[], FrameT | None],
        get_time: Callable[[], float],
        detect: Callable[[FrameT], str | None],
        on_flash: Callable[[str], bool],
        can_run: Callable[[], bool] | None = None,
        on_error: Callable[[Exception], None] | None = None,
    ) -> None:
        self.response = response
        self._get_frame = get_frame
        self._get_time = get_time
        self._detect = detect
        self._on_flash = on_flash
        self._can_run = can_run
        self._on_error = on_error

        self._signal_lock = RLock()
        self._signals: deque[FlashSignal] = deque()
        self._wake_event = Event()
        self._stop_event = Event()
        self._thread: Thread | None = None
        self._state_lock = RLock()

        self._paused = False
        self._allow_red = True
        self._allow_yellow = True

    @property
    def is_running(self) -> bool:
        with self._state_lock:
            return self._thread is not None and self._thread.is_alive()

    @property
    def paused(self) -> bool:
        with self._state_lock:
            return self._paused

    def send_signal(self, signal: FlashSignal) -> None:
        with self._signal_lock:
            self._signals.append(signal)
        self._wake_event.set()

    def pause(self, reason: str = "") -> None:
        self.send_signal(FlashSignal(FlashSignalKind.PAUSE, reason=reason))

    def resume(self, reason: str = "") -> None:
        self.send_signal(FlashSignal(FlashSignalKind.RESUME, reason=reason))

    def set_mode(self, *, allow_red: bool | None = None, allow_yellow: bool | None = None) -> None:
        self.send_signal(FlashSignal(FlashSignalKind.SET_MODE, allow_red=allow_red, allow_yellow=allow_yellow))

    def trigger(self, color: str, reason: str = "") -> None:
        if color not in ("red", "yellow"):
            raise ValueError(f"Unsupported flash color: {color}")
        self.send_signal(FlashSignal(FlashSignalKind.TRIGGER, color=color, reason=reason))

    def reset(self) -> None:
        self.send_signal(FlashSignal(FlashSignalKind.RESET))

    def set_hz(self, hz: float) -> None:
        if hz <= 0:
            raise ValueError("hz must be positive")
        self.send_signal(FlashSignal(FlashSignalKind.SET_HZ, hz=hz))

    def _has_pending_signals(self) -> bool:
        with self._signal_lock:
            return bool(self._signals)

    def _drain_signals(self) -> list[FlashSignal]:
        with self._signal_lock:
            if not self._signals:
                return []
            signals = list(self._signals)
            self._signals.clear()
            return signals

    @property
    def allowed_colors(self) -> tuple[bool, bool]:
        """当前红、黄检测开关，包含本轮处理的 SET_MODE 信号。"""
        with self._state_lock:
            return self._allow_red, self._allow_yellow

    def _is_color_allowed(self, color: str) -> bool:
        with self._state_lock:
            if color == "red":
                return self._allow_red
            if color == "yellow":
                return self._allow_yellow
            return False

    def _handle_signals(self) -> list[str]:
        manual_triggers: list[str] = []
        for signal in self._drain_signals():
            if signal.kind is FlashSignalKind.STOP:
                self._stop_event.set()
            elif signal.kind is FlashSignalKind.PAUSE:
                with self._state_lock:
                    self._paused = True
            elif signal.kind is FlashSignalKind.RESUME:
                with self._state_lock:
                    self._paused = False
            elif signal.kind is FlashSignalKind.SET_MODE:
                with self._state_lock:
                    if signal.allow_red is not None:
                        self._allow_red = signal.allow_red
                    if signal.allow_yellow is not None:
                        self._allow_yellow = signal.allow_yellow
            elif signal.kind is FlashSignalKind.RESET:
                self.response.reset()
            elif signal.kind is FlashSignalKind.SET_HZ and signal.hz is not None and signal.hz > 0:
                self.response.set_hz(signal.hz)
            elif signal.kind is FlashSignalKind.TRIGGER and signal.color in ("red", "yellow"):
                manual_triggers.append(signal.color)
        return manual_triggers

    def step_once(self) -> bool:
        """Process pending signals and observe one frame. Returns True if a defense action fired."""
        manual_triggers = self._handle_signals()
        if self._stop_event.is_set():
            return False
        if self._can_run is not None and not self._can_run():
            return False

        fired = False
        for color in manual_triggers:
            if self._stop_event.is_set():
                return fired
            if self._is_color_allowed(color) and self._on_flash(color):
                fired = True

        if self.paused:
            return fired

        frame = self._get_frame()
        if frame is None or self._stop_event.is_set():
            return fired
        now = self._get_time()
        color = self.response.observe(frame, now, self._detect)
        if color is None or self._stop_event.is_set():
            return fired
        if not self._is_color_allowed(color):
            self.response.reset_confirmation()
            return fired
        try:
            if self._on_flash(color):
                return True
        except Exception:
            self.response.reset_confirmation()
            raise
        self.response.reset_confirmation()
        return fired

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            self._wake_event.clear()
            try:
                self.step_once()
            except Exception as exc:
                if self._on_error is not None:
                    self._on_error(exc)
                else:
                    self._stop_event.set()
                    break
            if self._stop_event.is_set():
                break
            if self._has_pending_signals():
                continue
            self._wake_event.wait(timeout=self.response.interval)

    @property
    def is_stopped(self) -> bool:
        return self._stop_event.is_set()

    def wait_until_stopped(self, timeout: float) -> bool:
        return self._stop_event.wait(timeout)

    def start(self) -> None:
        with self._state_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._wake_event.clear()
            self._thread = Thread(target=self._run_loop, name="FlashDefenseMonitor", daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 1.0) -> None:
        """Cancel pending work. A zero timeout never waits for an input to finish."""
        with self._state_lock:
            thread = self._thread
            self._stop_event.set()
            self._wake_event.set()
        if timeout > 0 and thread is not None and thread is not current_thread():
            thread.join(timeout=timeout)
        with self._state_lock:
            if self._thread is thread and (thread is None or not thread.is_alive()):
                self._thread = None
