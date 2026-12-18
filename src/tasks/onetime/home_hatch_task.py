"""孵化桩只访问一次，根据任务设置选择领取或补蛋。"""

from src.core.base_game_task import BaseGameTask
from src.core.config_migration import migrate_hatch_config
from src.home.hatch import HatchCollector
from src.home.hatch_config import (
    COLLECT,
    DEFAULTS,
    FILTERED,
    HATCH_KEYS,
    MODE,
    ORDERED,
    REFILL,
    SPECIAL,
    STRATEGY,
    validate_settings,
)
from src.home.incubate import HatchIncubator, SelectiveIncubator
from src.icons import Icons
from src.tasks.queue_members import run_as_preset


class HomeHatchTask(BaseGameTask):
    uses_home = True
    queue_replay_safe = True
    scroll_cursor_delay = 0.1
    sub_task_config_name = "HomeHatchTask"
    sub_task_default_config = DEFAULTS
    config_key_migrations = HATCH_KEYS

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = self.tr("自动孵化")
        self.description = self.tr("领取已孵化的奇波，可选择消耗星结卡补蛋。")
        self.icon = Icons.Task
        self.default_config.update(self.sub_task_default_config)
        self.config_type.update(
            {
                MODE: {"type": "drop_down", "options": [COLLECT, REFILL], "sub_configs": {REFILL: [STRATEGY]}},
                STRATEGY: {"type": "drop_down", "options": [FILTERED, ORDERED], "sub_configs": {ORDERED: [SPECIAL]}},
            }
        )
        self.config_description.update(
            {
                MODE: "仅领取不消耗星结卡。补蛋时先领取，再填充空位。",
                STRATEGY: "按条件筛选会核对蛋名和词条。按列表顺序会依次选择可用的蛋。",
                SPECIAL: "关闭时跳过右上角带特殊标志的奇波蛋。开启后按列表顺序一起孵化。",
            }
        )

    def load_config(self):
        migrate_hatch_config()
        super().load_config()

    def run(self, *, shared_visit=False) -> None:
        if not shared_visit and run_as_preset(self, step="hatch", step_settings={}):
            return
        settings = {key: self._sub_task_cfg(key) for key in DEFAULTS}
        validate_settings(settings)
        if settings[MODE] == COLLECT:
            HatchCollector(self).run(shared_visit=shared_visit)
            return
        if settings[STRATEGY] == FILTERED:
            incubator = SelectiveIncubator(self)
        else:
            incubator = HatchIncubator(self, include_special=settings[SPECIAL])
        incubator.run(shared_visit=shared_visit)
        self.info_set(self.tr("本次放入的奇波蛋"), incubator.started)


class LegacyIncubateShortcut(BaseGameTask):
    """Keep -t 16 from resolving to a different task. No separate UI or settings."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.visible = False

    def run(self):
        run_as_preset(self, step="hatch", step_settings={MODE: REFILL, STRATEGY: ORDERED})
