"""Bound recovery of cloud input failures without changing a recorded route."""

from ok.task.exceptions import FinishedException, TaskDisabledException
from playwright.async_api import Error as PlaywrightError

from cloud.stream_recovery import CloudStreamInterrupted, _page, recover_stream
from src.combat.combat_state import CombatOutcome
from src.core.base_mixin.map_mixin import MapUnavailableError
from src.image.combat_hud import battle_visible
from src.interaction.mouse import InputFocusError
from src.route.navigation import RouteInputReleaseError, RouteNavigationError, party_and_minimap_visible
from src.route.shiny_scheduler import ShinyScheduler
from src.tasks.onetime.super_queue_task import SuperQueueTask as NativeSuperQueueTask
from src.tasks.queue_members import InvalidMember, ReviewRequired


class CloudRouteStalled(TaskDisabledException):
    """An unattended retry would repeat the same unconfirmed operation."""


class NoRouteProgress(RouteNavigationError):
    pass


class CloudRouteRecovery(NativeSuperQueueTask):
    _repeat_queue = False
    _watch_stream = False
    _next_stream_check = 0.0

    def _window_open(self):
        # The stream's own pass/reconnect loop owns recovery, not a Windows HWND.
        return False

    def reconnect_cloud_stream(self, task):
        try:
            return recover_stream(task, allow_start=self._repeat_queue)
        finally:
            # A timeout can follow a successful page reload. Revalidate the
            # active route's map even if the recovery attempt itself failed.
            task.invalidate_difficulties()

    def _run_plan(self, plan):
        # Both direct and preset launches pass through here. A trial uses a
        # snapshot of the saved plan and must not inherit its recurring policy.
        self._repeat_queue = plan.repeat and not self.trial
        try:
            return super()._run_plan(plan)
        finally:
            self._repeat_queue = False

    def _inspect_frame(self, frame):
        if self._watch_stream and (frame is None or self.active_time() >= self._next_stream_check):
            self._next_stream_check = self.active_time() + 2
            phase = _page(self.executor.interaction.capture.session)
            if phase != "play":
                raise CloudStreamInterrupted(phase)
        return super()._inspect_frame(frame)

    def run_route(self, route, *, scheduler=None):
        if not self._repeat_queue or route.type_id != "shiny":
            return super().run_route(route, scheduler=scheduler)
        device = self.executor.interaction
        remaining = 2
        for _ in self.loop(time_out=300, yield_frame=False):
            self.executor.check_enabled()
            self._watch_stream = True
            try:
                return super().run_route(route, scheduler=scheduler)
            except (
                TaskDisabledException,
                FinishedException,
                RouteInputReleaseError,
                InputFocusError,
                InvalidMember,
                ReviewRequired,
            ):
                raise
            except Exception as exc:
                if not self._can_replay_route():
                    raise
                self.logger.warning(f"Cloud route interrupted: {type(exc).__name__}: {exc}")
                if not isinstance(exc, CloudStreamInterrupted) and _page(device.capture.session) == "play":
                    frame = device.capture.get_frame()
                    if frame is not None and (party_and_minimap_visible(frame) or battle_visible(frame)):
                        raise  # The scheduler owns the failed action's retry budget.
            finally:
                self._watch_stream = False

            if not remaining:
                raise CloudRouteStalled(self.tr("串流恢复次数已耗尽。"))
            remaining -= 1
            with self.watching(route.type_id, route, scheduler=scheduler):
                for _ in self.loop(time_out=60, yield_frame=False):
                    self.executor.check_enabled()
                    try:
                        self.reconnect_cloud_stream(self)
                        device.release_inputs()
                        self.logger.info("Cloud route: 串流已恢复，从本轮起点继续")
                        break
                    except (TaskDisabledException, FinishedException, RouteInputReleaseError, InputFocusError):
                        raise
                    except (ConnectionError, TimeoutError, PlaywrightError) as exc:
                        self.logger.warning(f"Cloud recovery: 保留当前轮次，15 秒后重试：{exc}")
                        self.executor.sleep(15)

    def _map_input_state(self):
        session = self.executor.interaction.capture.session
        try:
            return session._run(session.page.evaluate("() => window.__okApMapInput?.() || null"))
        except (TimeoutError, ConnectionError, PlaywrightError):
            return None

    def _open_player_map(self):
        before = self._map_input_state()
        try:
            super()._open_player_map()
        except MapUnavailableError as exc:
            if type(exc) is not MapUnavailableError or not self._can_drive():
                raise
            for frame in self.loop(time_out=22, raise_if_time_out=False):
                if frame is None or self.is_loading_screen(frame):
                    continue
                state = self._map_input_state()
                self.logger.warning(f"Cloud map unconfirmed: {exc}; browser M before={before}, after={state}")
                if not state or state["focus"] not in ("page", "game") or not self._can_drive():
                    raise
                # Re-arm input only on the live field. Each map attempt checks
                # fresh screenshots and may already find a late transition.
                if self._map_hud(frame):
                    height, width = frame.shape[:2]
                    self.click(width // 2, height // 2, down_time=0.08)
                    self.sleep(0.2)
                try:
                    super()._open_player_map()
                    break
                except MapUnavailableError as retry:
                    if type(retry) is not MapUnavailableError:
                        raise
            else:
                raise
        self.logger.info(f"Cloud map confirmed on stream: browser M before={before}, after={self._map_input_state()}")

    def _create_scheduler(self, route, factory):
        scheduler = super()._create_scheduler(route, factory)
        if isinstance(scheduler, ShinyScheduler) and route is not None:
            scheduler.combat.plan_interrupts = (*scheduler.combat.plan_interrupts, CloudStreamInterrupted)
            ShinyProgress(self, scheduler).attach()
        return scheduler


class ShinyProgress:
    # A productive fight extends the shorter deadline. A single waypoint can
    # never use a full ten-minute respawn period for repeated target checks.
    idle_seconds = 180
    point_seconds = 300

    def __init__(self, task, scheduler):
        self.task = task
        self.scheduler = scheduler
        self.inspect = scheduler.on_frame
        self.at_point = scheduler.on_point
        self.allow_retry = scheduler._retry_route
        self.last_fight = None
        self.recovering = False
        self.timeout_raised = False
        self.reconnected = False
        self.failures = 0
        self.last_point = self.last_activity = task.active_time()

    def attach(self):
        self.scheduler.on_frame = self.frame
        self.scheduler.on_point = self.point
        self.scheduler._retry_route = self.retry

    def frame(self, frame):
        self.inspect(frame)  # A shiny or manual cancellation takes precedence.
        if self.recovering or self.timeout_raised or not self.task.running_route_key:
            return
        now = self.task.active_time()
        fight = self.scheduler.combat.last_result
        if fight is not self.last_fight:
            self.last_fight = fight
            if fight and fight.entered and fight.outcome == CombatOutcome.ENDED:
                self.last_activity = now
        if now - self.last_activity >= self.idle_seconds or now - self.last_point >= self.point_seconds:
            self.timeout_raised = True
            raise NoRouteProgress("云游戏路线长时间没有完成新的点位")

    def point(self, index, lap):
        result = self.at_point(index, lap)
        self.last_point = self.last_activity = self.task.active_time()
        self.failures = 0
        self.reconnected = False
        self.timeout_raised = False
        return result

    def stop(self, message):
        self.task.log_error(message, notify=True)
        raise CloudRouteStalled(message)

    def retry(self, exc, segment, retried):
        if isinstance(exc, CloudStreamInterrupted):
            return False
        if not self.allow_retry(exc, segment, retried):
            return False
        self.failures += 1
        if self.failures < 2 and not isinstance(exc, NoRouteProgress):
            return True
        if self.task._watch_stream is True:
            return False  # The repeat queue distinguishes a failed pass from a lost stream.
        if self.reconnected or not self.task.reconnect_cloud_stream:
            self.stop(f"云游戏路线恢复后仍未推进，已停止重试。最近错误为 {exc}")
        self.reconnected = True
        self.recovering = True
        self.task.logger.warning(f"云游戏路线连续未推进，重新连接当前串流：{exc}")
        try:
            self.task.reconnect_cloud_stream(self.task)
        except TaskDisabledException:
            raise
        except Exception as error:
            self.stop(f"云游戏串流恢复失败，已停止重试。{error}")
        finally:
            self.recovering = False
        self.failures = 0
        self.timeout_raised = False
        self.last_point = self.last_activity = self.task.active_time()
        return True
