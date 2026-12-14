"""Framework entry point and editor capture."""

from collections import deque
from functools import partial

from src.core.config_migration import single_route_to_queue
from src.core.game_window import capture_manual_frame
from src.core.local_meta import local_package
from src.image.map_location import locate_player
from src.patrol import Patrol, PatrolPoint, PatrolScheduler
from src.patrol.scheduler import PatrolCheckpoint
from src.patrol.store import patrol_store
from src.patrol.target_tracker import PatrolTargetSession
from src.route.recovery import RouteRecoveryMixin
from src.route.task import BaseRouteTask


class RunPatrolTask(RouteRecoveryMixin, BaseRouteTask):
    config_key_migrations = {"巡游路线": "巡游队列"}
    config_value_migrations = {"巡游队列": single_route_to_queue}
    route_config_key = "巡游队列"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = self.tr("运行巡游")
        self.description = self.tr("按队列顺序巡游一遍，同一条巡游可以多次添加。可在巡游管理中编辑路线和查看进度。")
        self.support_schedule_task = True
        self.default_config = {self.route_config_key: [], "超视距定位": False}
        self.config_description = {
            "超视距定位": "停稳后转动视角测距，同一队列共享特殊奇波坐标。长航段中目标即将消失时会短暂停留。"
        }
        self.config_type = {self.route_config_key: {"type": "patrol_queue", "options_provider": self.choices}}
        self.progress = None
        self._checkpoint = None
        self._target_session: PatrolTargetSession | None = None
        self._capturing = False

    def choices(self):
        choices = {}
        for key in patrol_store.folders():
            try:
                plan = patrol_store.load(key)
                if plan.runnable:
                    choices[key] = plan.name
            except (OSError, ValueError) as exc:
                self.logger.warning(f"Cannot load patrol {key}: {exc}")
        return choices

    def next_frame(self):
        if self._capturing:
            return capture_manual_frame(self.executor.device_manager)
        return super().next_frame()

    def capture_point(self, area_id):
        # The editor may start on an already open regional map or on the ordinary HUD.
        # All map reads, including automatic panning and confirmation, need fresh frames.
        self._capturing = True
        try:
            frame = self.next_frame()
            position = locate_player(frame)
            if position is None:
                position = self.get_player_position()
            if position.area_id != area_id:
                raise ValueError(self.tr("地图与巡游路线不符。"))
            return PatrolPoint(position.x, position.z)
        finally:
            self._capturing = False

    def run(self):
        active_calibration = self.config.get("超视距定位") is True
        single = self.single_route_key
        self.single_route_key = None
        self.progress = None
        queue = (single,) if single else self._configured_queue()
        if not queue:
            raise ValueError(self.tr("请先选择巡游路线。"))
        for position, key in enumerate(queue, 1):
            if not isinstance(key, str) or not key:
                raise ValueError(self.tr("请为队列第 {number} 项选择巡游。").format(number=position))

        # A patrol queue runs once. Only unfinished entries return to the tail,
        # and duplicate selections keep independent checkpoints.
        pending = deque((position, key, PatrolCheckpoint()) for position, key in enumerate(queue, 1))
        self._target_session = PatrolTargetSession() if active_calibration else None
        try:
            while pending:
                position, key, self._checkpoint = pending.popleft()
                self.progress = None
                completed = self._run_with_recovery(
                    partial(self._run_entry, key, position, len(queue)),
                    can_defer=bool(pending),
                    restore_hud=True,
                )
                if not completed:
                    pending.append((position, key, self._checkpoint))
                    self.ensure_main(time_out=30)
        finally:
            self._checkpoint = None
            self._target_session = None

    def _run_entry(self, key, position, total):
        self.executor.check_enabled()
        if self.paused:
            self.executor.sleep(0.1)
        try:
            plan = patrol_store.load(key)
        except (OSError, ValueError) as exc:
            raise ValueError(
                self.tr("无法加载队列第 {number} 项「{route}」。{error}").format(number=position, route=key, error=exc)
            ) from exc
        self.info_set(self.tr("巡游"), f"{position}/{total} · {plan.name}")
        self.running_route_key = key
        try:
            self.run_patrol(plan.directory)
        finally:
            self.running_route_key = None
        return True

    def run_patrol(self, folder):
        self.progress = None
        with local_package(folder / "meta.py") as (meta, source):
            plan = Patrol.parse(source, (source / "patrol.json").read_bytes())
            factory = meta.get("scheduler")
            if not callable(factory):
                raise ValueError("Patrol META needs a scheduler")
            scheduler = factory(self, plan)
            if not isinstance(scheduler, PatrolScheduler) or scheduler.task is not self or scheduler.plan is not plan:
                raise TypeError("Expected a PatrolScheduler bound to this task and plan")
            if isinstance(self._checkpoint, PatrolCheckpoint):
                scheduler.checkpoint = self._checkpoint
            if isinstance(self._target_session, PatrolTargetSession):
                scheduler.target_session = self._target_session
            with self._watch_frames(None, None):
                scheduler.execute()
