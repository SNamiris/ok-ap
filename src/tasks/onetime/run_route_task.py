"""Manual route settings. The shared queue host owns all execution."""

from src.core.config_migration import single_route_to_queue
from src.data.home_products import AUTO_KEY, INTERVAL_KEY, PLAN_KEY
from src.route.navigation import RouteNavigationError
from src.route.queue_adapter import RouteQueueMixin, route_plan
from src.route.recovery import RouteRecoveryMixin
from src.route.registry import route_labels
from src.route.store import DIFFICULTIES, MAP_DIFFICULTY_KEYS, MAX_CYCLE_TIME_MS, difficulty_options, route_store
from src.route.task import BaseRouteTask
from src.super_queue.model import Member, Plan
from src.tasks.onetime.home_production_queue_task import production_options


class RunRouteTask(RouteRecoveryMixin, RouteQueueMixin, BaseRouteTask):
    owns_game = True
    ensure_main_on_start = False
    config_key_migrations = {"路线": "路线队列"}
    config_value_migrations = {"路线队列": single_route_to_queue}
    route_config_key = "路线队列"
    repeat_config_key = "循环运行"
    cycle_time_config_key = "最短循环时间 (ms)"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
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

    def run(self):
        from src.tasks.onetime.super_queue_task import SuperQueueTask

        single, self.single_route_key = self.single_route_key, None
        if single:
            plan = Plan((Member("route", single),), repeat=False, production=False)
        else:
            if not self.config.get(self.route_config_key):
                raise RouteNavigationError(self.tr("请先在路线管理中录制路线，再选择路线。"))
            for position, key in enumerate(self.config[self.route_config_key], 1):
                if not isinstance(key, str) or not key.strip():
                    raise RouteNavigationError(self.tr("请为队列第 {number} 项选择路线。").format(number=position))
            plan = route_plan(self.config)
        host = self.get_task_by_class(SuperQueueTask)
        if host is None:
            raise RuntimeError(self.tr("超级队列"))
        return host.run_preset(plan, owner=self)
