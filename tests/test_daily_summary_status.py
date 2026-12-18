"""A daily report contains the independent results of one finished or interrupted group."""

import unittest
from unittest.mock import Mock, patch

from src.super_queue.scheduler import Done
from src.tasks.daily.daily_summary import build_summary_lines, summarize_group
from src.tasks.onetime.daily_task import DailyTask

KEYS = ("家园每日", "委托每日", "每日收菜")
STATES = ("success", "failed", "aborted", "skipped", "pending")


class TestDailySummaryStatus(unittest.TestCase):
    def setUp(self):
        self.task = object.__new__(DailyTask)
        self.task.name = "一键日常"
        self.task.config = {"生成汇总文件": True, "自动打开汇总文件": False}
        self.task.tr = Mock(side_effect=str)
        self.log_info = Mock()
        self.task.log_info = self.log_info

    def group(self, *results, interrupted=False, account=""):
        grouped = dict(zip(KEYS, results, strict=False))
        return summarize_group(KEYS, grouped, account_id=account, interrupted=interrupted)

    def assert_sections(self, summary, expected):
        self.assertEqual(tuple(len(summary[key]) for key in STATES), expected)
        self.assertCountEqual([item for key in STATES for item in summary[key]], KEYS)
        lines = build_summary_lines(self.task, summary)
        success, failed, aborted, skipped, pending = expected
        self.assertIn(
            f"清单任务总数: 3 | 成功: {success} | 失败: {failed} | 已中止: {aborted}"
            f" | 跳过: {skipped} | 未处理: {pending}",
            lines,
        )
        return lines

    def test_home_timeout_does_not_count_pending_tasks_as_disabled(self):
        summary = self.group([Done("failed", "WaitFailedException")], [Done("pending")], [Done("pending")])
        lines = self.assert_sections(summary, (0, 1, 0, 0, 2))
        self.assertEqual(summary["failed"], [KEYS[0]])
        self.assertEqual(summary["pending"], list(KEYS[1:]))
        self.assertEqual(lines[lines.index("未处理任务:") + 1], f"  {KEYS[1]}, {KEYS[2]}")
        self.assertEqual(summary["failure_details"][KEYS[0]], "WaitFailedException")

    def test_normal_default_and_all_disabled(self):
        self.assert_sections(self.group([Done()]), (1, 0, 0, 2, 0))
        self.assert_sections(self.group(), (0, 0, 0, 3, 0))

    def test_multiple_steps_in_a_section_keep_the_first_failure_and_count_it_once(self):
        summary = self.group([Done(), Done("failed", "hatch"), Done("failed", "seeds")], [Done()], [Done()])
        self.assert_sections(summary, (2, 1, 0, 0, 0))
        self.assertEqual(summary["failure_details"], {KEYS[0]: "hatch"})

    def test_middle_timeout_keeps_next_task_unprocessed(self):
        summary = self.group([Done()], [Done("failed", "navigation")], [Done("pending")])
        self.assert_sections(summary, (1, 1, 0, 0, 1))
        self.assertEqual(summary["failed"], [KEYS[1]])
        self.assertEqual(summary["pending"], [KEYS[2]])

    def test_skipped_dependencies_do_not_mark_a_partial_claim_as_complete(self):
        summary = self.group([Done()], [Done("failed")], [Done(), Done(), Done("skipped"), Done("skipped")])
        self.assert_sections(summary, (1, 1, 0, 1, 0))
        self.assertEqual(summary["skipped"], [KEYS[2]])
        self.assertEqual(summary["status"], "部分失败")

    def test_framework_control_signals_are_not_failures(self):
        summary = self.group([Done()], [Done("aborted")], [Done("pending")], interrupted=True)
        lines = self.assert_sections(summary, (1, 0, 1, 0, 1))
        self.assertEqual(summary["aborted"], [KEYS[1]])
        self.assertEqual(summary["status"], "已中止")
        self.assertEqual(summary["failure_details"], {})
        self.assertEqual(lines[lines.index("已中止任务:") + 1], f"  {KEYS[1]}")

    def test_false_is_counted_and_execution_continues(self):
        summary = self.group([Done()], [Done("failed")], [Done()])
        self.assert_sections(summary, (2, 1, 0, 0, 0))
        self.assertEqual(summary["failure_details"], {KEYS[1]: "任务返回 False"})

    def test_report_write_failure_does_not_change_action_results_or_open_a_window(self):
        summary = self.group([Done("failed")], [Done()], [Done()])
        self.task.config["自动打开汇总文件"] = True
        with (
            patch("src.tasks.onetime.daily_task.create_task_summary_report", side_effect=OSError("disk full")) as save,
            patch("src.tasks.onetime.daily_task.open_local_path_with_default_app") as opened,
        ):
            self.task.write_summary(summary)
        save.assert_called_once()
        self.assertIs(save.call_args.args[2], summary)
        opened.assert_not_called()
        self.log_info.assert_called_once()
        self.assertIn("disk full", self.log_info.call_args.args[0])
        self.assert_sections(summary, (2, 1, 0, 0, 0))

    def test_repeated_account_reports_do_not_merge_failures_or_interrupted_sections(self):
        failed = self.group([Done()], [Done("failed", "first error")], [Done()], account="same-account")
        stopped = self.group([Done()], [Done("aborted")], [Done("pending")], interrupted=True, account="same-account")
        first_lines = self.assert_sections(failed, (2, 1, 0, 0, 0))
        lines = self.assert_sections(stopped, (1, 0, 1, 0, 1))
        self.assertEqual(failed["failed"], [KEYS[1]])
        self.assertEqual(stopped["aborted"], [KEYS[1]])
        self.assertEqual(stopped["failed"], [])
        self.assertEqual(stopped["failure_details"], {})
        self.assertEqual(stopped["current_task"], KEYS[1])
        self.assertIn("first error", "\n".join(first_lines))
        self.assertNotIn("first error", "\n".join(lines))
        self.assertIn("账号: same-account", lines)

    def test_interruption_keeps_an_earlier_failure_in_the_same_section(self):
        summary = self.group([Done("failed", "first"), Done("aborted")], interrupted=True)
        self.assert_sections(summary, (0, 1, 0, 2, 0))
        self.assertEqual(summary["current_task"], KEYS[0])
        self.assertEqual(summary["failure_details"], {KEYS[0]: "first"})
        self.assertEqual(summary["status"], "已中止")

    def test_interrupted_group_before_first_step_keeps_all_tasks_pending(self):
        summary = self.group(*[[Done("pending")]] * 3, account="account-a", interrupted=True)
        lines = self.assert_sections(summary, (0, 0, 0, 0, 3))
        self.assertEqual(summary["account_id"], "account-a")
        self.assertEqual(summary["pending"], list(KEYS))
        self.assertEqual(summary["status"], "已中止")
        self.assertEqual(summary["current_task"], "")
        self.assertEqual(summary["failure_details"], {})
        self.assertNotIn("✅ 所有任务执行成功！", lines)

    def test_report_setting_false_does_not_create_report(self):
        self.task.config["生成汇总文件"] = False
        with patch("src.tasks.onetime.daily_task.create_task_summary_report") as create_report:
            self.task.write_summary(self.group([Done()]))
            create_report.assert_not_called()


if __name__ == "__main__":
    unittest.main()
