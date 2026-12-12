"""在同一模拟家园页面上跑完整的日常编排，保留各生产任务的真实排产逻辑。"""

import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

import polib
from ok import Box, FinishedException, TaskDisabledException

from src.data.feature_list import FeatureList
from src.data.page import page_home, page_home_building, page_main
from src.tasks.onetime.daily_task import DailyTask
from src.tasks.onetime.home_daily_task import HomeDailyTask
from src.tasks.onetime.home_hatch_task import HomeHatchTask
from src.tasks.onetime.home_kitchen_task import HomeKitchenTask
from src.tasks.onetime.home_mill_task import PRODUCTS, HomeMillTask
from src.tasks.onetime.home_production_task import Slot
from src.tasks.onetime.home_workshop_task import HomeWorkshopTask
from src.tasks.onetime.seed_shop_task import SeedShopTask

PRODUCTION = ("磨坊生产", "商品生产", "料理生产")
FULL = (Slot.BUSY,) * 4
ONE_FREE = (*FULL[:3], Slot.IDLE)
WOOD = FeatureList.goods_softwood_plank
JUICE = FeatureList.food_tomato_juice


class _Config(dict):
    """和运行配置一样，允许账号层绑定实例的 get 方法。"""


class DailyProductionTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.page = page_main
        self.executor = Mock(onetime_tasks=[])
        self.daily = self.task(DailyTask)
        self.daily.config["生成汇总文件"] = False
        self.home = self.task(HomeDailyTask)
        self.home.claim = Mock(side_effect=self.harvest)
        self.home.add_seeds = Mock(side_effect=lambda: self.events.append("seeds"))
        self.hatch = self.building(HomeHatchTask)
        self.hatch.process_building = Mock(side_effect=lambda: self.events.append(("hatch", self.hatch._start_eggs)))
        self.mill = self.building(HomeMillTask)
        self.mill.config.update({"循环执行": True, "循环间隔(秒)": 900, "先执行家园每日收菜": True})
        self.mill._claim_home_daily = Mock(side_effect=AssertionError("duplicate harvest"))
        self.mill._wait_next_round = Mock(side_effect=AssertionError("daily must not wait"))
        self.mill._collect = Mock(return_value=ONE_FREE)
        self.mill.produce_recipe = Mock(return_value=0)
        self.shop = self.building(HomeWorkshopTask)
        self.shop.config["商品队列"] = [WOOD.value]
        self.kitchen = self.building(HomeKitchenTask)
        self.kitchen.config["料理队列"] = [JUICE.value + ":low"]
        for task in self.shop, self.kitchen:
            task._collect = Mock(return_value=ONE_FREE)
            task._select_recipe = Mock(return_value=True)
            task._produce_batch = Mock(return_value=0)
        self.seed = self.task(SeedShopTask)
        self.seed.run = Mock(side_effect=lambda: self.events.append("shop"))

    def task(self, cls):
        task = cls(self.executor, Mock())
        self.executor.onetime_tasks.append(task)
        task.config = _Config(task.default_config)
        task.tr = str
        task.info_set = Mock()
        task.log_info = Mock()
        task.log_warning = Mock()
        task.screenshot = Mock()
        task.ui_ensure = Mock(side_effect=self.navigate)
        task.ensure_main = Mock(side_effect=lambda **kw: self.navigate(page_main))
        return task

    def building(self, cls):
        task = self.task(cls)
        task._find_row_buildings = Mock(return_value={(0, 0): Box(300, 250, 80, 80)})
        task._scroll_to_next_row_at_end = Mock(return_value=True)
        task.scroll_relative = Mock()
        task.wait_until = Mock(side_effect=lambda *a, **kw: self.events.append(task.name))
        task.wait_click_feature = Mock(side_effect=AssertionError("unexpected extra building entry"))
        task.send_key = Mock()
        return task

    def navigate(self, page):
        if self.page is not page:
            self.events.append(page)
            self.page = page
        return True

    def harvest(self):
        self.assertIs(self.page, page_main)
        self.navigate(page_home)
        self.events.append("harvest")

    def run_daily(self, *enabled):
        self.daily.config.update({key: key in enabled for key, _ in self.daily.build_task_plan()})
        self.daily.run()
        return self.daily.daily_runner.final_summary["per_round"][0]

    def test_switches_default_off_with_translations(self):
        self.assertTrue(self.daily.support_multi_account)
        self.assertEqual([key for key, _ in self.daily.build_task_plan()][1:4], list(PRODUCTION))
        i18n = Path(__file__).resolve().parents[1] / "i18n"
        for key in PRODUCTION:
            self.assertIs(self.daily.default_config[key], False)
            for path in i18n.glob("*/LC_MESSAGES/ok.mo"):
                catalog = polib.mofile(str(path))
                self.assertTrue(catalog.find(self.daily.config_description[key]).msgstr)
        self.run_daily("自动买种子")
        self.assertEqual(self.events, ["shop"])

    def test_harvest_hatch_and_all_production_share_one_visit(self):
        self.home.config.update({"自动添加种子": True, "孵蛋": True})
        status = self.run_daily("家园每日", *PRODUCTION, "自动买种子")
        self.assertEqual(
            self.events,
            [
                page_home,
                "harvest",
                "seeds",
                page_home_building,
                "自动孵化",
                ("hatch", True),
                *PRODUCTION,
                page_main,
                "shop",
            ],
        )
        self.assertEqual(status["success"], ["家园每日", *PRODUCTION, "自动买种子"])
        self.assertEqual(self.daily.ensure_main.call_count, 2)
        self.home.claim.assert_called_once()
        self.assertFalse(self.hatch._start_eggs)
        self.mill._collect.assert_called_once()
        self.mill.produce_recipe.assert_called_once_with(PRODUCTS[0][1], 1)
        self.assertTrue(self.mill.config["循环执行"])
        self.assertFalse(self.mill._single_pass)
        self.shop._select_recipe.assert_called_once_with(WOOD)
        self.kitchen._select_recipe.assert_called_once_with(JUICE)
        self.assertFalse(self.kitchen._produce_batch.call_args.args[0].prefer_high)
        self.shop.scroll_relative.assert_not_called()
        self.kitchen.scroll_relative.assert_not_called()

    def test_production_only_harvests_once_without_seeds_or_hatching(self):
        self.home.config["自动添加种子"] = True
        status = self.run_daily("商品生产", "料理生产")
        self.assertEqual(self.events, [page_home, "harvest", page_home_building, "商品生产", "料理生产", page_main])
        self.assertIn("家园每日", status["skipped"])
        self.assertIn("磨坊生产", status["skipped"])
        self.daily.ui_ensure.assert_called_once_with(page_main)
        self.home.add_seeds.assert_not_called()
        self.hatch.process_building.assert_not_called()
        self.mill._collect.assert_not_called()

    def test_full_slots_and_missing_materials_do_not_block_later_tasks(self):
        self.mill._collect.return_value = FULL
        self.shop._collect.return_value = FULL
        self.kitchen._produce_batch.return_value = None
        status = self.run_daily(*PRODUCTION, "自动买种子")
        self.assertEqual(status["success"], [*PRODUCTION, "自动买种子"])
        self.mill.produce_recipe.assert_not_called()
        self.shop._select_recipe.assert_not_called()
        self.kitchen._produce_batch.assert_called_once()
        self.seed.run.assert_called_once()

    def test_scrolled_list_is_rewound_when_next_building_is_above(self):
        self.kitchen._find_row_buildings.side_effect = [{}, {(0, 0): Box(140, 160, 100, 50)}]
        self.run_daily("商品生产", "料理生产")
        self.kitchen.scroll_relative.assert_called_once()
        self.assertGreater(self.kitchen.scroll_relative.call_args.args[2], 0)
        self.kitchen._select_recipe.assert_called_once_with(JUICE)
        self.assertEqual(self.events.count(page_home_building), 1)

    def test_bad_queue_and_missing_building_are_separate_failures(self):
        self.mill._find_row_buildings.return_value = {}
        self.shop.config["商品队列"] = []
        status = self.run_daily(*PRODUCTION, "自动买种子")
        self.assertEqual(status["failed"], ["磨坊生产", "商品生产"])
        self.assertEqual(status["success"], ["料理生产", "自动买种子"])
        details = self.daily.daily_runner.final_summary["failure_details"][""]
        self.assertIn("未在建筑管理中找到磨坊", details["磨坊生产"])
        self.assertIn("请先添加商品", details["商品生产"])
        self.shop._find_row_buildings.assert_not_called()
        self.assertEqual(self.events[-2:], [page_main, "shop"])

    def test_stopping_in_the_mill_clears_single_pass_without_further_input(self):
        for signal in (TaskDisabledException, FinishedException):
            with self.subTest(signal=signal):
                self.page = page_main
                self.mill._collect.side_effect = signal()
                with self.assertRaises(signal):
                    self.run_daily(*PRODUCTION)
                self.assertFalse(self.mill._single_pass)
                self.assertIsNone(self.mill._account_override_provider)
                self.mill.send_key.assert_not_called()
                self.daily.ui_ensure.assert_not_called()
                self.shop._find_row_buildings.assert_not_called()

    def test_account_switches_and_recipe_queues_are_resolved_per_round(self):
        daily = self.daily
        daily.config.update({"多账户模式": True, "多账户独立配置": True})
        daily.get_account_list = Mock(
            return_value=[
                {"account_id": "a", "username": "first"},
                {"account_id": "b", "username": "second"},
            ]
        )
        daily.login_flow = Mock()
        first = {"DailyTask": {"商品生产": True}, "HomeWorkshopTask": {"商品队列": ["goods_stained_glass"]}}
        second = {
            "DailyTask": {"料理生产": True, "磨坊生产": True},
            "HomeKitchenTask": {"料理队列": ["food_warm_stew:high"]},
            "HomeMillTask": {"生产·盐": False},
        }

        def overrides(account_id, task_name, **kw):
            return (first if account_id == "a" else second).get(task_name, {})

        with patch("src.core.account_override_mixin.get_account_task_overrides", side_effect=overrides):
            daily.running = True
            self.run_daily()
        rounds = daily.daily_runner.final_summary["per_round"]
        self.assertEqual([r["success"] for r in rounds], [["商品生产"], ["磨坊生产", "料理生产"]])
        self.assertEqual(self.home.claim.call_count, 2)
        self.assertEqual(self.daily.ui_ensure.call_args_list, [call(page_main), call(page_main)])
        self.shop._select_recipe.assert_called_once_with(FeatureList.goods_stained_glass)
        self.mill.produce_recipe.assert_called_once_with(PRODUCTS[1][1], 1)
        self.kitchen._select_recipe.assert_called_once_with(FeatureList.food_warm_stew)
        self.assertTrue(self.kitchen._produce_batch.call_args.args[0].prefer_high)
        self.assertEqual(self.shop.config["商品队列"], [WOOD.value])
        self.assertEqual(self.kitchen.config["料理队列"], [JUICE.value + ":low"])
        self.assertIsNone(self.shop._account_override_provider)
