import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

import cv2
import numpy as np
import polib
from ok import TaskDisabledException, WaitFailedException
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.data.lang import SUPPORTED_LOCALES, get_lang_accessor
from src.image import seed_shop as shop
from src.super_queue.model import Member, Plan
from src.tasks.onetime.daily_task import DailyTask
from src.tasks.onetime.seed_shop_task import SEEDS, SeedShopTask
from src.tasks.queue_members import ReviewRequired
from tests.test_daily_queue_adapter import DailyQueueFixture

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


class DailySeedEntryTests(DailyQueueFixture):
    def test_unconfirmed_payment_cannot_start_another_member_or_replay_the_purchase(self):
        order = Member("daily_step", "seed", retries=2, retry_interval=0)
        self.host._load(Plan((order, Member("daily_step", "mail")), repeat=False, production=False))
        self.host.loop = Mock(return_value=range(6))
        cart = {TOMATO: ("红茄种子", None)}
        self.seed.run = Mock(side_effect=lambda: self.seed._checkout(cart))
        self.seed.loop = Mock(return_value=("cart", "empty", "cart"))
        self.seed._cart_matches = lambda frame, _: frame == "cart"
        self.seed._buy_button = Mock(return_value="buy")
        self.seed._ui_page_appear_in_frame = Mock(return_value=False)
        self.seed.click = Mock()
        with patch.object(shop, "at_maximum", return_value=True), self.assertRaisesRegex(ReviewRequired, "未确认到账"):
            self.host._dispatch()
        self.seed.run.assert_called_once()
        self.seed.click.assert_called_once_with("buy")
        self.claims.claim_mail.assert_not_called()
        self.assertIn("未确认到账", self.host.environment.review)

    def test_daily_purchase_is_opt_in_and_reuses_standalone_selection(self):
        daily = self.daily
        seed_task = self.seed
        self.host.loop = Mock(return_value=range(6))
        self.garden.config["自动孵化"] = False
        seed_task.config["红茄种子"] = True
        seen = []
        seed_task.run = Mock(side_effect=lambda: seen.append(seed_task._requested()))

        daily.run()
        self.report.assert_called_once()
        self.assertIn("自动买种子", self.report.call_args.args[2]["skipped"])
        seed_task.run.assert_not_called()
        seed_task.ensure_main.assert_not_called()

        daily.config["自动买种子"] = True
        self.assertFalse(daily.should_ensure_main_on_start())
        daily.run()
        seed_task.ensure_main.assert_called_once_with(time_out=90)
        seed_task.run.assert_called_once_with()
        self.assertEqual(seen, [["红茄种子"]])
        self.assertEqual(seed_task._requested(), ["红茄种子"])
        self.assertEqual(self.report.call_count, 2)
        self.assertEqual(self.report.call_args.args[2]["success"], ["家园每日", "自动买种子"])


class SeedShopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.features = FeatureSet(debug=False, coco_json="", **config["template_matching"])
        cls.prompt = read_image(ROOT / "ok_templates/seed_shop_interact.png")
        cls.walking = cls.prompt.copy()
        cls.walking[540:600, 1140:1200] = 0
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
        t._arrival_hud = self.arrival = Mock()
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

    def test_enter_or_reenter_before_moving(self):
        t = self.task
        t.find_one = Mock(side_effect=lambda *a, frame, **kw: frame != "hud")
        t._map_hud = Mock(side_effect=lambda frame: frame == "hud")
        t._interact = Mock()
        for directions in (["enter_home"], ["leave_home", "enter_home"]):
            with self.subTest(directions=directions):
                self.send_key.reset_mock()
                self.arrival.reset_mock()
                t._map_text = Mock(side_effect=lambda frame, key, region: frame == key)
                self.frames(*(f for direction in directions for f in ("hud", direction, "old_hud", "loading")), "shop")
                t._open_shop()
                self.assertEqual(self.send_key.call_args_list, [call("h", down_time=0.09)] * len(directions))
                self.assertEqual(self.arrival.call_count, len(directions))

    def test_lost_h_and_prompt_confirmation_both_retry_until_loading(self):
        t = self.task
        t.find_one = Mock(side_effect=lambda *a, frame, **kw: frame == "prompt")
        t._map_hud = Mock(side_effect=lambda frame: frame == "hud")
        t._map_text = Mock(side_effect=lambda _, key, __: key == "enter_home")
        self.walk_frames("hud", "hud", None, "hud", "prompt", "prompt", "prompt", "hud", "loading")
        self.assertTrue(t._switch_home())
        self.assertEqual(self.send_key.call_args_list, [call("h", down_time=0.09)] * 2)
        self.assertEqual(self.click.call_count, 2)
        self.arrival.assert_called_once_with()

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

    def walk_frames(self, *frames):
        """每次取帧推进半秒，用实际的 loop 覆盖移动和停步后的两个时限。"""
        stream = iter(frames)
        self.now = 0.0

        def next_frame():
            self.now += 0.5
            return next(stream, self.walking)

        self.task.active_time = lambda: self.now
        self.task.next_frame = next_frame

    def test_prompt_after_stutter_is_used_without_walking_past_shop(self):
        t = self.task
        t._switch_home = Mock(return_value=True)
        self.walk_frames(self.walking, None, self.walking, self.walking, None, self.walking, self.prompt, self.empty)
        events = []
        self.key_up.side_effect = lambda key: events.append((self.now, key))
        self.send_key.side_effect = lambda key, **kwargs: events.append((self.now, key))
        t._open_shop()
        t._switch_home.assert_called_once_with()
        self.assertEqual(events, [(2, "d"), (2, "w"), (3.5, "f")])

    def test_missing_prompt_restarts_from_spawn_and_rechecks_before_pressing_f(self):
        t = self.task
        t._switch_home = Mock(side_effect=[True, False, True])
        self.walk_frames(*([self.walking] * 10), self.prompt, self.walking, self.prompt, self.empty)
        t._open_shop()
        self.assertEqual(t._switch_home.call_args_list, [call(), call(), call(entering_only=True)])
        # The second arrival already shows the prompt. Do not walk past the shop.
        self.assertEqual(self.key_down.call_args_list, [call("w"), call("d")])
        self.assertEqual(self.key_up.call_args_list, [call("d"), call("w")])
        self.send_key.assert_called_once_with("f", down_time=0.09)

    def test_partial_direction_chord_releases_before_retry_on_field(self):
        self.key_down.side_effect = [True, False, True, True]
        self.walk_frames(self.walking, self.walking, self.prompt)
        self.task._walk_to_shop()
        self.assertEqual(self.key_down.call_args_list, [call("w"), call("d")] * 2)
        self.assertEqual(self.key_up.call_args_list, [call("w"), call("d"), call("w")])

    def test_missing_interaction_releases_both_keys_and_limits_retries(self):
        t = self.task
        t._switch_home = Mock(side_effect=[True, False, True, False, True])
        self.walk_frames()
        with self.assertRaisesRegex(WaitFailedException, "未找到栗栗花小铺"):
            t._open_shop()
        self.assertEqual(self.key_down.call_args_list, [call("w"), call("d")] * 3)
        self.assertEqual(self.key_up.call_args_list, [call("d"), call("w")] * 3)
        self.send_key.assert_not_called()

    def test_no_reentry_after_pressing_f_or_losing_hud(self):
        for frames, error, expected_keys in [
            ([self.prompt, self.prompt], "未能打开小铺", [call("f", down_time=0.09)]),
            ([None] * 25, "未找到栗栗花小铺", []),
            ([np.zeros_like(self.walking)] * 25, "未找到栗栗花小铺", []),
        ]:
            with self.subTest(error=error, missing_frames=frames[0] is None):
                self.send_key.reset_mock()
                self.task._switch_home = Mock(return_value=True)
                self.walk_frames(*frames)
                with self.assertRaisesRegex(WaitFailedException, error):
                    self.task._open_shop()
                self.task._switch_home.assert_called_once_with()
                self.assertEqual(self.send_key.call_args_list, expected_keys)

    def test_stale_hud_during_loading_does_not_trigger_reentry(self):
        self.task._switch_home = Mock(return_value=True)
        self.task.is_loading_screen = Mock(side_effect=lambda frame: frame is self.walking)
        self.walk_frames(*([self.walking] * 11), self.prompt, self.empty)
        self.task._open_shop()
        self.task._switch_home.assert_called_once_with()
        self.send_key.assert_called_once_with("f", down_time=0.09)

    def test_capture_error_releases_keys_without_reentering(self):
        self.task._switch_home = Mock(return_value=True)
        self.task.next_frame = Mock(side_effect=[self.walking, RuntimeError("capture failed")])
        with self.assertRaisesRegex(RuntimeError, "capture failed"):
            self.task._open_shop()
        self.assertEqual(self.key_up.call_args_list, [call("d"), call("w")])
        self.task._switch_home.assert_called_once_with()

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
            np.zeros_like(self.empty),
        )
        t._map_hud = Mock(return_value=True)
        t.run()
        clicks = [c.args[0].center() for c in self.click.call_args_list]
        self.assertEqual(clicks[1:5:2], [(1728, 916), (1728, 916)])
        self.assertEqual(clicks.count((1661, 1006)), 1)
        self.info.assert_called_once_with("已购买种子", "红茄种子, 派派种子")
        self.send_key.assert_called_once_with("esc", after_sleep=0.6)

    def test_only_unavailable_seeds_leave_without_payment(self):
        t = self.task
        t.config["红茄种子"] = True
        t._open_shop = Mock()
        reordered = paste(self.empty.copy(), "reordered", 90, 250)
        reordered[980:1020] = self.empty[980:1020]
        self.frames(reordered, reordered, reordered, np.zeros_like(reordered))
        t._map_hud = Mock(return_value=True)
        t.run()
        self.click.assert_not_called()
        self.info.assert_called_once_with("未找到可购买的种子", "红茄种子")
        self.send_key.assert_called_once_with("esc", after_sleep=0.6)

    def test_ignored_card_click_retries_but_active_plus_blocks_checkout(self):
        t = self.task
        first = self.batch.copy()
        first[715:950, 260:450] = self.empty[715:950, 260:450]
        one = paste(first, "quantity_one", 1640, 880)
        t.active_time = Mock(side_effect=range(0, 20, 2))
        self.frames(self.empty, self.empty, one, one)
        cart = {}
        with self.assertRaises(WaitFailedException):
            t._add_seed(TOMATO, "红茄种子", cart)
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

    def test_dropped_checkout_retries_until_receipt_without_replaying_an_old_cart(self):
        clicks = []
        clock = self.task.active_time = Mock()
        self.click.side_effect = lambda *_: clicks.append(clock())

        def frames():
            for now in (0, 0.1, 1.99, 2, 2.1, 3.99, 4):
                clock.return_value = now
                yield self.batch
            yield self.receipt
            yield self.batch

        self.task.loop = Mock(return_value=frames())
        self.task._checkout(self.cart())
        self.assertEqual(clicks, [0, 2, 4])
        self.info.assert_called_once()

    def test_missing_receipt_never_retries_or_reports_success_after_cart_changes(self):
        self.frames(self.batch, self.empty, self.batch)
        self.task.active_time = Mock(side_effect=range(0, 30, 3))
        with self.assertRaisesRegex(WaitFailedException, "未确认到账"):
            self.task._checkout(self.cart())
        self.click.assert_called_once()
        self.info.assert_not_called()

    def test_pending_checkout_stops_queue_even_when_click_reported_failure(self):
        ctx = vars(self.task)["queue_context"] = Mock(retry_allowed=True)
        self.click.return_value = False
        self.task.active_time = Mock(side_effect=range(0, 30, 3))
        self.frames(self.batch, self.empty, self.batch)
        with self.assertRaisesRegex(ReviewRequired, "未确认到账"):
            self.task._checkout(self.cart())
        self.click.assert_called_once()
        self.assertFalse(ctx.retry_allowed)
        ctx.host.environment.mark_review.assert_called_once()
        self.info.assert_not_called()

    def test_pre_checkout_cancellation_and_confirmed_payment_do_not_mark_review(self):
        ctx = vars(self.task)["queue_context"] = Mock(retry_allowed=True)
        self.frames(self.empty)
        with self.assertRaisesRegex(WaitFailedException, "已取消付款"):
            self.task._checkout(self.cart())
        self.assertTrue(ctx.retry_allowed)
        self.click.assert_not_called()
        ctx.host.environment.mark_review.assert_not_called()

        self.click.return_value = False
        self.frames(self.batch, None, self.receipt)
        self.task._checkout(self.cart())
        self.assertFalse(ctx.retry_allowed)
        self.click.assert_called_once()
        self.info.assert_called_once()
        ctx.host.environment.mark_review.assert_not_called()

    def test_cancellation_after_payment_is_not_swallowed_or_retried(self):
        ctx = vars(self.task)["queue_context"] = Mock(retry_allowed=True)
        self.click.side_effect = TaskDisabledException()
        self.frames(self.batch, self.batch)
        with self.assertRaises(TaskDisabledException):
            self.task._checkout(self.cart())
        self.assertFalse(ctx.retry_allowed)
        self.click.assert_called_once()
        ctx.host.environment.mark_review.assert_called_once()
        self.info.assert_not_called()
