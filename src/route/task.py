"""Task services shared by route schedulers and the recording editor."""

import math
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from threading import Event
from typing import Protocol, cast

from ok import FinishedException, TaskDisabledException
from ok.core.events import EventSignal, communicate

from src.core.base_game_task import BaseGameTask
from src.core.base_mixin.map_mixin import MapUnavailableError
from src.core.strategies import ROUTE_STRATEGIES, builtin_strategy
from src.data.game_map import map_catalog
from src.image.route_navigation import MinimapLocator
from src.route.base_scheduler import BaseScheduler, RoutePause
from src.route.navigation import ROUTE_INPUT_ERRORS, RouteNavigationError, RouteNavigationMixin
from src.route.registry import route_strategy, snapshot_route
from src.route.shiny_alert import notify_route_pause
from src.route.store import POINT_RADIUS, Route, route_store
from src.super_queue.shiny import check_strategy
from src.tasks.queue_members import InvalidMember, ReviewRequired
from src.workshop.store import execution_path, managed


class TaskEventBus(Protocol):
    task: EventSignal


@dataclass
class RecordingControl:
    save: Event = field(default_factory=Event)
    cancel: Event = field(default_factory=Event)

    def check(self):
        if self.cancel.is_set():
            raise TaskDisabledException()


class BaseRouteTask(RouteNavigationMixin, BaseGameTask):
    # Only new-route capture has no directory yet.
    new_route_types = {key: {"name": spec.name} for key, spec in ROUTE_STRATEGIES.items()}
    _prepared_route: tuple[Route, BaseScheduler] | None = None
    _route_replay_safe = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._control = None
        self.scheduler: BaseScheduler | None = None
        self.running_route_key = None
        self.single_route_key = None
        self._next_inspection = 0.0
        self._waiting_for_arrival = False

    def active_time(self):
        # An editor job can run while the ordinary task scheduler is paused.
        job = getattr(self.executor, "current_job", None)
        if job is not None and job.ignore_pause and self.executor.is_executor_thread():
            return time.monotonic()
        return super().active_time()

    def _inspect_frame(self, frame):
        if self._control:
            self._control.check()
        if frame is None:
            if self._waiting_for_arrival or self._recovering_focus:
                return
            raise RouteNavigationError(self.tr("未能获取游戏画面，请重试。"))
        if self.scheduler:
            self.scheduler.on_frame(frame)
            interval = self.scheduler.inspection_interval
            if interval is not None:
                self._next_inspection = time.monotonic() + interval

    def has_target_lock(self, frame):
        return self.scheduler is not None and self.scheduler.has_target_lock(frame)

    def click(self, *args, **kwargs):
        if self.scheduler:
            self.scheduler.before_input()
        return super().click(*args, **kwargs)

    def send_key(self, *args, **kwargs):
        if self.scheduler:
            self.scheduler.before_input()
        return super().send_key(*args, **kwargs)

    def _arrival_hud(self, *, first_frame=None, area=None, point=None):
        # Only a stationary travel wait can tolerate missing frames. Keep inspecting every valid frame.
        self._waiting_for_arrival = True
        try:
            super()._arrival_hud(first_frame=first_frame, area=area, point=point)
        finally:
            self._waiting_for_arrival = False

    def sleep(self, timeout):
        # The arrival loop needs to see every capture gap to reset its stable-HUD timer.
        if self._waiting_for_arrival or not self.scheduler or self.scheduler.inspection_interval is None:
            return super().sleep(timeout)
        for _ in self.loop(time_out=timeout, yield_frame=False, raise_if_time_out=False):
            if self._control:
                self._control.check()
            if time.monotonic() >= self._next_inspection:
                self.next_frame()
            super().sleep(min(timeout, 0.06))
        return True

    def next_frame(self):
        if self._control:
            self._control.check()
        frame = super().next_frame()
        self._inspect_frame(frame)
        return frame

    def _create_scheduler(self, route, factory):
        scheduler = factory(self, route)
        if not isinstance(scheduler, BaseScheduler):
            raise TypeError("Route scheduler factory must return a BaseScheduler")
        if scheduler.task is not self or scheduler.route is not route or scheduler._dispatched:
            raise ValueError("Expected a fresh scheduler bound to this task and route")
        scheduler._dispatched = True
        return scheduler

    @contextmanager
    def prepare_route(self, route: Route):
        """Keep the selected code, imports and reviewed data alive until this dispatch finishes."""
        with ExitStack() as stack:
            try:
                bound, factory, strategy = stack.enter_context(route_strategy(route, task=self))
                instance = self._create_scheduler(bound, factory)
                instance._builtin_strategy = strategy
            except (TaskDisabledException, FinishedException, InvalidMember, ReviewRequired, *ROUTE_INPUT_ERRORS):
                raise
            except Exception as exc:
                path = route.meta_file if route.meta_file.exists() else route.directory / "route.json"
                raise RouteNavigationError(
                    self.tr("无法加载 {path}。请检查路线配置。{error}").format(path=path, error=exc)
                ) from exc
            yield instance

    @contextmanager
    def watching(self, type_id, route=None, *, control=None, scheduler=None):
        if self.scheduler is not None:
            raise RuntimeError("A route operation is already active")
        with ExitStack() as stack:
            if scheduler is None and route is not None:
                pending = self._prepared_route
                if pending is not None and pending[0] is route:
                    # One invocation only. Revive and cloud recovery need fresh schedulers.
                    self._prepared_route = None
                    instance = pending[1]
                    check_strategy(
                        self, "route", instance._builtin_strategy is None, type_id=route.type_id, areas=route.areas
                    )
                else:
                    instance = stack.enter_context(self.prepare_route(route))
            else:
                if scheduler is None:
                    if type_id not in self.new_route_types:
                        raise RouteNavigationError(self.tr("暂不支持此路线类型（{type}）").format(type=type_id))
                    check_strategy(self, "route", False, type_id=type_id)
                    scheduler = builtin_strategy("route", type_id).scheduler
                elif route is not None:
                    if managed(route.directory):
                        source = stack.enter_context(execution_path(route.meta_file))
                        route = snapshot_route(route, source.parent)
                    check_strategy(self, "route", True)
                instance = self._create_scheduler(route, scheduler)
            with self._watch_frames(instance, control):
                yield instance

    @contextmanager
    def _watch_frames(self, instance, control):
        self._control = control
        self.scheduler = instance
        self._next_inspection = 0.0
        try:
            yield
        except RoutePause as exc:
            if handler := getattr(self, "on_shiny_found", None):
                handler(exc)
            else:
                self.executor.pause()
                notify_route_pause(self, exc, str(exc))
            raise
        finally:
            self.scheduler = None
            self._control = None

    def create_route(self, name, type_id, store=route_store, *, control=None):
        with self.watching(type_id, control=control):
            area, point, origin = self._find_origin()
            if control:
                control.check()
            return store.create(name, area, point, origin, type_id=type_id)

    def _find_origin(self):
        frame = self._manual_frame()
        # The atlas also lists fast-travel destinations at bosses and other landmarks.
        # Use the arrival position of every local teleport, independent of its map icon.
        nodes = [
            (area, point, point.spawn_xz)
            for area in map_catalog().values()
            for point in area.waypoints
            if point.spawn_xz is not None and point.target_scene_id == area.scene_id
        ]
        # The player is standing at a known teleport. Verify the local terrain on two
        # fresh frames before falling back to the regional map.
        candidates = []
        for area, point, spawn_xz in nodes:
            if self._control:
                self._control.check()
            locator = MinimapLocator(area, spawn_xz)
            here = locator.locate(frame, radius=32)
            if here and math.dist(here, spawn_xz) <= POINT_RADIUS:
                candidates.append((locator, point, spawn_xz))
        if candidates:
            confirmation = self._manual_frame()
            matches = [
                (locator.area, point, here)
                for locator, point, spawn_xz in candidates
                if (here := locator.locate(confirmation)) and math.dist(here, spawn_xz) <= POINT_RADIUS
            ]
            if len(matches) == 1:
                return matches[0]

        try:
            position = self.get_player_position()
        except MapUnavailableError as exc:
            raise RouteNavigationError(self.tr("无法读取当前位置。请返回游戏主界面，站到起始传送点旁后重试。")) from exc
        nearby = [
            (area, point)
            for area, point, spawn_xz in nodes
            if area.id == position.area_id and math.dist((position.x, position.z), spawn_xz) <= POINT_RADIUS
        ]
        if len(nearby) != 1:
            raise RouteNavigationError(self.tr("请站到一个已解锁的传送点旁，再新建路线。"))
        area, point = nearby[0]
        return area, point, (position.x, position.z)

    def add_subroute(self, route: Route, *, name: str = "", store=route_store, control=None):
        with self.watching(route.type_id, route, control=control):
            area, point, origin = self._find_origin()
            if control:
                control.check()
            return store.add_subroute(route, area, point, origin, name=name)

    def edit_segment(self, route, index, control, report, store=route_store, *, subroute: int = 0):
        with self.watching(route.type_id, route, control=control):
            target = route.subroutes[subroute] if isinstance(route, Route) and (subroute or route.is_multi) else route
            path = self._record_motion(target, index, control, report)
            control.check()
            if subroute:
                return store.save_segment(route, index, path, subroute=subroute)
            return store.save_segment(route, index, path)

    def preview_segment(self, route, index, *, control=None, subroute: int = 0):
        with self.watching(route.type_id, route, control=control) as instance:
            if isinstance(instance, BaseScheduler) and instance.route is not None:
                route = instance.route
            self._manual_frame()
            if isinstance(route, Route) and (subroute or route.is_multi):
                global_index = route.subroute_offset(subroute) + index
                self.replay_segment(route, global_index, route.segment(index, subroute=subroute))
            else:
                self.replay_segment(route, index, route.segment(index))

    def run_route(self, route: Route, *, scheduler=None):
        """Use the selected strategy, or supply a class/factory for this run only."""
        previous_key = self.running_route_key
        self.running_route_key = route.directory.name
        try:
            self._run_route(route, scheduler=scheduler)
        finally:
            self.running_route_key = previous_key

    def _can_replay_route(self) -> bool:
        ctx = vars(self).get("queue_context")
        return self._route_replay_safe and (ctx is None or ctx.retry_allowed)

    def _run_route(self, route: Route, *, scheduler=None):
        self._route_replay_safe = False
        ctx = vars(self).get("queue_context")
        retry_allowed = ctx is not None and ctx.retry_allowed
        if ctx:
            ctx.retry_allowed = False
        with self.watching(route.type_id, route, scheduler=scheduler) as instance:
            self._route_replay_safe = instance.replay_safe
            if ctx:
                ctx.retry_allowed = retry_allowed and self._route_replay_safe
            cast(TaskEventBus, communicate).task.emit(self)
            instance.execute()
