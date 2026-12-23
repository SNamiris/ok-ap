"""源千代活动导航、方向选择和商店的离线画面回放。"""

import logging
import re
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, Mock, call, patch

import cv2
import numpy as np
from onnxocr.onnx_paddleocr import ONNXPaddleOcr

from src.config import config
from src.data.lang import get_lang_accessor
from src.image import chiyo as ui
from src.tasks.onetime.chiyo_task import ChiyoTask


def read(name):
    path = Path(__file__).parent / "fixtures" / "chiyo" / f"{name}.webp"
    image = cv2.imread(str(path))
    assert image is not None, path
    return image


def task_with_mocks(ocr=None, size=(800, 450)):
    executor = Mock(
        config=config, locale="ja_JP", pause_start=None, current_task=None, text_fix={}, ocr_po_translation=None
    )
    executor.method.width, executor.method.height = size
    executor.device_manager.supported_ratio = 16 / 9
    executor.blocked_by_pause.return_value = False
    executor.ocr_lib.return_value = ocr
    task = ChiyoTask(executor, Mock())
    task.click_relative = Mock()
    task.send_key = Mock()
    task.send_key_down = Mock()
    task.send_key_up = Mock()
    task.find_one = Mock(return_value=None)
    task.is_loading_screen = Mock(return_value=False)
    task._ui_page_appear_in_frame = Mock(return_value=False)
    if ocr is None:
        task.ocr = Mock(return_value=[])
    task.log_info = Mock()
    task.info_set = Mock()
    task._reset_shop()
    task.upgrade = None
    task.maxed_bonuses = set()
    task.ss_trial = False
    return task


