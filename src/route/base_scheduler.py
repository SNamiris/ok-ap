"""One scheduler instance per run or editor operation."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

from ok import TaskDisabledException

from src.core.base_mixin.map_mixin import MapLocalizationError
from src.data.game_map import map_catalog
from src.route.navigation import RouteNavigationError
from src.route.store import Route

if TYPE_CHECKING:
    from src.core.strategies import Strategy
    from src.route.task import BaseRouteTask
    from src.super_queue.shiny import ShinyHold


def _route_subroutes(route):
    return route.subroutes if isinstance(route, Route) else (route,)


class RoutePause(TaskDisabledException):
    """Return control to the player after held inputs have been released."""

    def __init__(self, message, frame, *, notification_frame=None, area_id: int | None = None):
        super().__init__(message)
        self.frame = frame
        self.notification_frame = frame if notification_frame is None else notification_frame
        self.area_id = area_id
        self.shiny_hold: ShinyHold | None = None


class BaseScheduler(ABC):
    """Override run() for full control. Only new-route capture has no route yet."""

    inspection_interval: float | None = None
    jump_on_rejoin = False
    _builtin_strategy: Strategy | None = None

    def __init__(self, task: BaseRouteTask, route: Route | None):
        self.task = task
        self.route = route
        self._segments = ()
        self._dispatched = False

    @property
    def replay_safe(self) -> bool:
        if self._builtin_strategy is not None:
            return self._builtin_strategy.retry_safe
        # A script must opt in on its own class, not through an inherited attribute.
        return vars(type(self)).get("queue_replay_safe") is True

    def prepare_segments(self):
        """Validate a whole traversal once. Editors may still open a broken leg for repairs."""
        if self.route is None:
            raise RouteNavigationError(self.task.tr("请先录制至少一个途径点。"))
        subroutes = _route_subroutes(self.route)
        if any(not sub.points for sub in subroutes):
            raise RouteNavigationError(
                self.task.tr("请先为每条子路线录制至少一个途径点。")
                if len(subroutes) > 1
                else self.task.tr("请先录制至少一个途径点。")
            )
        if isinstance(self.route, Route):
            self._segments = tuple(sub.segment(i) for sub in subroutes for i in range(len(sub.points)))
        else:
            self._segments = tuple(self.route.segment(i) for i in range(len(self.route.points)))
        if not self._segments:
            raise RouteNavigationError(self.task.tr("请先录制至少一个途径点。"))

    def execute(self):
        if not self._segments:
            self.prepare_segments()
        self.run()

    @abstractmethod
    def run(self) -> None:
        """Choose every move, action and stopping condition for this run."""

    def go_to_start(self, subroute: int = 0):
        if self.route is None:
            raise RouteNavigationError(self.task.tr("请先录制至少一个途径点。"))
        subroutes = _route_subroutes(self.route)
        sub = subroutes[subroute]
        if len(subroutes) > 1:
            label = sub.name or self.task.tr(map_catalog()[sub.area_id].waypoint(sub.waypoint_id).name)
            self.task.info_set(self.task.tr("子路线"), f"{subroute + 1}/{len(subroutes)} · {label}")
        try:
            self.task.teleport_to(sub.area_id, sub.waypoint_id)
        except MapLocalizationError as exc:
            # Stacked icons can hide the map arrow. The first segment verifies the origin.
            self.task.logger.info(f"Verifying route teleport on the minimap: {exc}")
            self.task._return_map_hud()

    def go_to_point(self, index: int, *, rejoin=False):
        """Follow one recorded leg. Use rejoin when a previous action displaced the player."""
        if not 0 <= index < len(self._segments):
            raise IndexError(index)
        self.task.info_set(self.task.tr("途径点"), f"{index + 1}/{len(self._segments)}")
        replay = self.task.rejoin_segment if rejoin else self.task.replay_segment
        replay(self.route, index, self._segments[index])

    def on_frame(self, frame):
        """Observe frames during recording, preview and execution."""

    def before_input(self):
        """Optional check before a task click or key press."""

    def has_target_lock(self, frame) -> bool:
        return False
