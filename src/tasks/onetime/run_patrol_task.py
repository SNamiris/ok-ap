"""Framework entry point and editor capture."""

from src.core.config_migration import single_route_to_queue
from src.core.game_window import capture_manual_frame
from src.image.map_location import locate_player
from src.patrol import PatrolPoint
from src.patrol.queue_adapter import patrol_plan, run_patrol
from src.patrol.runner import PatrolRunner
from src.patrol.store import patrol_store
from src.route.recovery import RouteRecoverySupport
from src.route.task import BaseRouteTask


class RunPatrolTask(RouteRecoverySupport, BaseRouteTask):
    # The queue host restores the HUD after checking the selected package and protection.
    ensure_main_on_start = False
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
        self._capturing = False

    def choices(self):
        choices = {}
        for key in patrol_store.folders():
            try:
                plan = patrol_store.load(key, initialize_meta=False)
                if plan.runnable:
                    choices[key] = plan.name
            except (OSError, ValueError) as exc:
                self.logger.warning(f"Cannot load patrol {key}: {exc}")
        return choices

    def ensure_main(self, esc=True, time_out=90, after_sleep=0):
        if self.running_route_key is not None:
            return BaseRouteTask.ensure_main(self, esc, time_out, after_sleep)
        return PatrolRunner(self).ensure_main(esc, time_out, after_sleep)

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
        from src.tasks.onetime.super_queue_task import SuperQueueTask

        single = self.single_route_key
        self.single_route_key = None
        self.progress = None
        config = self.config
        if single:
            config = {self.route_config_key: [single], "超视距定位": config.get("超视距定位") is True}
        plan = patrol_plan(config, tr=self.tr)
        host = self.get_task_by_class(SuperQueueTask)
        if host is None:
            raise RuntimeError(self.tr("超级队列"))
        try:
            return host.run_preset(plan, owner=self)
        finally:
            self.progress = host.progress

    def run_patrol(self, folder):
        run_patrol(self, folder)
