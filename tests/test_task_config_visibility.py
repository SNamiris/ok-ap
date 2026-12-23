"""任务注册表、调试入口和配置表单的可见性约定。"""

import unittest
from importlib import import_module
from unittest.mock import Mock

from ok.ui.qt.widget.CustomTab import CustomTab

from src.config import config

HIDDEN = {"SuperQueueTask", "HomeInventoryTask", "HomeProductionTask", "HomeReplenishTask", "LegacyIncubateShortcut"}

EXPECTED_VISIBLE_KEYS = {
    "DailyTask": [
        "自动孵化",
        "自动生产",
        "一键家园订单",
        "委托每日",
        "每日收菜",
        "自动买种子",
        "家园每日",
        "生成汇总文件",
        "自动打开汇总文件",
    ],
    "HomeDailyTask": ["自动添加种子"],
    "HomeHatchTask": ["孵化模式", "选蛋策略", "允许特殊标志蛋"],
    "AutoPickupTask": ["挖矿", "砍树", "拾取", "挖矿黑名单", "砍树黑名单", "拾取黑名单"],
    "AutoSprintTask": [
        "快速奔跑角色数量",
        "Shift 连按间隔 (ms)",
        "切换角色间隔 (ms)",
        "切人后首次冲刺延迟 (ms)",
        "长按 Shift 时关闭自动战斗",
    ],
    "AutoMinigameTask": ["祖赞卡之梯", "音游", "宝箱开锁", "奇波好伙伴", "输入延迟 (ms)", "画调试框"],
    "StarLinkAssistTask": [
        "检测绿色",
        "检测黄色",
        "检测红色",
        "要求环形",
        "记录点击日志",
        "画调试框",
        "按 E 开关星结",
    ],
    "TestTreasureBandTask": [
        "V 下限",
        "S 上限",
        "最小高度",
        "最大宽度",
        "最小长宽比",
        "显示被过滤候选",
        "自动开启覆盖层",
        "结束时保存截图",
    ],
    "TestUINavigateTask": [
        "目标界面",
        "超时时间(秒)",
        "防抖等待(秒)",
    ],
    "TestTeleportTask": ["目标传送点"],
}


class TestTaskVisibility(unittest.TestCase):
    def test_registered_tabs_load_and_tasks_expose_only_public_controls(self):
        tabs = config["custom_tabs"]
        self.assertTrue(tabs)
        self.assertEqual(len(tabs), len({name for _, name in tabs}))
        for module, name in tabs:
            with self.subTest(tab=name):
                tab = getattr(import_module(module), name)
                self.assertTrue(issubclass(tab, CustomTab))
                self.assertTrue(tab.name)

        entries = config["onetime_tasks"] + config["trigger_tasks"]
        names = [name for _, name in entries]
        self.assertEqual(names[18:20], ["HomeInventoryTask", "ChiyoTask"])
        self.assertIn("AutoCombatTask", names)
        self.assertNotIn("AutoFlashDefenseTask", names)
        self.assertEqual(len(names), len(set(names)))
        self.assertLessEqual(EXPECTED_VISIBLE_KEYS.keys() | HIDDEN, set(names))

        for module, name in entries:
            for debug in (False, True):
                with self.subTest(task=name, debug=debug):
                    cls = getattr(import_module(module), name)
                    task = cls(Mock(debug=debug, exit_event=None), Mock(tr=str))
                    visible = debug if module.startswith("src.tasks.test.") else name not in HIDDEN
                    self.assertIs(task.visible, visible)
                    if not visible:
                        self.assertFalse(task.support_schedule_task)
                    defaults = task.default_config
                    self.assertLessEqual(task.config_description.keys(), defaults.keys())
                    if name in EXPECTED_VISIBLE_KEYS:
                        self.assertEqual([k for k in defaults if not k.startswith("_")], EXPECTED_VISIBLE_KEYS[name])
                    if name == "AutoCombatTask":
                        self.assertFalse(defaults["启用红光闪避"])
                        self.assertFalse(defaults["启用黄光弹反"])
                        self.assertNotIn("自动闪避与弹反", defaults)
                    if name == "AutoMinigameTask":
                        self.assertFalse(defaults["奇波好伙伴"])
                        self.assertEqual(defaults["_校准稳定帧数"], 5)
                        self.assertEqual(defaults["_条带存在阈值"], 0.15)
                        self.assertIn("_单次运行时长上限(秒)", defaults)
