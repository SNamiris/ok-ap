"""Exercise the desktop registration list without starting a window, game or MCP server."""

import unittest
from contextlib import chdir
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import RLock
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ok.core.mcp_runner import McpTaskRunner
from ok.task.TaskExecutor import TaskExecutor

import main
from cloud.launcher import WindowChoiceApp
from cloud.window_route import SuperQueueTask as DeviceHost
from src.tasks.onetime.daily_task import DailyTask
from src.tasks.onetime.home_hatch_task import HomeHatchTask
from src.tasks.onetime.run_route_task import RunRouteTask
from src.tasks.onetime.super_queue_task import SuperQueueTask


class QueueEntryCompatibility(unittest.TestCase):
    def test_desktop_cli_and_mcp_resolve_old_route_entry_and_the_single_device_host(self):
        self.enterContext(chdir(self.enterContext(TemporaryDirectory())))
        with (
            patch("pyappify.is_package_install", return_value=False),
            patch("pyappify.pyappify_version", "test"),
            patch.object(main, "WindowChoiceApp") as launch,
        ):
            main.main()
        specs = launch.call_args.args[0]["onetime_tasks"]
        executor = object.__new__(TaskExecutor)
        executor.debug = False
        executor.scene = Mock()
        executor.onetime_tasks = []
        executor.trigger_tasks = []
        executor.lock = RLock()
        app = object.__new__(WindowChoiceApp)
        app.task_executor = executor
        for module, name in specs:
            cls = getattr(import_module(module), name)
            executor.onetime_tasks.append(cls(executor, SimpleNamespace(tr=str)))

        # The normal desktop entry (including -t) substitutes the device dispatcher.
        # MCP requires the exact module ID and cannot use the CLI's class-name fallback.
        runner = McpTaskRunner(
            executor, app, Mock(), artifact_directory=Path("test-mcp"), task_manager=SimpleNamespace(task_map={})
        )
        ids = [item["task_id"] for item in runner.list_tasks()]
        # The CLI indexes hidden test entries too. A screenshot shortcut must never start incubation.
        old_ids = (
            "src.tasks.onetime.daily_task.DailyTask",
            "src.tasks.onetime.home_daily_task.HomeDailyTask",
            "src.tasks.onetime.home_hatch_task.HomeHatchTask",
            "src.tasks.onetime.commission_daily_task.CommissionDailyTask",
            "src.tasks.onetime.claim_daily_task.ClaimDailyTask",
            "src.tasks.onetime.home_order_task.HomeOrderTask",
            "src.tasks.onetime.home_production_queue_task.HomeProductionQueueTask",
            "src.tasks.onetime.seed_shop_task.SeedShopTask",
            "cloud.window_route.RunRouteTask",
            "src.tasks.onetime.run_patrol_task.RunPatrolTask",
            "src.tasks.test.test_screenshot_task.TestScreenshotTask",
            "src.tasks.test.test_interaction_task.TestInteractionTask",
            "src.tasks.test.test_treasure_band_task.TestTreasureBandTask",
            "src.tasks.test.test_ui_navigate_task.TestUINavigateTask",
            "src.tasks.test.test_teleport_task.TestTeleportTask",
        )
        for number, task_id in enumerate(old_ids, 1):
            self.assertEqual(ids.count(task_id), 1)
            entry = runner._get_task(task_id)
            self.assertIs(app.get_onetime_task(number), entry)
            self.assertIs(app.get_onetime_task(task_id), entry)
        route = runner._get_task("cloud.window_route.RunRouteTask")
        self.assertIs(app.get_onetime_task("src.tasks.onetime.run_route_task.RunRouteTask"), route)
        self.assertIs(executor.get_task_by_class(RunRouteTask), route)
        host = runner._get_task("cloud.window_route.SuperQueueTask")
        self.assertIsInstance(host, DeviceHost)
        self.assertIs(route.get_task_by_class(SuperQueueTask), host)
        self.assertEqual(sum(isinstance(task, SuperQueueTask) for task in executor.onetime_tasks), 1)
        daily = app.get_onetime_task(1)
        self.assertIsInstance(daily, DailyTask)
        executor.current_task = daily
        with patch.object(host, "run_preset") as submit:
            daily.run()
        submit.assert_called_once()
        self.assertEqual(submit.call_args.kwargs, {"owner": daily})
        plan = submit.call_args.args[0]
        self.assertFalse(plan.repeat or plan.production)
        (member,) = plan.members
        self.assertEqual((member.kind, member.target, member.options), ("task", old_ids[0], {}))
        hatch = app.get_onetime_task(3)
        self.assertIsInstance(hatch, HomeHatchTask)
        self.assertTrue(hatch.visible)
        old = app.get_onetime_task(16)
        self.assertFalse(old.visible)
        self.assertIs(app.get_onetime_task(17), host)
        for entry, expected in (
            (hatch, {}),
            (old, {"孵化模式": "领取并补蛋", "选蛋策略": "按列表顺序"}),
        ):
            executor.current_task = entry
            with patch.object(host, "run_preset") as submit:
                entry.run()
            submit.assert_called_once()
            (step,) = submit.call_args.args[0].members
            self.assertEqual((step.kind, step.target), ("daily_step", "hatch"))
            self.assertEqual(step.options, {"settings": expected})
        executor.current_task = None
        route.config = {"路线队列": ["one", "two"], "循环运行": True}
        with patch.object(host, "run_preset") as run:
            route.run()
        run.assert_called_once()
        self.assertIs(run.call_args.kwargs["owner"], route)
        plan = run.call_args.args[0]
        self.assertTrue(plan.repeat)
        self.assertEqual([step.target for step in plan.members[0].children], ["one", "two"])
