"""Framework entry point shared by all route types."""

import math
from functools import partial
from time import monotonic

from ok import TaskDisabledException, WaitFailedException
from ok.task.exceptions import FinishedException

from src.combat import CombatTeamError
from src.core.base_mixin.map_mixin import MapLocalizationError
from src.core.config_migration import single_route_to_queue
from src.data.game_map import map_catalog
from src.data.home_products import AUTO_KEY, INTERVAL_KEY, PLAN_KEY
from src.image.challenge_failure import revive_button
from src.image.combat_hud import party_member_downed
from src.route.base_scheduler import RoutePause
from src.route.map_difficulty import ensure_difficulty
from src.route.navigation import RouteNavigationError, party_and_minimap_visible
from src.route.recovery import RouteRecoveryMixin, RouteRetriesExhausted
from src.route.registry import route_labels
from src.route.store import (
    DIFFICULTIES,
    MAP_DIFFICULTY_KEYS,
    MAX_CYCLE_TIME_MS,
    configured_difficulties,
    difficulty_options,
    route_store,
)
from src.route.task import BaseRouteTask
from src.tasks.onetime.home_production_queue_task import (
    HomeProductionQueueTask,
    ProductionUnavailable,
    ProductionUnconfirmed,
    production_options,
)


class _RouteChallengeFailed(TaskDisabledException):
    """Unwind route and combat input before clicking the revive button."""

    def __init__(self, button):
        super().__init__()
        self.button = button


