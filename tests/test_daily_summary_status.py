"""Regression tests for the status and report of an interrupted daily run."""

import unittest
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock, patch

from ok.task.exceptions import FinishedException, TaskDisabledException, WaitFailedException

from src.tasks.daily.daily_summary import build_summary_lines
from src.tasks.daily.daily_task_runner import DailyTaskRunner

KEYS = ("家园每日", "委托每日", "每日收菜")
STATES = ("success", "failed", "aborted", "skipped", "all")


class TestDailySummaryStatus(unittest.TestCase):
    def setUp(self):
        self.task = SimpleNamespace(
            name="一键日常",
            config=dict.fromkeys(KEYS, True),
            tr=str,
            log_info=Mock(),
            info_set=Mock(),
            ensure_main=Mock(),
            screenshot=Mock(),
        )
        self.actions = [Mock(return_value=None) for _ in KEYS]
        self.plan: list[tuple[str, Mock] | tuple[str, Mock, Mock]] = list(zip(KEYS, self.actions, strict=True))

    def assert_round(self, runner, expected, *, index=0):
        round_status = runner.final_summary["per_round"][index]
        actual = tuple(len(round_status.get(state, [])) for state in STATES)
        self.assertEqual(actual, expected)
        seen = [key for state in STATES for key in round_status.get(state, [])]
        self.assertCountEqual(seen, KEYS)
        lines = build_summary_lines(self.task, runner.final_summary)
        success, failed, aborted, skipped, pending = expected
        self.assertIn(
            f"清单任务总数: 3 | 成功: {success} | 失败: {failed} | 已中止: {aborted}"
            f" | 跳过: {skipped} | 未处理: {pending}",
            lines,
        )
        return round_status, lines

    def run_raising(self, error):
        runner = DailyTaskRunner(self.task, self.plan)
        with self.assertRaises(type(error)) as caught:
            runner.run()
        self.assertIs(caught.exception, error)
        return runner

    def test_default_home_timeout_does_not_count_unchecked_switches_as_disabled(self):
        self.task.config.update(dict.fromkeys(KEYS[1:], False))
        error = WaitFailedException()
        self.actions[0].side_effect = error
        runner = self.run_raising(error)
        per_round, lines = self.assert_round(runner, (0, 1, 0, 0, 2))
        self.assertEqual(per_round["failed"], [KEYS[0]])
        self.assertEqual(per_round["all"], list(KEYS[1:]))
        self.assertEqual(runner.final_summary["all_fail_tasks"], [(1, [KEYS[0]])])
        self.assertEqual(lines[lines.index("未处理任务:") + 1], f"  {KEYS[1]}, {KEYS[2]}")
        self.assertEqual(runner.final_summary["exception"], "WaitFailedException")

    def test_normal_default_and_all_disabled(self):
        for enabled, expected in ((True, (1, 0, 0, 2, 0)), (False, (0, 0, 0, 3, 0))):
            with self.subTest(enabled=enabled):
                self.task.config.update({KEYS[0]: enabled, KEYS[1]: False, KEYS[2]: False})
                runner = DailyTaskRunner(self.task, self.plan)
                runner.run()
                self.assert_round(runner, expected)

    def test_switch_error_does_not_remove_the_unchecked_item(self):
        error = ValueError("cannot read switch")
        self.plan[0] = (KEYS[0], self.actions[0], Mock(side_effect=error))
        runner = self.run_raising(error)
        per_round, _ = self.assert_round(runner, (0, 0, 0, 0, 3))
        self.assertEqual(per_round["all"], list(KEYS))
        self.assertEqual(runner.final_summary["failure_details"], {})
        self.actions[0].assert_not_called()

    def test_middle_timeout_keeps_next_task_unprocessed(self):
        error = WaitFailedException("navigation")
        self.actions[1].side_effect = error
        runner = self.run_raising(error)
        per_round, _ = self.assert_round(runner, (1, 1, 0, 0, 1))
        self.assertEqual(per_round["failed"], [KEYS[1]])
        self.assertEqual(per_round["all"], [KEYS[2]])
        self.actions[2].assert_not_called()

    def test_ensure_main_exception_marks_the_selected_task(self):
        error = WaitFailedException("ensure main")
        self.task.ensure_main.side_effect = error
        runner = self.run_raising(error)
        self.assert_round(runner, (0, 1, 0, 0, 2))
        self.actions[0].assert_not_called()

    def test_framework_control_signals_are_not_failures(self):
        for error in (TaskDisabledException(), FinishedException()):
            with self.subTest(error=type(error).__name__):
                self.actions[1].side_effect = error
                runner = self.run_raising(error)
                per_round, lines = self.assert_round(runner, (1, 0, 1, 0, 1))
                self.assertEqual(per_round["aborted"], [KEYS[1]])
                self.assertEqual(runner.final_summary["status"], "已中止")
                self.assertEqual(runner.final_summary["failure_details"], {})
                self.assertEqual(runner.final_summary["all_fail_tasks"], [])
                self.assertEqual(lines[lines.index("已中止任务:") + 1], f"  {KEYS[1]}")
                self.actions[2].assert_not_called()

    def test_false_is_counted_and_execution_continues(self):
        self.actions[1].return_value = False
        runner = DailyTaskRunner(self.task, self.plan)
        runner.run()
        self.assert_round(runner, (2, 1, 0, 0, 0))
        self.actions[2].assert_called_once()

    def test_diagnostic_failure_after_false_does_not_double_count_or_change_propagation(self):
        self.actions[0].return_value = False
        error = OSError("screenshot unavailable")
        self.task.screenshot.side_effect = error
        runner = self.run_raising(error)
        per_round, _ = self.assert_round(runner, (0, 1, 0, 0, 2))
        self.assertEqual(per_round["failed"], [KEYS[0]])
        self.assertEqual(runner.final_summary["all_fail_tasks"], [(1, [KEYS[0]])])
        self.actions[1].assert_not_called()

    def test_rounds_keep_prior_results_and_pre_round_failure_creates_no_fake_round(self):
        error = WaitFailedException("switch")

        def accounts(**_):
            self.task.current_account_id = "a"
            yield 0, 3
            self.task.current_account_id = "b"
            yield 1, 3
            self.task.current_account_id = "c"
            raise error

        self.task.config["多账户模式"] = True
        self.task.iter_multi_account_context = accounts
        self.actions[1].side_effect = [False, None]
        runner = self.run_raising(error)
        self.assertEqual(len(runner.final_summary["per_round"]), 2)
        round_a, _ = self.assert_round(runner, (2, 1, 0, 0, 0))
        round_b, _ = self.assert_round(runner, (3, 0, 0, 0, 0), index=1)
        self.assertEqual((round_a["account_id"], round_b["account_id"]), ("a", "b"))
        self.assertEqual(runner.final_summary["all_fail_tasks"], [(1, [KEYS[1]])])
        self.assertNotIn("c", runner.final_summary["failure_details"])
        self.assertEqual(runner.final_summary["current_task"], "")

    def test_prior_failure_detail_is_not_counted_as_failure_in_later_aborted_round(self):
        error = TaskDisabledException()

        def repeated_account(**_):
            self.task.current_account_id = "same-account"
            yield 0, 2
            yield 1, 2

        self.task.config["多账户模式"] = True
        self.task.iter_multi_account_context = repeated_account
        self.actions[1].side_effect = [False, error]
        runner = self.run_raising(error)
        first, _ = self.assert_round(runner, (2, 1, 0, 0, 0))
        second, lines = self.assert_round(runner, (1, 0, 1, 0, 1), index=1)
        self.assertEqual(first["failed"], [KEYS[1]])
        self.assertEqual(second["aborted"], [KEYS[1]])
        self.assertEqual(second["failed"], [])
        self.assertEqual(runner.final_summary["all_fail_tasks"], [(1, [KEYS[1]])])
        self.assertEqual(runner.final_summary["failure_details"], {"same-account": {KEYS[1]: "任务返回 False"}})
        self.assertIn(f"  第1轮: {KEYS[1]}", lines)
        self.assertNotIn(f"  第2轮: {KEYS[1]}", lines)

    def test_preparation_error_in_entered_account_keeps_all_planned_tasks_pending(self):
        error = WaitFailedException("round preparation")

        def accounts(**_):
            self.task.current_account_id = "account-a"
            yield 0, 1

        self.task.config["多账户模式"] = True
        self.task.iter_multi_account_context = accounts
        self.task.ensure_main.side_effect = error
        runner = self.run_raising(error)
        per_round, _ = self.assert_round(runner, (0, 0, 0, 0, 3))
        self.assertEqual(per_round["account_id"], "account-a")
        self.assertEqual(per_round["all"], list(KEYS))
        self.assertEqual(runner.final_summary["status"], "异常结束")
        self.assertEqual(runner.final_summary["current_task"], "")
        self.assertEqual(runner.final_summary["all_fail_tasks"], [])
        self.assertEqual(runner.final_summary["failure_details"], {})
        for action in self.actions:
            action.assert_not_called()

    def test_report_accepts_old_round_without_aborted_key(self):
        report = build_summary_lines(
            self.task,
            {"per_round": [{"success": [KEYS[0]], "failed": [], "skipped": [], "all": list(KEYS[1:])}]},
        )
        self.assertIn("清单任务总数: 3 | 成功: 1 | 失败: 0 | 已中止: 0 | 跳过: 0 | 未处理: 2", report)

    def test_report_setting_false_does_not_create_report(self):
        from src.tasks.onetime.daily_task import DailyTask

        self.task.config["生成汇总文件"] = False
        with patch("src.tasks.onetime.daily_task.create_task_summary_report") as create_report:
            self.assertTrue(DailyTask.run_daily_finally(cast(DailyTask, self.task)))
            create_report.assert_not_called()


if __name__ == "__main__":
    unittest.main()
