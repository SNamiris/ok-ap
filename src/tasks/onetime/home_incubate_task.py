"""逐桩领取已孵化的奇波，并按列表顺序填充空位。"""

from src.core.base_game_task import BaseGameTask
from src.home.incubate import HatchIncubator
from src.icons import Icons
from src.tasks.queue_members import run_as_preset


class HomeIncubateTask(BaseGameTask):
    uses_home = True
    queue_replay_safe = True
    sub_task_config_name = "HomeIncubateTask"
    sub_task_default_config = {"孵化带特殊标志的蛋": False}
    sub_task_config_description = {
        "孵化带特殊标志的蛋": "关闭时跳过右上角带特殊标志的奇波蛋。开启后按列表顺序一起孵化。",
    }
    scroll_cursor_delay = 0.1

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "自动孵蛋"
        self.description = "逐桩领取已孵化的奇波，按列表顺序用星结卡孵蛋，跳过已在孵化或排队的蛋。"
        self.icon = Icons.Task
        self.default_config.update(self.sub_task_default_config)
        self.config_description.update(self.sub_task_config_description)

    def _include_special(self) -> bool:
        return self._sub_task_cfg("孵化带特殊标志的蛋") is True

    def run(self, *, shared_visit=False):
        if not shared_visit and run_as_preset(self):
            return
        incubator = HatchIncubator(self, include_special=self._include_special())
        if shared_visit:
            incubator.run(shared_visit=True)
        else:
            incubator.run()
        self.info_set(self.tr("本次放入的奇波蛋"), incubator.started)