class TestChiyoActions(unittest.TestCase):
    def test_manual_start_defers_shop_reset_to_the_queue_member(self):
        task = task_with_mocks()
        task.executor.current_task = task
        host = Mock()
        task.get_task_by_class = Mock(return_value=host)
        task._reset_shop = Mock()
        task.run()
        host.run_preset.assert_called_once_with(ANY, owner=task)
        (plan,) = host.run_preset.call_args.args
        self.assertFalse(plan.repeat)
        self.assertEqual(
            [(m.kind, m.target) for m in plan.members], [("task", "src.tasks.onetime.chiyo_task.ChiyoTask")]
        )
        task._reset_shop.assert_not_called()

    @patch("src.tasks.onetime.chiyo_task.Combat")
    def test_retries_only_while_the_source_is_visible_and_stops_on_unrecognized_frames(self, combat):
        task = task_with_mocks()
        task.queue_context = Mock()
        task.tr = lambda message: message
        self.menu = read("activity")
        self.main = np.full_like(self.menu, 38)
        task._ui_page_appear_in_frame = lambda page, frame=None: frame is self.main
        row = Mock()
        row.center.return_value = (125, 285)
        task._read = lambda frame, rect, key=None: [row] if frame is self.menu else []
        other = np.full_like(self.menu, 6)
        actions = []
        self.now = 0.0

        def frames():
            for now, frame in (
                (0, self.main),
                (0.1, self.main),
                (1.3, self.main),
                (2.6, self.main),
                (3.9, None),
                (4.0, other),
                (4.1, self.menu),
                (4.3, self.menu),
                (5.0, self.menu),
                (6.0, other),
                (31.0, other),
            ):
                self.now = now
                yield frame

        task.active_time = lambda: self.now
        task.next_frame = Mock(side_effect=frames())
        task.send_key = Mock(side_effect=lambda key: actions.append((self.now, key)))
        task.click_relative = lambda x, y: actions.append((self.now, (x, y)))
        with self.assertRaisesRegex(TimeoutError, "活动画面未能确认"):
            task.run()
        enter = (653 / 800, 350 / 450)
        self.assertEqual(actions, [(0, "f1"), (1.3, "f1"), (2.6, "f1"), (4.1, enter), (5.0, enter)])
        combat.return_value.combat_once.assert_not_called()
        self.assertEqual(task.queue_context.progress.call_count, 2)

    def test_japanese_formation_button_with_real_ocr(self):
        ocr = ONNXPaddleOcr(logger=logging.getLogger(__name__), use_angle_cls=False, use_npu=False, use_openvino=True)
        for size in ((800, 450), (1280, 720), (1920, 1080), (2560, 1440)):
            with self.subTest(size=size):
                task = task_with_mocks(ocr, size)
                task.lang = get_lang_accessor("zh_CN")
                task._progress_reset()
                task.fighting = task.opening = False
                task.in_event = True
                task.direction = task.focus = 2
                task.active_time = Mock(return_value=0.0)
                frame = cv2.resize(read("picked"), size)
                self.assertIsNone(task._step(frame))
                task.active_time.return_value = 1.1
                action, (x, y) = task._step(frame)
                self.assertEqual(action, "team")
                self.assertAlmostEqual(x, 526, delta=3)
                self.assertAlmostEqual(y, 88, delta=2)

    def test_directions_exclude_tutorial_and_find_only_the_selected_formation(self):
        task = task_with_mocks()
        task._progress_reset()
        task.fighting = task.opening = False
        task.in_event = True
        task.direction = task.focus = 2
        task._stable = Mock(return_value=True)
        task.lang = get_lang_accessor("ja_JP")
        # 国服难度开关位于旧的固定偏移处。切换方向时上一栏的编队文字可能仍在画面内。
        words = [("困难", (527, 88)), ("编队", (325, 109))]

        def recognize(*, match, **kwargs):
            return [
                SimpleNamespace(center=Mock(return_value=p))
                for text, p in words
                if any(re.search(m, text) for m in match)
            ]

        task.ocr.side_effect = recognize
        frame = read("picked")
        with patch.object(ui, "tutorial", return_value=(200, 175)) as tutorial:
            self.assertEqual(task._step(read("cn_directions")), ("direction", (529, 206)))
            self.assertIsNone(task._step(frame))
            words.append(("编队", (525, 111)))
            for _ in range(3):
                self.assertEqual(task._step(frame), ("team", (525, 111)))
            words.append(("編隊", (521, 115)))
            self.assertIsNone(task._step(frame))
            tutorial.assert_not_called()
        task.team_done = True
        self.assertEqual(task._step(frame), ("begin", (467, 376)))

    def test_movement_releases_keys_on_cancellation(self):
        task = task_with_mocks()
        task.sleep = Mock(side_effect=InterruptedError)
        with self.assertRaises(InterruptedError):
            task._advance("d")
        self.assertEqual(task.send_key_up.call_args_list, [call("w"), call("d")])

    def test_shop_retries_only_the_same_item(self):
        task = task_with_mocks()
        task.focus = 1
        frame = read("merchant")
        task._numbers = Mock(side_effect=[[30600], [1200], [1800]] * 3 + [[30500], [30600], [2000], [3000]])
        for _ in range(3):
            self.assertEqual(task._shop(frame, frame), ("buy", (712, 159)))
        # 已开始扣款，随后看见新等级，不能按旧状态续买。
        self.assertIsNone(task._shop(frame, frame))
        self.assertIsNone(task._shop(frame, frame))
        self.assertEqual(task.purchase, (2, (712, 159), 30600, 1200))
        self.assertTrue(task._price_matches(1425, (1500,)))
        self.assertTrue(task._price_matches(605, (750,)))
        self.assertFalse(task._price_matches(3400, (3200,)))

    @patch("src.tasks.onetime.chiyo_task.Combat")
    def test_shop_retries_swallowed_clicks_but_stops_at_first_sign_of_debit(self, _combat):
        task = task_with_mocks()
        task.queue_context = Mock(pending_review="")
        task.active_time = Mock(return_value=0.0)
        frame = read("merchant")

        def frames(**kwargs):
            task.focus = 1
            for t, cash in (
                (0.0, 30600),
                (1.0, 30600),
                (2.1, 30600),
                (4.2, 30600),
                (4.6, 30500),  # 冷却期内出现部分扣款。
                (6.4, 30600),
                (7.1, 30500),
                (30.0, 30500),
            ):
                task.active_time.return_value = t
                task._numbers = Mock(side_effect=[[cash], [1200], [1800]])
                yield frame

        task.loop = frames
        with self.assertRaises(TimeoutError):
            task.run()
        self.assertEqual(task.click_relative.call_args_list, [call(712 / 800, 159 / 450)] * 3)
        self.assertEqual(task.purchase, (2, (712, 159), 30600, 1200))
        self.assertFalse(task.shopped)
        self.assertTrue(task.queue_context.pending_review)

    @patch("src.tasks.onetime.chiyo_task.Combat")
    def test_payment_is_marked_before_click_and_only_a_first_rejection_is_safe(self, _combat):
        for replies, pending in (([False], False), ([True, False], True), ([InterruptedError()], True)):
            with self.subTest(replies=replies):
                task = task_with_mocks()
                task.queue_context = Mock(pending_review="")
                task.active_time = Mock(return_value=0.0)
                task.tr = str
                frame = read("merchant")

                def frames(**kwargs):
                    task.focus = 1
                    for i in range(len(replies)):
                        task.active_time.return_value = i * 2.1
                        task._numbers = Mock(side_effect=[[30600], [1200], [1800]])
                        yield frame
                    raise InterruptedError

                task.loop = frames
                task.click_relative.side_effect = replies
                with self.assertRaises(InterruptedError):
                    task.run()
                self.assertEqual(task.click_relative.call_count, len(replies))
                self.assertEqual(bool(task.queue_context.pending_review), pending)

    @patch("src.tasks.onetime.chiyo_task.Combat")
    def test_upgrade_and_pass_wait_for_exact_debit_after_source_changes(self, _combat):
        for name, receipt, price in (("bonus", "bonus", 50), ("pass", "hunt_map", 450)):
            with self.subTest(name=name):
                task = task_with_mocks()
                task.queue_context = Mock(pending_review="")
                task.active_time = Mock(return_value=0.0)
                task.tr = str
                source = read(name)

                def frames(**kwargs):
                    for t in (0, 1.2, 3.4):
                        task.active_time.return_value = t
                        task._numbers = Mock(side_effect=[[1000], [price]])
                        yield source
                    self.assertTrue(task.queue_context.pending_review)
                    task.active_time.return_value = 3.6
                    yield np.zeros_like(source)
                    task.active_time.return_value = 5.6
                    task._numbers = Mock(side_effect=[[1000], [price]])
                    yield source
                    for cash in (1001 - price, 1000 - price):
                        self.assertTrue(task.queue_context.pending_review)
                        task.active_time.return_value += 0.5
                        task._numbers = Mock(return_value=[cash])
                        yield read(receipt)

                task.loop = frames
                task.run()
                self.assertEqual(task.click_relative.call_count, 2)
                self.assertFalse(task.queue_context.pending_review)

    def test_shop_late_charm_debit_is_confirmed_only_on_original_tab(self):
        task = task_with_mocks()
        task._progress_reset()
        task.focus = 1
        task.active_time = Mock(return_value=0.0)
        charm = read("talisman")
        task._numbers = Mock(side_effect=[[11000], [3040], [2000]])
        task._read = Mock(side_effect=[[SimpleNamespace(name="300%")], []])
        self.assertEqual(task._shop(charm, charm), ("buy", (712, 159)))
        for t, frame, cash in (
            (2.1, charm, 10900),
            (3.1, charm, 10900),
            (4.2, read("merchant"), 9000),
            (5.0, charm, 11000),
        ):
            task.active_time.return_value = t
            task._numbers = Mock(return_value=[cash])
            self.assertIsNone(task._step(frame))
            self.assertEqual(task.purchase, (1, (712, 159), 11000, 2000))
            self.assertFalse(task.bond_boost)
            self.assertFalse(task.pages)
        task._numbers.return_value = [9000]
        self.assertIsNone(task._step(charm))
        self.assertTrue(task.bond_boost)
        self.assertIsNone(task.purchase)

    def test_shop_does_not_replay_after_offer_or_source_changes(self):
        merchant = read("merchant")
        changed = merchant.copy()
        ui.shop_item(changed, (712, 159))[:] = 0
        for case, frame, numbers in (
            ("item", changed, [[30600], [1200], [1800]]),
            ("price", merchant, [[30600], [2000], [3000]]),
            ("debt", merchant, [[30600], [1200], [3000]]),
            ("another tab", read("talisman"), [[30600]]),
            ("unknown", np.zeros_like(merchant), []),
        ):
            with self.subTest(case=case):
                task = task_with_mocks()
                task.focus = 1
                task.active_time = Mock(return_value=0.0)
                task._numbers = Mock(side_effect=[[30600], [1200], [1800]])
                self.assertEqual(task._shop(merchant, merchant), ("buy", (712, 159)))
                task.active_time.return_value = 3.5
                task._numbers = Mock(side_effect=numbers)
                self.assertIsNone(task._step(frame))
                task._numbers = Mock(side_effect=[[30600], [1200], [1800]])
                self.assertIsNone(task._step(merchant))
                self.assertEqual(task.purchase, (2, (712, 159), 30600, 1200))
                task._numbers = Mock(return_value=[29400])
                self.assertIsNone(task._step(merchant))
                self.assertIsNone(task.purchase)

    def test_shop_does_not_buy_stale_goods_or_skip_a_new_equipment_level(self):
        task = task_with_mocks()
        task._progress_reset()
        task.focus = 1
        frame = read("merchant")
        task._numbers = Mock(side_effect=[[30600], [1200], [1800], [29400], [29400], [1200], [1800]])
        self.assertEqual(task._shop(frame, frame)[0], "buy")
        self.assertIsNone(task._shop(frame, frame))
        self.assertIsNone(task._shop(frame, frame))
        self.assertIsNone(task.purchase)
        task._numbers = Mock(side_effect=[[29400], [2000], [3000]])
        self.assertEqual(task._shop(frame, frame), ("buy", (712, 159)))
        self.assertEqual(task.purchase, (2, (712, 159), 29400, 2000))

    def test_unavailable_dessert_does_not_block_other_offers(self):
        task = task_with_mocks()
        task.pages.add(0)
        frame = read("dessert")
        task._numbers = Mock(side_effect=[[12300], [600], [450]])
        task._read = Mock(side_effect=[[Mock()], []])
        self.assertEqual(task._shop(frame, frame), ("buy", (471, 363)))
        self.assertEqual(
            task._read.call_args_list,
            [
                call(ANY, (541, 307, 758, 350), "shop_unavailable"),
                call(ANY, (300, 307, 517, 350), "shop_unavailable"),
            ],
        )
        task._numbers = Mock(return_value=[11850])
        self.assertIsNone(task._shop(frame, frame))
        self.assertEqual(task._shop(frame, frame)[0], "equipment_tab")
        self.assertIn("dessert", task.pages)

    @patch("src.tasks.onetime.chiyo_task.Combat")
    def test_retries_only_the_pending_dessert_after_skipping_a_sold_out_neighbor(self, _combat):
        task = task_with_mocks()
        task.queue_context = Mock(pending_review="")
        task.active_time = Mock(return_value=0.0)
        frame = read("dessert")
        right = (541, 307, 758, 350)
        task._read = Mock(side_effect=lambda frame, rect, key: [Mock()] if rect == right else [])

        def frames(**kwargs):
            # 右格 600 已售罄，左格 450 前两次输入被吞，第三次在冷却期内到账。
            for t in (0.0, 0.3, 2.1, 4.2, 4.5):
                task.active_time.return_value = t
                task._numbers = Mock(side_effect=[[12300], [100], [600], [450]] if t < 4.5 else [[11850]])
                yield frame

        task.loop = frames
        task.run()
        self.assertEqual(task.click_relative.call_args_list, [call(471 / 800, 363 / 450)] * 3)
        self.assertEqual(task.bought, {(0, (471, 363), 450)})
        self.assertIsNone(task.purchase)
        self.assertFalse(task.queue_context.pending_review)

    def test_shop_skips_only_stable_empty_tabs(self):
        task = task_with_mocks()
        task._progress_reset()
        task._numbers = Mock(return_value=[12300])
        task.active_time = Mock(return_value=0.0)
        single = read("dishes")
        single[57:71, 424:657] = 232
        for t in (0.0, 0.9, 1.8):
            task.active_time.return_value = t
            self.assertEqual(task._shop(single, single)[0], "food_scroll")
        for t in (2.7, 4.2):
            task.active_time.return_value = t
            self.assertIsNone(task._shop(single, single))
        task.active_time.return_value = 5.3
        self.assertEqual(task._shop(single, single)[0], "leave_shop")
        self.assertTrue(task.shopped)
        self.assertEqual(task.pages, {0, "dessert"})

    def test_delayed_equipment_tab_is_still_shopped(self):
        task = task_with_mocks()
        task._progress_reset()
        task.focus = 1
        task.pages.update((0, "dessert"))
        task._numbers = Mock(return_value=[30600])
        task.active_time = Mock(return_value=0.0)
        food = read("dishes")
        unknown = food.copy()
        unknown[57:71, 548:657] = 0
        self.assertIsNone(task._shop(unknown, unknown))
        for t in (0.0, 0.9, 1.8, 2.7, 3.6):
            task.active_time.return_value = t
            self.assertEqual(task._shop(food, food), ("equipment_tab", (604, 64)))
            self.assertNotIn(2, task.pages)
        merchant = read("merchant")
        task._numbers = Mock(side_effect=[[30600], [1200], [1800]])
        self.assertEqual(task._shop(merchant, merchant), ("buy", (712, 159)))

    def test_heart_route_after_unlock_keeps_its_attribute_and_party(self):
        task = task_with_mocks()
        task._progress_reset()
        task.locked = False
        task.book = ui.ending_book(read("four_book"))
        task.checked = {0: True, 1: True}
        task.bonuses = set()
        task._stable = Mock(return_value=True)
        lobby = read("lobby")
        self.assertEqual(task._lobby(lobby, lobby)[0], "journey")
        self.assertEqual((task.direction, task.focus), (4, 0))
        choices = read("locked_route")
        with patch.object(ui, "last_route_locked", return_value=False):
            for _ in range(3):
                self.assertEqual(task._lobby(choices, choices), ("direction", (727, 206)))
        wrong = read("picked")
        self.assertEqual(task._lobby(wrong, wrong)[0], "close_directions")
        self.assertEqual((task.direction, task.focus), (4, 0))
        with patch.object(ui, "selected_start", return_value=(4, 665, 376)):
            self.assertIsNone(task._lobby(wrong, wrong))
            task.ocr.return_value = [SimpleNamespace(center=Mock(return_value=(725, 110)))]
            self.assertEqual(task._lobby(wrong, wrong), ("team", (725, 110)))
            task.team_done = True
            self.assertEqual(task._lobby(wrong, wrong), ("begin", (665, 376)))
        star = read("star")
        self.assertEqual(task._training(star, star), ("select", (297, 383)))
        task.bond_boost = True
        task.star_sessions = 10
        heart = read("star_alt")
        self.assertEqual(task._training(heart, heart), ("train", (297, 364)))
        self.assertFalse(task.examined)
