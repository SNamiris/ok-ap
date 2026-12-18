"""One traversal with optional point actions and recovery from blocked movement."""

import math
from enum import Enum, auto

from ok.task.exceptions import FinishedException, TaskDisabledException

from src.route.base_scheduler import BaseScheduler, _route_subroutes
from src.route.navigation import RouteInputReleaseError, RoutePathBlocked


class PointResult(Enum):
    NEXT = auto()
    REJOIN = auto()
    STOP = auto()


class DefaultScheduler(BaseScheduler):
    """Walk once. Opt into retries only if earlier actions can safely repeat."""

    queue_replay_safe = True
    retry_blocked = False

    def begin_lap(self, lap: int):
        self.go_to_start()

    def begin_subroute(self, subroute: int, lap: int = 1):
        if subroute == 0:
            self.begin_lap(lap)
        else:
            self.go_to_start(subroute)

    def on_point(self, index: int, lap: int) -> PointResult:
        return PointResult.NEXT

    def _retry_route(self, exc: Exception, moving_segment: int | None, retried: set[int]) -> bool:
        if not self.retry_blocked or not isinstance(exc, RoutePathBlocked):
            return False
        if moving_segment is None or moving_segment in retried or not self.task._can_drive():
            return False
        self.task.logger.warning(f"Restarting route after blocked movement on segment {moving_segment + 1}: {exc}")
        retried.add(moving_segment)
        return True

    def run(self):
        if self.route is None:
            return
        ctx = vars(self.task).get("queue_context") if type(self).run is DefaultScheduler.run else None
        if ctx and vars(type(self)).get("queue_replay_safe") is not True:
            # Custom callbacks must explicitly opt in, even if they inherit our traversal.
            ctx.retry_allowed = False
        subroutes = _route_subroutes(self.route)
        retried = set()
        offset = 0
        for sub_index, sub in enumerate(subroutes):
            count = len(sub.points)
            if ctx and sub_index < ctx.checkpoint.get("next_subroute", 0):
                offset += count
                continue
            for _ in self.task.loop(time_out=math.inf, yield_frame=False):
                moving_segment = None
                try:
                    # Existing user meta.py hooks take a lap argument. Each dispatch now walks once.
                    self.begin_subroute(sub_index, 1)
                    action = PointResult.NEXT
                    for local_index in range(count):
                        index = offset + local_index
                        moving_segment = index
                        self.go_to_point(index, rejoin=action is PointResult.REJOIN)
                        moving_segment = None
                        action = self.on_point(index, 1)
                        if ctx:
                            ctx.progress()
                        if action is PointResult.STOP:
                            return
                except (TaskDisabledException, FinishedException, RouteInputReleaseError):
                    # RoutePause is also a request to hand control back to the player.
                    raise
                except Exception as exc:
                    if ctx:
                        # Only the host retries a queued route. Local retry hooks also
                        # reset combat and wait, so do not call them as a predicate.
                        raise
                    if not self._retry_route(exc, moving_segment, retried):
                        raise
                    continue
                break
            offset += count
            if ctx and ctx.boundary(
                {"next_subroute": sub_index + 1}, final=sub_index + 1 == len(subroutes), allow_preemption=False
            ):
                return
