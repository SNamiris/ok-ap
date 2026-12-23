"""Recovery shared by route startup, queue entries and the wait between cycles."""

import math
from functools import partial
from typing import TYPE_CHECKING

from ok.task.exceptions import FinishedException, TaskDisabledException

from src.core.base_mixin.map_mixin import MapLockedError, WaypointLockedError
from src.interaction.key import InputReleaseError
from src.route.base_scheduler import RoutePause
from src.route.navigation import ROUTE_FOCUS_ERRORS, RouteInputReleaseError, RouteNavigationError
from src.route.shiny_alert import notify_route_pause

if TYPE_CHECKING:
    from src.route.task import BaseRouteTask as _RecoveryBase
else:
    _RecoveryBase = object


# RouteInputReleaseError carries pending movement keys and has its own release loop.
RECOVERY_INTERRUPTS = (TaskDisabledException, FinishedException, InputReleaseError, *ROUTE_FOCUS_ERRORS)


class RouteRetriesExhausted(RouteNavigationError):
    """The scheduler already tried to recover this route locally."""


class RouteRecoverySupport(_RecoveryBase):
    """Window lifetime and input release checks for routes and patrols."""

    def _window_open(self):
        window = self.hwnd
        return window is not None and bool(window.exists) and not self.executor.exit_event.is_set()

    def _wait_to_retry(self, error, attempt):
        """退避期间不取帧，截图本身也可能是故障来源。"""
        delay = min(2 ** min(attempt - 1, 5), 30)
        for _ in self.loop(time_out=math.inf, yield_frame=False):
            if not self._window_open():
                raise TaskDisabledException() from error
            try:
                self.executor.check_enabled()
                self.executor.sleep(delay)
                if not self._window_open():
                    raise TaskDisabledException() from error
                if isinstance(error, RouteInputReleaseError):
                    if not error.retry_release(self.executor.interaction):
                        continue
                    interrupted = error.__context__
                    if isinstance(interrupted, RoutePause):
                        # The release error masked the marker before _watch_frames could report it.
                        if handler := getattr(self, "on_shiny_found", None):
                            handler(interrupted, released=False)
                        else:
                            self.executor.pause()
                            notify_route_pause(self, interrupted, str(interrupted))
                    if isinstance(interrupted, RECOVERY_INTERRUPTS):
                        raise interrupted
                if self._can_drive():
                    return
                self._handle_drive_blocked()
                delay = 1
            except (*RECOVERY_INTERRUPTS, RouteInputReleaseError):
                raise
            except Exception:
                # The executor's sleep itself can fail when capture is lost.
                self.logger.exception("Route recovery is waiting for the input device")
                self.executor.exit_event.wait(1)


class RouteRecoveryMixin(RouteRecoverySupport):
    _defer_after = 3

    def ensure_main(self, esc=True, time_out=90, after_sleep=0):
        # Startup runs before the task's run(). During a route, unwind the
        # scheduler and release all held keys before attempting recovery.
        ensure = partial(super().ensure_main, esc, time_out, after_sleep)
        if self.running_route_key is not None:
            return ensure()
        return self._run_with_recovery(ensure)

    def _run_with_recovery(self, operation, *, can_defer=False, restore_hud=False):
        for attempt, _ in enumerate(self.loop(time_out=math.inf, yield_frame=False), 1):
            try:
                if restore_hud and attempt > 1:
                    super().ensure_main(time_out=30)
                return operation()
            except RECOVERY_INTERRUPTS:
                raise
            except Exception as exc:
                if not self._window_open():
                    raise
                self.logger.exception(f"Route recovery attempt {attempt} after {type(exc).__name__}: {exc}")
                self._wait_to_retry(exc, attempt)
                exhausted = isinstance(exc, (RouteRetriesExhausted, MapLockedError, WaypointLockedError))
                if can_defer and (exhausted or attempt >= self._defer_after):
                    self.logger.warning("Deferring failed queue entry until the other entries have run")
                    return False
