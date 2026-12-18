"""逐行检查家园孵化柱并领取已孵化的奇波。"""

from src.core.base_game_task import BaseGameTask
from src.home.hatch import HatchCollector
from src.home.incubate import SelectiveIncubator
from src.icons import Icons
from src.tasks.queue_members import run_as_preset


class HomeHatchTask(BaseGameTask):
    uses_home = True
    queue_replay_safe = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.visible = False
        self.name = "自动孵化"
        self.description = "目前仅支持收取"
        self.icon = Icons.Task

    def run(self, *, shared_visit=False) -> None:
        if not shared_visit and run_as_preset(self, step="hatch"):
            return
        HatchCollector(self).run(shared_visit=shared_visit)

    def run_with_egg_hatching(self, *, shared_visit=False) -> None:
        """本地孵蛋选项只处理通过名称和词条检查的蛋。"""
        SelectiveIncubator(self).run(shared_visit=shared_visit)
