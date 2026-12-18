"""识别选中行的交互图标，按设置拾取、挖矿或砍树。"""

import re
from functools import lru_cache
from itertools import chain

from ok import Logger, TriggerTask

from src.core.base_game_task import BaseGameTask
from src.core.config_migration import migrate_collection_switches
from src.core.gathering import COLLECTION_ICONS, interaction_keys, selected_collection
from src.icons import Icons
from src.super_queue.shiny import background_blocked

logger = Logger.get_logger(__name__)

COLLECT_KEY = "f"
COLLECT_AFTER_SLEEP = 0.1
COLLECT_TIMEOUT = 10.0

# 先匹配完整的正则语法单元，保留其中的标点。
_RULE_TOKENS = re.compile(
    r"\\."  # 转义字符
    r"|\[\^?\]?(?:\\.|[^\]\\])*\]"  # 字符组
    r"|\{[0-9]*,[0-9]*\}"  # 重复次数
    r"|\(\?#(?:\\.|[^)\\])*\)"  # 正则注释
    r"|(?P<opening>\()|(?P<closing>\))|(?P<comma>[,，、､﹐﹑،])"
)


def _split_blacklist_rules(text: str):
    for line in text.splitlines():
        depth = 0
        start = 0
        for token in _RULE_TOKENS.finditer(line):
            if token.lastgroup == "opening":
                depth += 1
            elif token.lastgroup == "closing":
                depth -= 1
            elif token.lastgroup == "comma" and depth == 0:
                yield line[start : token.start()].strip()
                start = token.end()
        yield line[start:].strip()


@lru_cache(maxsize=8)
def _blacklist_patterns(text: str) -> tuple[re.Pattern, ...] | None:
    try:
        return tuple(re.compile(rule) for rule in _split_blacklist_rules(text) if rule)
    except (re.error, OverflowError, RecursionError) as error:
        logger.warning(f"收集黑名单正则无效：{error}")
        return None


class AutoPickupTask(BaseGameTask, TriggerTask):
    """确认当前选中的是采集行后按 F。"""

    view_config_while_running = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = self.tr("自动收集")
        self.description = self.tr("按已启用的类别自动拾取、挖矿或砍树。")
        self.icon = Icons.Trigger
        self.default_config.update({"挖矿": False, "砍树": False, "拾取": True})
        for key in ("挖矿黑名单", "砍树黑名单", "拾取黑名单"):
            self.default_config[key] = ""
            self.config_type[key] = {"type": "text_edit", "collapsible": True}
            self.config_description[key] = self.tr(
                "用换行、逗号或顿号分隔正则表达式。名称匹配任一规则时跳过。规则无效或名称识别不清时跳过当前目标。"
            )

    def load_config(self):
        migrate_collection_switches()
        super().load_config()

    def _can_collect(self, frame) -> bool:
        enabled = [option for option, _ in COLLECTION_ICONS if self.config[option]]
        if not enabled:
            return False
        keys = interaction_keys(self, frame)
        if len(keys) != 1:
            return False
        rules = {option: _blacklist_patterns(self.config_str(f"{option}黑名单")) for option in enabled}
        return selected_collection(self, frame, keys, rules) is not None

    def run(self):
        """每次按 F 前都在当前帧确认选中行，避免选项变化后继续拾取。"""
        if background_blocked(self):
            return
        collecting = False
        for frame in chain((self.frame,), self.loop(COLLECT_TIMEOUT, raise_if_time_out=False)):
            if frame is None or not self._can_collect(frame):
                break
            if not collecting:
                collecting = True
                logger.info("检测到可收集目标，开始自动收集")
            self.send_key(COLLECT_KEY, after_sleep=COLLECT_AFTER_SLEEP)
        if collecting:
            return True
