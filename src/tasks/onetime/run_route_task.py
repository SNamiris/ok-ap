"""Framework entry point shared by all route types."""

import math
from time import monotonic

from src.core.config_migration import _NO_MIGRATION
from src.route.base_scheduler import RoutePause
from src.route.navigation import RouteNavigationError
from src.route.registry import route_labels
from src.route.store import MAX_CYCLE_TIME_MS, route_store
from src.route.task import BaseRouteTask


def _single_route_to_queue(config, key):
    value = config.get(key)
    if isinstance(value, str):
        return [value] if value else []
    return _NO_MIGRATION


class RunRouteTask(BaseRouteTask):
    config_key_migrations = {"路线": "路线队列"}
    config_value_migrations = {"路线队列": _single_route_to_queue}
    route_config_key = "路线队列"
    repeat_config_key = "循环运行"
    cycle_time_config_key = "最短循环时间 (ms)"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = self.tr("运行路线")
        self.description = self.tr("按队列顺序运行已录制的路线，同一条路线可以多次添加。")
        self.default_config = {
            self.route_config_key: [],
            self.repeat_config_key: False,
            self.cycle_time_config_key: 0,
        }
        self.config_description = {
            self.repeat_config_key: "全部路线完成后，从第一条重新开始。",
            self.cycle_time_config_key: "从本轮开始计时。跑完整个队列后，等满设定时间再开始下一轮。0 表示不等待。",
        }
        self.config_type = {
            self.route_config_key: {
                "type": "route_queue",
                "options_provider": self.route_choices,
                "repeat_key": self.repeat_config_key,
                "cycle_time_key": self.cycle_time_config_key,
            },
            self.repeat_config_key: {"sub_configs": {True: [self.cycle_time_config_key]}},
            self.cycle_time_config_key: {"min": 0, "max": MAX_CYCLE_TIME_MS, "step": 1000},
        }
        self.single_route_key = None

    def route_choices(self):
        choices = {}
        for key in route_store.folders():
            try:
                route = route_store.load(key)
                if route.points and route.type_id in route_labels(route):
                    choices[key] = route.name
            except (OSError, ValueError, KeyError, SyntaxError) as exc:
                self.logger.warning(f"Cannot load route {key}: {exc}")
        return choices

    def _wait_for_next_cycle(self, deadline: float) -> None:
        if monotonic() >= deadline:
            return
        self.info_set(self.tr("路线"), self.tr("等待下一轮"))
        for _ in self.loop(time_out=math.inf, yield_frame=False):
            remaining = deadline - monotonic()
            if remaining <= 0:
                return
            # Recheck the wall-clock deadline and bound stop latency if a wake is missed.
            self.executor.sleep(min(remaining, 1.0))

    def run(self):
        # A launch from the editor is a single run and leaves the saved queue intact.
        single = self.single_route_key
        self.single_route_key = None
        raw_queue = self.config.get(self.route_config_key, ())
        queue = (single,) if single else (tuple(raw_queue) if isinstance(raw_queue, (list, tuple)) else ())
        repeat = not single and self.config.get(self.repeat_config_key, False)
        cycle_ms = self.config.get(self.cycle_time_config_key, 0)
        if not repeat or type(cycle_ms) is not int or not 0 <= cycle_ms <= MAX_CYCLE_TIME_MS:
            cycle_ms = 0
        if not queue:
            raise RouteNavigationError(self.tr("请先在路线管理中录制路线，再选择路线。"))
        for position, key in enumerate(queue, 1):
            if not isinstance(key, str) or not key:
                raise RouteNavigationError(self.tr("请为队列第 {number} 项选择路线。").format(number=position))

        for cycle, _ in enumerate(self.loop(time_out=math.inf, yield_frame=False), 1):
            next_cycle_at = None
            for position, key in enumerate(queue, 1):
                # Custom schedulers can return without taking frames. Honor stop and
                # task-level pause before loading the next route's Python code.
                self.executor.check_enabled()
                if self.paused:
                    self.executor.sleep(0.1)
                try:
                    route = route_store.load(key)
                except (OSError, ValueError, KeyError) as exc:
                    raise RouteNavigationError(self.tr("无法加载队列第 {number} 项「{route}」。{error}").format(
                        number=position, route=key, error=exc)) from exc
                self.info_set(self.tr("轮次"), cycle)
                self.info_set(self.tr("路线"), f"{position}/{len(queue)} · {route.name}")
                if position == 1 and cycle_ms:
                    next_cycle_at = monotonic() + cycle_ms / 1000
                try:
                    self.run_route(route)
                except RoutePause:
                    return
            if not repeat:
                return
            if next_cycle_at is not None:
                self._wait_for_next_cycle(next_cycle_at)