class RunRouteTask(RouteRecoveryMixin, BaseRouteTask):
    config_key_migrations = {"路线": "路线队列"}
    config_value_migrations = {"路线队列": single_route_to_queue}
    route_config_key = "路线队列"
    repeat_config_key = "循环运行"
    cycle_time_config_key = "最短循环时间 (ms)"
    _from_editor = False
    _next_production = 0.0
    _revive_timeout = 30
    _wait_for_wipe_timeout = 60

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._checking_route_start = False
        self._pending_difficulties: dict[int, int] = {}
        self.name = self.tr("运行路线")
        self.description = self.tr("按队列顺序运行已录制的路线，同一条路线可以多次添加。")
        self.support_schedule_task = True
        self.default_config = {
            self.route_config_key: [],
            **dict.fromkeys(MAP_DIFFICULTY_KEYS.values(), DIFFICULTIES[0]),
            self.repeat_config_key: False,
            self.cycle_time_config_key: 0,
            AUTO_KEY: False,
            PLAN_KEY: "",
            INTERVAL_KEY: 15,
        }
        self.config_description = {
            AUTO_KEY: "每条路线结束后检查间隔，到时按所选方案补产一轮。单条调试不触发。",
            **dict.fromkeys(MAP_DIFFICULTY_KEYS.values(), "每次任务首次到达时检查。保持当前则跳过检查。"),
            self.repeat_config_key: "全部路线完成后，从第一条重新开始。",
            self.cycle_time_config_key: "从本轮开始计时。跑完整个队列后，等满设定时间再开始下一轮。0 表示不等待。",
        }
        self.config_type = {
            **production_options(route=True),
            self.route_config_key: {
                "type": "route_queue",
                "options_provider": self.route_choices,
                "repeat_key": self.repeat_config_key,
                "cycle_time_key": self.cycle_time_config_key,
            },
            **{
                key: {"type": "drop_down", "options": difficulty_options(area)}
                for area, key in MAP_DIFFICULTY_KEYS.items()
            },
            self.repeat_config_key: {"sub_configs": {True: [self.cycle_time_config_key]}},
            self.cycle_time_config_key: {"min": 0, "max": MAX_CYCLE_TIME_MS, "step": 1000, "indent": False},
        }

    def route_choices(self):
        choices = {}
        for key in route_store.folders():
            try:
                route = route_store.load(key)
                if route.runnable and route.type_id in route_labels(route):
                    choices[key] = route.name
            except (OSError, ValueError, KeyError, SyntaxError) as exc:
                self.logger.warning(f"Cannot load route {key}: {exc}")
        return choices

    def _inspect_frame(self, frame):
        running = self.running_route_key is not None and self.scheduler is not None
        if (self._checking_route_start or running) and (button := revive_button(frame)) is not None:
            raise _RouteChallengeFailed(button)
        super()._inspect_frame(frame)

    def _ensure_main(self, esc, time_out=30.0):
        # The executor runs this before starting the queue, including editor launches.
        if self.running_route_key is not None:
            return super()._ensure_main(esc, time_out=time_out)
        started = self.active_time()
        self._checking_route_start = True
        try:
            return super()._ensure_main(esc, time_out=time_out)
        except _RouteChallengeFailed as failure:
            button = failure.button
        finally:
            self._checking_route_start = False
        remaining = time_out - (self.active_time() - started)
        if remaining <= 0:
            raise RouteNavigationError(self.tr("未能完成复苏，请检查游戏画面。"))
        self._revive(button, time_out=min(remaining, self._revive_timeout))
        self._logged_in = True
        return True

    def _wait_for_revive_button(self, time_out):
        for frame in self.loop(time_out=time_out, raise_if_time_out=False):
            if (button := revive_button(frame)) is not None:
                return button
            self.sleep(0.2)
        return None

    def _revive(self, button, *, time_out):
        self.executor.check_enabled()
        self.logger.info("Challenge failed; clicking Revive")
        if self.click(*button, name="Revive", after_sleep=0) is not False:
            hud_since = None
            for frame in self.loop(time_out=time_out, raise_if_time_out=False):
                if (
                    frame is not None
                    and not self.is_loading_screen(frame)
                    and revive_button(frame) is None
                    and (self._map_hud(frame) or party_and_minimap_visible(frame))
                ):
                    now = self.active_time()
                    if hud_since is None:
                        hud_since = now
                    elif now - hud_since >= 0.35:
                        return
                else:
                    hud_since = None
                self.sleep(0.12)
        raise RouteNavigationError(self.tr("未能完成复苏，请检查游戏画面。"))

    def _run_route(self, route, *, scheduler=None):
        for attempt in range(2):
            try:
                return super()._run_route(route, scheduler=scheduler)
            except _RouteChallengeFailed:
                button = self._wait_for_revive_button(5)
                if button is None:
                    raise RouteNavigationError(self.tr("未能完成复苏，请检查游戏画面。")) from None
            except CombatTeamError:
                # A downed portrait can fail validation before the rest of the party falls.
                # Keep the original error if this is a setup issue or no failure page follows.
                frame = self.frame
                if revive_button(frame) is not None:
                    button = self._wait_for_revive_button(5)
                elif party_member_downed(frame):
                    self.logger.warning(f"Party member down on route {route.name}; waiting for the failure screen")
                    button = self._wait_for_revive_button(self._wait_for_wipe_timeout)
                else:
                    raise
                if button is None:
                    raise
            if attempt:
                raise RouteRetriesExhausted(self.tr("复苏重跑后再次挑战失败，已停止路线。"))
            self._revive(button, time_out=self._revive_timeout)
            self.logger.info(f"Revive complete; restarting route {route.name} from the start")

    def _minimum_cycle_time(self) -> int:
        value = self.config.get(self.cycle_time_config_key, 0)
        if type(value) is int and 0 <= value <= MAX_CYCLE_TIME_MS:
            return value
        return 0

    def _wait_for_next_cycle(self, deadline: float) -> None:
        if monotonic() >= deadline:
            return
        self.info_set(self.tr("路线"), self.tr("等待下一轮"))
        for _ in self.loop(time_out=math.inf, yield_frame=False):
            remaining = deadline - monotonic()
            if remaining <= 0:
                return
            if self._produce_if_due():
                continue
            # Recheck the deadline on early wakeups and keep stops responsive.
            self.executor.sleep(min(remaining, 1.0))

    def run(self):
        # A launch from the editor is a single run and leaves the saved queue intact.
        single = self.single_route_key
        self.single_route_key = None
        queue = (single,) if single else self._configured_queue()
        repeat = not single and self.config.get(self.repeat_config_key, False)
        self._from_editor = bool(single)
        self._pending_difficulties = {} if single else configured_difficulties(self.config)
        try:
            self._run_queue(queue, repeat)
        finally:
            self._pending_difficulties.clear()
            self._from_editor = False

    def _run_queue(self, queue, repeat):
        cycle_ms = self._minimum_cycle_time() if repeat else 0
        for cycle, _ in enumerate(self.loop(time_out=math.inf, yield_frame=False), 1):
            try:
                cycle_started_at = self._run_cycle(queue, cycle, repeat=repeat)
                if cycle_ms:
                    deadline = cycle_started_at + cycle_ms / 1000
                    self._run_with_recovery(partial(self._wait_for_next_cycle, deadline))
            except RoutePause:
                return
            if not repeat:
                return

    def _on_arrival_map(self, position):
        if position.area_id in self._pending_difficulties:
            self._check_difficulty(map_catalog()[position.area_id])

    def teleport_to(self, area_id, waypoint):
        try:
            return super().teleport_to(area_id, waypoint)
        except MapLocalizationError:
            # The scheduler may continue with minimap verification when the arrow is covered.
            # Still verify the terrain and difficulty before letting it start moving.
            areas = map_catalog()
            scene = areas[area_id].waypoint(waypoint).target_scene_id
            for key in self._pending_difficulties:
                if areas[key].scene_id == scene:
                    self._check_difficulty(areas[key], reopen=True)
                    break
            raise

    def _check_difficulty(self, area, *, reopen=False):
        target = self._pending_difficulties[area.id]
        ensure_difficulty(self, area, target, reopen=reopen)
        del self._pending_difficulties[area.id]

    def _run_cycle(self, queue, cycle, *, repeat=False) -> float:
        if not queue:
            raise RouteNavigationError(self.tr("请先在路线管理中录制路线，再选择路线。"))
        for position, key in enumerate(queue, 1):
            if not isinstance(key, str) or not key:
                raise RouteNavigationError(self.tr("请为队列第 {number} 项选择路线。").format(number=position))

        if cycle == 1:
            self._next_production = 0.0
        cycle_started_at = 0.0
        for position, key in enumerate(queue, 1):
            # Custom schedulers can return without taking frames. Honor stop and
            # task-level pause before loading the next route's Python code.
            self.executor.check_enabled()
            if self.paused:
                self.executor.sleep(0.1)
            if position == 1:
                cycle_started_at = monotonic()
            completed = self._run_with_recovery(
                partial(self._run_entry, key, position, len(queue), cycle),
                can_defer=repeat and len(queue) > 1,
                restore_hud=True,
            )
            if completed is not False:
                self._produce_if_due()
        return cycle_started_at

    def _produce_if_due(self):
        # Called only between routes or while waiting out the cycle timer. Never retry
        # an entire production pass through route recovery after an ambiguous click.
        if self._from_editor or not self.config.get(AUTO_KEY, False) or monotonic() < self._next_production:
            return False
        self.executor.check_enabled()
        interval = self.config.get(INTERVAL_KEY, 15)
        if type(interval) is not int or not 1 <= interval <= 1440:
            raise ValueError(self.tr("补产间隔应为 1 到 1440 分钟。"))
        try:
            task = self.get_task_by_class(HomeProductionQueueTask)
            if task is None:
                raise ProductionUnavailable(self.tr("未找到生产队列任务。"))
            self.ensure_main(time_out=30)
            task.run_plan(name=self.config.get(PLAN_KEY, ""))
        except (TaskDisabledException, FinishedException):
            raise
        except ProductionUnconfirmed as exc:
            self._next_production = math.inf
            self.log_warning(self.tr("本次路线已暂停自动生产。{error}").format(error=exc))
            self.ensure_main(time_out=30)
            return True
        except (TimeoutError, RuntimeError, WaitFailedException) as exc:
            # Arm the next interval before recovery so it cannot replay this visit.
            self._next_production = monotonic() + interval * 60
            self.log_warning(self.tr("本轮自动生产已跳过，下个补产间隔重试。{error}").format(error=exc))
            self.ensure_main(time_out=30)
            return True
        self._next_production = monotonic() + interval * 60
        return True

    def _run_entry(self, key, position, total, cycle):
        try:
            route = route_store.load(key)
        except (OSError, ValueError, KeyError) as exc:
            raise RouteNavigationError(
                self.tr("无法加载队列第 {number} 项「{route}」。{error}").format(number=position, route=key, error=exc)
            ) from exc
        self.info_set(self.tr("轮次"), cycle)
        self.info_set(self.tr("路线"), f"{position}/{total} · {route.name}")
        self.run_route(route)
