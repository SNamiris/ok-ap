import unittest
from pathlib import Path
from unittest.mock import Mock, call

import cv2
import numpy as np
import polib
from ok import WaitFailedException
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.data.lang import SUPPORTED_LOCALES, get_lang_accessor
from src.image import seed_shop as shop
from src.tasks.daily.daily_task_runner import DailyTaskRunner
from src.tasks.onetime.daily_task import DailyTask
from src.tasks.onetime.seed_shop_task import SEEDS, SeedShopTask

ROOT = Path(__file__).resolve().parents[1]
TOMATO, PIE = shop.SLOTS[4], shop.SLOTS[9]


def read_image(path):
    frame = cv2.imread(str(path))
    assert frame is not None, path
    return frame


def paste(frame, name, x, y):
    crop = read_image(ROOT / "tests/fixtures/seed_shop" / f"{name}.jpg")
    height, width = crop.shape[:2]
    frame[y : y + height, x : x + width] = crop
    return frame


class SeedShopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.features = FeatureSet(debug=False, coco_json="", **config["template_matching"])
        cls.empty = read_image(ROOT / "ok_templates/seed_shop_list.png")
        cls.batch = read_image(ROOT / "ok_templates/seed_shop_batch.png")
        cls.receipt = paste(np.zeros_like(cls.empty), "receipt", 880, 375)

    def setUp(self):
        executor = Mock(config=config, locale="en_US", pause_start=None, feature_set=self.features)
        executor.method.width, executor.method.height = 1920, 1080
        executor.device_manager.supported_ratio = 16 / 9
        self.task = t = SeedShopTask(executor, Mock())
        t.config = dict(t.default_config)
        t.tr = lambda message: message
        t.click = self.click = Mock(return_value=True)
        t.send_key = self.send_key = Mock()
        t.send_key_down = self.key_down = Mock()
        t.send_key_up = self.key_up = Mock()
        t.info_set = self.info = Mock()
        t.log_info = Mock()
        t.sleep = Mock()
        t.wait_ui_stable = Mock(return_value=True)
        t._wait_arrival_hud = self.arrival = Mock()
        t.is_loading_screen = Mock(side_effect=lambda frame: isinstance(frame, str) and frame == "loading")

    def frames(self, *frames):
        sequence = iter(frames)
        self.task.next_frame = lambda: next(sequence)

        def loop(time_out, raise_if_time_out=True):
            yield from sequence
            if raise_if_time_out:
                raise raise_if_time_out if isinstance(raise_if_time_out, Exception) else TimeoutError()

        self.task.loop = Mock(side_effect=loop)

    def test_registered_all_off_and_independent(self):
        t = self.task
        self.assertIn([SeedShopTask.__module__, SeedShopTask.__name__], config["onetime_tasks"])
        self.assertEqual(len(SEEDS), 12)
        self.assertFalse(t.should_ensure_main_on_start())
        t.run()
        self.send_key.assert_not_called()
        self.click.assert_not_called()
        t.config.update({"红茄种子": True, "派派种子": "False"})
        self.assertEqual(t._requested(), ["红茄种子"])
        self.assertTrue(t.should_ensure_main_on_start())

    def test_translated_options(self):
        daily = DailyTask(self.task.executor, Mock())
        for locale in SUPPORTED_LOCALES:
            catalog = polib.mofile(str(ROOT / "i18n" / locale / "LC_MESSAGES/ok.mo"))
            for key in (self.task.name, self.task.description, daily.config_description[self.task.name], *SEEDS):
                self.assertTrue(catalog.find(key).msgstr, (locale, key))

    def test_daily_purchase_is_opt_in_and_reuses_standalone_selection(self):
        seed_task = self.task
        seed_task.config["红茄种子"] = True
        seed_task.executor.onetime_tasks = [seed_task]
        seed_task.run = Mock()
        daily = DailyTask(seed_task.executor, Mock())
        daily.config = {"家园每日": False, "自动买种子": daily.default_config["自动买种子"]}
        daily.ensure_main = Mock()
        daily.log_info = Mock()
        daily.tr = lambda message: message

        plan = daily.build_task_plan()
        seed_item = plan[-1]
        self.assertEqual(seed_item[0], "自动买种子")
        runner = DailyTaskRunner(daily, plan)
        runner.execute_task(*seed_item)
        self.assertEqual(runner.task_status["skipped"], ["自动买种子"])
        seed_task.run.assert_not_called()
        daily.ensure_main.assert_not_called()

        daily.config["自动买种子"] = True
        self.assertFalse(daily.should_ensure_main_on_start())
        runner = DailyTaskRunner(daily, plan)
        runner.execute_task(*seed_item)
        daily.ensure_main.assert_called_once_with(time_out=90)
        seed_task.run.assert_called_once_with()
        self.assertEqual(seed_task._requested(), ["红茄种子"])
        self.assertEqual(runner.task_status["success"], ["自动买种子"])

    def test_enter_or_reenter_before_moving(self):
        t = self.task
        t.find_one = Mock(return_value=True)
        t._interact = Mock()
        for directions in (["enter_home"], ["leave_home", "enter_home"]):
            with self.subTest(directions=directions):
                self.send_key.reset_mock()
                self.arrival.reset_mock()
                t._map_text = Mock(side_effect=lambda frame, key, region: frame == key)
                self.frames(*(f for direction in directions for f in (direction, "old_hud", "loading")), "shop")
                t._open_shop()
                self.assertEqual(self.send_key.call_args_list, [call("h", down_time=0.09)] * len(directions))
                self.assertEqual(self.arrival.call_count, len(directions))

    def test_old_hud_after_confirmation_never_starts_movement(self):
        t = self.task
        t.find_one = Mock(return_value=True)
        t._map_text = Mock(return_value=True)
        self.frames("enter_home", "old_hud", "old_hud")
        with self.assertRaisesRegex(WaitFailedException, "加载画面"):
            t._open_shop()
        self.arrival.assert_not_called()
        self.key_down.assert_not_called()

    def test_unrelated_confirmation_is_never_clicked(self):
        self.task.find_one = Mock(return_value=True)
        self.task._map_text = Mock(return_value=False)
        self.frames(self.empty)
        with self.assertRaises(WaitFailedException):
            self.task._switch_home()
        self.click.assert_not_called()

    def test_home_prompts_can_differ_from_app_language(self):
        t = self.task
        t.lang = get_lang_accessor("en_US")
        t.find_one = Mock(return_value=True)
        t.ocr = Mock(side_effect=lambda *args, frame, match: [m for m in match if m.search(frame)])
        for enter, leave in (
            ("是否要进入家园", "是否要离开家园"),
            ("是否要進入家園", "是否要離開家園"),
            ("Enter your home?", "Leave your home?"),
            ("農園に入りますか", "農園を出ますか"),
            ("홈에 입장", "홈에서 나가기"),
            ("Entrar en tu hogar", "Salir de tu hogar"),
        ):
            self.frames(leave, "loading", enter, "loading")
            self.assertFalse(t._switch_home())
            self.assertTrue(t._switch_home(entering_only=True))

    def test_missing_interaction_releases_both_keys(self):
        t = self.task
        t._switch_home = Mock(return_value=True)
        self.frames(self.empty)
        with self.assertRaises(WaitFailedException):
            t._open_shop()
        self.assertEqual(self.key_down.call_args_list, [call("w"), call("d")])
        self.assertEqual(self.key_up.call_args_list, [call("d"), call("w")])
        self.send_key.assert_not_called()

    def test_all_icons_and_selection_at_both_sizes(self):
        for width, height in ((1920, 1080), (2560, 1440)):
            self.task.executor.method.width, self.task.executor.method.height = width, height
            frame = cv2.resize(self.batch, (width, height))
            self.assertTrue(self.task._shop_visible(frame))
            self.assertIs(shop.batch_enabled(frame), True)
            self.assertEqual(self.task._selected(frame), {TOMATO, PIE})
            self.assertTrue(self.task._buy_button(frame))
            for name, expected in zip(SEEDS, shop.SLOTS, strict=True):
                self.assertEqual([s for s in shop.SLOTS if self.task._matches_seed(frame, s, name)], [expected])

    def test_reordered_sold_out_and_batch_switch(self):
        off = paste(self.empty.copy(), "reordered", 90, 250)
        self.assertIs(shop.batch_enabled(off), False)
        self.assertTrue(self.task._matches_seed(off, TOMATO, "糖心包菜种子"))
        self.assertFalse(self.task._matches_seed(off, TOMATO, "红茄种子"))
        # 免费金麦即使显示正常图标，也没有每日限购条。
        free = shop.SLOTS[10]
        off[780:862, 458:616] = self.empty[311:393, 100:258]
        self.assertFalse(self.task._matches_seed(off, free, "金麦种子"))
        self.frames(off, off, self.empty, self.empty)
        self.task._prepare_batch()
        self.click.assert_called_once()
        self.assertEqual(self.click.call_args.args[0].center(), (666, 1002))

    def test_refuse_existing_cart(self):
        self.frames(self.batch)
        with self.assertRaises(WaitFailedException):
            self.task._prepare_batch()
        self.click.assert_not_called()

    def test_wait_for_cards_even_if_title_and_switch_are_ready(self):
        opening = self.empty.copy()
        opening[250:950, 90:810] = 220
        unknown = self.empty.copy()
        unknown[345:397, 160:245] = 0
        self.frames(opening, unknown, unknown, self.empty, self.empty)
        self.assertEqual(self.task._prepare_batch(), dict(zip(SEEDS, shop.SLOTS, strict=True)))
        self.click.assert_not_called()

    def test_batch_replay_one_payment_and_receipt(self):
        t = self.task
        t.config.update({"红茄种子": True, "派派种子": True})
        t._open_shop = Mock()
        # 从实拍双选画面还原单选的左侧卡片，使用实拍未达上限的加号检查等待逻辑。
        first = self.batch.copy()
        first[715:950, 260:450] = self.empty[715:950, 260:450]
        one = paste(first.copy(), "quantity_one", 1640, 880)
        self.assertFalse(shop.at_maximum(one))
        self.frames(
            self.empty,
            self.empty,
            self.empty,
            one,
            one,
            first,
            first,
            self.batch,
            self.batch,
            self.batch,
            self.batch,
            self.receipt,
            self.receipt,
            self.empty,
        )
        t.run()
        clicks = [c.args[0].center() for c in self.click.call_args_list]
        self.assertEqual(clicks[1:5:2], [(1728, 916), (1728, 916)])
        self.assertEqual(clicks.count((1661, 1006)), 1)
        self.info.assert_called_once_with("已购买种子", "红茄种子, 派派种子")
        self.send_key.assert_called_once_with("esc")

    def test_only_unavailable_seeds_leave_without_payment(self):
        t = self.task
        t.config["红茄种子"] = True
        t._open_shop = Mock()
        reordered = paste(self.empty.copy(), "reordered", 90, 250)
        reordered[980:1020] = self.empty[980:1020]
        self.frames(reordered, reordered, reordered)
        t.run()
        self.click.assert_not_called()
        self.info.assert_called_once_with("未找到可购买的种子", "红茄种子")
        self.send_key.assert_called_once_with("esc")

    def test_ignored_card_click_retries_but_active_plus_blocks_checkout(self):
        t = self.task
        first = self.batch.copy()
        first[715:950, 260:450] = self.empty[715:950, 260:450]
        one = paste(first, "quantity_one", 1640, 880)
        t.active_time = Mock(side_effect=range(0, 20, 2))
        self.frames(self.empty, one, one)
        cart = {}
        with self.assertRaises(WaitFailedException):
            t._add_seed(self.empty, TOMATO, "红茄种子", cart)
        self.assertFalse(cart)
        clicks = [c.args[0].center() for c in self.click.call_args_list]
        self.assertEqual(clicks[0], clicks[1])
        self.assertNotIn((1661, 1006), clicks)

    def cart(self):
        return {s: (name, shop.quantity_mark(self.batch, s)) for s, name in ((TOMATO, "红茄种子"), (PIE, "派派种子"))}

    def test_changed_quantity_or_extra_selection_blocks_payment(self):
        changed = self.batch.copy()
        changed[502:531, 212:250] = 0
        extra = self.batch.copy()
        extra[255:303, 93:140] = self.batch[490:538, 93:140]
        for frame in (changed, extra, self.empty):
            self.frames(frame)
            with self.assertRaises(WaitFailedException):
                self.task._checkout(self.cart())
        self.click.assert_not_called()

    def test_missing_receipt_never_retries_or_reports_success(self):
        self.frames(self.batch, self.batch, self.empty)
        with self.assertRaisesRegex(WaitFailedException, "未确认到账"):
            self.task._checkout(self.cart())
        self.click.assert_called_once()
        self.info.assert_not_called()
