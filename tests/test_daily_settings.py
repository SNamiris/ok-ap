"""Daily settings in the account editor and during queue dispatch."""

import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

from src.account.context import AccountScope
from src.gui.account_config_tab import AccountConfigTab
from src.tasks.account_session import QueueEnvironment
from src.tasks.onetime.claim_daily_task import ClaimDailyTask
from src.tasks.onetime.commission_daily_task import CommissionDailyTask
from src.tasks.onetime.daily_task import DailyTask
from src.tasks.onetime.home_daily_task import HomeDailyTask
from src.tasks.queue_members import InvalidMember


class TestAccountEditor(unittest.TestCase):
    def test_daily_editing_needs_no_switch_permission_and_merges_only_changed_keys(self):
        executor = Mock(trigger_tasks=[])
        tasks = [
            cls(executor, SimpleNamespace(tr=str))
            for cls in (DailyTask, HomeDailyTask, ClaimDailyTask, CommissionDailyTask)
        ]
        executor.onetime_tasks = [*tasks, tasks[0], SimpleNamespace()]
        for task in tasks:
            task.config = dict(task.default_config)
        daily, _, _, commission = tasks
        first, second = "acc_00000000000a", "acc_00000000000b"
        registry = {first: {"username": "first"}, second: {"username": "second"}}
        self.assertEqual(
            set(daily.default_config),
            set(DailyTask.summary_sections) | {"生产方案", "生成汇总文件", "自动打开汇总文件"},
        )
        tab: Any = SimpleNamespace(
            executor=executor,
            overrides_data={"account_registry": registry, "accounts": {}},
            current_account_id=second,
            current_account_name="second",
            tr=str,
            current_task=commission,
            _set_status=Mock(),
        )
        tab._config_key_set = lambda task, name: AccountConfigTab._config_key_set(tab, task, name)
        tab._apply_current_task_override = lambda: AccountConfigTab._apply_current_task_override(tab)
        self.assertEqual(AccountConfigTab._collect_tasks(tab), tasks)
        settings, keys = AccountConfigTab._build_virtual_config(tab, daily, second)
        self.assertIn("委托每日", keys)
        self.assertEqual(set(settings), set(DailyTask.summary_sections) | {"生产方案"})
        self.assertNotIn("生成汇总文件", keys)
        selected, _ = AccountConfigTab._build_virtual_config(tab, commission, second)
        tab.current_virtual_config = selected
        latest = {
            "account_registry": registry,
            "accounts": {first: {"CommissionDailyTask": dict[str, object](选择委托="结晶萃取")}},
        }
        with patch("src.gui.account_config_tab.update_overrides", side_effect=lambda merge: merge(latest)) as save:
            self.assertFalse(AccountConfigTab._save_pending_changes(tab))
            self.assertFalse(AccountConfigTab._save_pending_changes(tab, show_status=True))
            save.assert_not_called()
            selected["选择委托"] = "祖灵战歌"
            self.assertTrue(AccountConfigTab._save_pending_changes(tab))
            self.assertEqual(latest["accounts"][second], {"CommissionDailyTask": {"选择委托": "祖灵战歌"}})
            self.assertEqual(commission.config, commission.default_config)
            self.assertEqual(latest["accounts"][first], {"CommissionDailyTask": {"选择委托": "结晶萃取"}})
            latest["accounts"][second]["CommissionDailyTask"]["使用游戏内自动战斗"] = True
            selected["选择委托"] = "千锤百炼"
            self.assertTrue(AccountConfigTab._save_pending_changes(tab))
            self.assertEqual(
                latest["accounts"][second]["CommissionDailyTask"],
                {"选择委托": "千锤百炼", "使用游戏内自动战斗": True},
            )
            self.assertFalse(AccountConfigTab._save_pending_changes(tab))
            self.assertEqual(save.call_count, 2)

    def test_preset_cannot_run_as_a_nested_member(self):
        for cls in (DailyTask, HomeDailyTask, CommissionDailyTask, ClaimDailyTask):
            with self.subTest(cls=cls):
                task = cls(Mock(), SimpleNamespace(tr=str))
                vars(task)["queue_context"] = Mock()
                with self.assertRaises(InvalidMember):
                    task.run()
                task.executor.get_task_by_class.assert_not_called()


class TestDailySettings(unittest.TestCase):
    def test_subtask_follows_member_account_and_task_defaults(self):
        task = CommissionDailyTask(Mock(), SimpleNamespace(tr=str))
        task.config = {"选择委托": "深巢梦魇"}
        original = task.config
        values = {"CommissionDailyTask": {"选择委托": "苍雷之卫", "使用游戏内自动战斗": "开启"}}
        scope = AccountScope("acc_00000000000b", "second", values.get)
        environment = QueueEnvironment(scope)
        self.assertEqual(task.commission_name, "深巢梦魇")
        self.assertFalse(task._sub_task_cfg("使用游戏内自动战斗"))
        with task.use_account(scope):
            self.assertEqual(task.commission_name, "苍雷之卫")
            self.assertIs(task._sub_task_cfg("使用游戏内自动战斗"), True)
        _, config = environment.settings(task, {"选择委托": "结晶萃取"})
        with task.use_account(scope, config=config):
            self.assertEqual(task.commission_name, "结晶萃取")
            self.assertEqual(task.current_user, "second")
        self.assertIs(task.config, original)
        self.assertEqual(task.current_account_id, "")
        self.assertEqual(task.current_user, "")

    def test_cancelled_claim_restores_task_settings(self):
        task = ClaimDailyTask(Mock(), SimpleNamespace(tr=str))
        task.config = dict(task.default_config)
        values = {"ClaimDailyTask": {"删除已读邮件": "false"}}
        with (
            self.assertRaisesRegex(RuntimeError, "cancelled"),
            task.use_account(AccountScope("acc_00000000000b", "second", values.get)),
        ):
            self.assertIs(task._sub_task_cfg("删除已读邮件"), False)
            raise RuntimeError("cancelled")
        self.assertIs(task._sub_task_cfg("删除已读邮件"), True)
        self.assertEqual(task.current_account_id, "")


if __name__ == "__main__":
    unittest.main()
