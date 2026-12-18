import json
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
    executor = Mock(config=config, locale="ja_JP", pause_start=None, text_fix={}, ocr_po_translation=None)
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
    task.find_skip_story_button = Mock(return_value=None)
    task.is_loading_screen = Mock(return_value=False)
    task._ui_page_appear_in_frame = Mock(return_value=False)
    if ocr is None:
        task.ocr = Mock(return_value=[])
    task.log_info = Mock()
    task.info_set = Mock()
    task.purchase = task.upgrade = None
    task.maxed_bonuses = set()
    task.ss_trial = False
    return task


class TestChiyoRecognition(unittest.TestCase):
    def test_navigation(self):
        self.assertIn(["src.tasks.onetime.chiyo_task", "ChiyoTask"], config["onetime_tasks"])
        self.assertTrue(ui.activity_banner(read("activity")))
        self.assertEqual(ui.opening_marker(read("opening")), (430, 132))
        self.assertTrue(ui.confirm_dialog(read("scene")))
        target = ui.tutorial(read("guide"))
        assert target is not None
        self.assertAlmostEqual(target[0], 580, delta=4)
        self.assertAlmostEqual(target[1], 319, delta=2)
        self.assertIsNone(ui.hub(read("guide")))
        self.assertTrue(ui.hub(read("lobby")))
        self.assertFalse(ui.hub(read("activity")))

    def test_journey_arrow_follows_client_layout(self):
        for name, y in (("cn_lobby", 289), ("lobby", 319), ("ready", 319)):
            with self.subTest(name=name):
                view = read(name)
                point = ui.hub(view)
                assert point is not None
                x, cy = point
                self.assertAlmostEqual(x, 580, delta=2)
                self.assertAlmostEqual(cy, y, delta=2)
                # 仍有益友圆钮和追忆图标时，也不能猜测已消失的启行入口。
                view[y - 18 : y + 18, 562:599] = 0
                self.assertIsNone(ui.hub(view))

    def test_highlighted_journey_uses_visible_arrow(self):
        # 保留首次引导的高亮边框，模拟国服的启行按钮和按钮尚未出现的过渡帧。
        guide = read("guide")
        guide[250:350, 557:602] = read("cn_lobby")[250:350, 557:602]
        self.assertEqual(ui.tutorial(guide), (580, 289))
        self.assertIsNone(ui.hub(guide))
        guide[250:350, 557:602] = 0
        self.assertIsNone(ui.tutorial(guide))

    def test_day(self):
        self.assertEqual(ui.day_action(read("training"), 1), ("training", (666, 215)))
        self.assertEqual(ui.day_action(read("low_sp"), 1), ("perform", (718, 260)))
        self.assertIsNone(ui.day_action(read("stat_fade"), 1))
        self.assertEqual(ui.travel_action(read("map")), ("travel", (519, 303)))
        self.assertEqual(ui.travel_action(read("turn_end"))[0], "travel_done")
        self.assertEqual(ui.encounter(read("choice")), ("option", (595, 277)))
        self.assertEqual(ui.encounter(read("cn_option")), ("option", (595, 302)))
        self.assertTrue(ui.travel_shop(read("merchant")))
        self.assertEqual(ui.equipment(read("merchant"), 1), (712, 159))
        self.assertIsNone(ui.oil(read("merchant"), 1))

    def test_lobby_states(self):
        self.assertFalse(ui.activity_banner(read("activity_list")))
        self.assertTrue(ui.hub(read("ready")))
        self.assertEqual(ui.ending_book(read("book_two")), (True, True, False, False, False))
        self.assertTrue(ui.team_panel(read("team")))
        self.assertEqual(ui.team_add(read("team")), (712, 367))
        self.assertEqual(ui.selected_start(read("picked"))[0], 2)
        self.assertEqual(ui.bonus_panel(read("bonus")), (0, (419, 308), True))
        self.assertTrue(ui.obtained(read("reward")))
        self.assertEqual(ui.mission_tab(read("quest2")), 1)
        self.assertTrue(ui.trial_menu(read("trial")))
        self.assertEqual(ui.deployment(read("trial_result"))[0], "trial_result")
        self.assertEqual(ui.day_action(read("skill"), 2), ("close_skills", (779, 19)))
        self.assertEqual(ui.travel_action(read("map2"))[0], "travel")

    def test_rewards_and_upgrades(self):
        self.assertTrue(ui.ending_rewards(read("three_rewards")))
        self.assertTrue(ui.friends(read("companion")))
        self.assertEqual(ui.bonus_panel(read("companion")), (4, (557, 425), True))
        self.assertIn((712, 159), ui.charms(read("talisman")))
        frame = read("claimed_rows")
        self.assertFalse(ui.mission_claimed(frame))
        self.assertTrue(ui.mission_claimed(frame, 2))
        self.assertTrue(ui.skip_available(read("equipment_skip")))

    def test_animation_is_not_a_result(self):
        self.assertIsNone(ui.deployment(read("animated_result")))
        self.assertIsNone(ui.deployment(read("animated_train")))

    def test_ending(self):
        self.assertEqual(ui.choose_ending(read("ending"), 1)[0], "ending")
        self.assertTrue(ui.hunting_party(read("in_battle")))
        self.assertFalse(ui.hunting_party(read("opening")))
        self.assertEqual(ui.deployment(read("deployed"))[0], "deploy")
        self.assertTrue(ui.final_record(read("result")))
        self.assertFalse(ui.final_record(read("deployed")))
        self.assertEqual(ui.ending_book(read("collection")), (True, False, False, False, False))
        self.assertEqual(ui.mission_tab(read("mission")), 0)
        self.assertTrue(ui.mission_ready(read("mission"), 0))
        self.assertFalse(ui.mission_ready(read("mission_done"), 0))


class TestChiyoActions(unittest.TestCase):
    def test_chinese_activity_entry_and_progress_with_real_ocr(self):
        ocr = ONNXPaddleOcr(logger=logging.getLogger(__name__), use_angle_cls=False, use_npu=False, use_openvino=True)
        for size in ((1280, 720), (1920, 1080)):
            with self.subTest(size=size):
                task = task_with_mocks(ocr, size)
                task._progress_reset()
                task.fighting = task.opening = task.in_event = False
                task.focus = task.direction = 0
                task.active_time = Mock(return_value=0.0)
                menu, banner, hub = (
                    cv2.resize(read(name), size) for name in ("cn_activity_list", "cn_activity", "cn_lobby")
                )
                label, (_, y) = task._step(menu)
                self.assertEqual(label, "event")
                self.assertAlmostEqual(y, 280, delta=3)
                self.assertEqual(task._step(banner), ("enter", (653, 350)))
                # 也可在国服主页直接启动。等待稳定时不能退回 F1 导航。
                task._ui_page_appear_in_frame.return_value = True
                self.assertIsNone(task._step(hub))
                task.active_time.return_value = 1.5
                self.assertEqual(task._step(hub), ("missions", (79, 420)))
                task.checked = {0: False, 1: False}
                self.assertEqual(task._step(hub), ("book", (760, 414)))
                self.assertEqual(task.book_count, 2)
                task.book = ui.ending_book(read("book_two"))
                task.bonuses = set(range(12))
                self.assertEqual(task._step(hub), ("journey", (580, 289)))
                self.assertEqual(task.direction, 2)

    def test_only_enter_when_matched_activity_row_is_selected(self):
        task = task_with_mocks()
        banner = read("cn_activity")
        first, second = Mock(), Mock()
        first.center.return_value = (70, 232)
        second.center.return_value = (110, 285)
        task._read = Mock(side_effect=[[Mock()], [first], [Mock()], [first, second], [Mock()], [second]])
        self.assertEqual(task._navigate(banner, banner), ("event", (83, 232)))
        self.assertIsNone(task._navigate(banner, banner))
        banner[335:366, 570:740] = 0
        self.assertIsNone(task._navigate(banner, banner))

    def test_simplified_chinese_after_switching_game_language(self):
        # 游戏已切换到简中，脚本仍保留日语。按实际取词范围返回简中 OCR 文本，使用任务自己的匹配规则。
        task = task_with_mocks()
        task.lang = get_lang_accessor("ja_JP")
        task._progress_reset()
        task.checked = {0: True, 1: True}
        task.book = (True, True, True, True, False)
        task.direction = 4
        task.locked = False
        task._stable = Mock(return_value=True)
        task.box_of_screen = Mock(side_effect=lambda x, *_: round(x * 800))
        words = {
            683: ["5:05:54:06后", "开启"],
            287: ["已领取", "已完成", "已完成", "进行中"],
            366: ["已领取"],
            447: ["已完成"],
            513: ["已完成"],
        }

        def recognize(*, box, frame, match):
            return [
                SimpleNamespace(name=text) for text in words[box] if not match or any(re.search(m, text) for m in match)
            ]

        task.ocr.side_effect = recognize
        choices = read("cn_directions")
        self.assertEqual(task._lobby(choices, choices)[0], "close_directions")
        self.assertTrue(task.locked)
        rewards = read("cn_rewards")
        self.assertEqual(task._lobby(rewards, rewards)[0], "close_rewards")
        self.assertTrue(task.ending_rewards_verified)
        self.assertFalse(task.pending_reward)

    def test_movement_releases_keys_on_cancellation(self):
        task = task_with_mocks()
        task.sleep = Mock(side_effect=InterruptedError)
        with self.assertRaises(InterruptedError):
            task._advance("d")
        self.assertEqual(task.send_key_up.call_args_list, [call("w"), call("d")])

    def test_shop_retries_only_the_same_item(self):
        task = task_with_mocks()
        task.purchase = None
        task.pages = set()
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

    def test_repeated_reward_check(self):
        task = task_with_mocks()
        task.active_time = Mock(return_value=0)
        task._progress_reset()
        view = read("mission")
        self.assertIsNone(task._lobby(view, view))
        task.active_time.return_value = 1.5
        self.assertEqual(task._lobby(view, view)[0], "claim")
        done = read("mission_done")
        self.assertEqual(task._lobby(done, done)[0], "missions_tab")
        self.assertFalse(task.pending_reward)

    @patch("src.tasks.onetime.chiyo_task.Combat")
    def test_unknown_frames_do_not_trigger_input(self, combat):
        task = task_with_mocks()
        blank = np.zeros((450, 800, 3), np.uint8)
        task.loop = Mock(return_value=[None, blank, blank])
        task.active_time = Mock(side_effect=[0.0, 1.0, 200.0])
        with self.assertRaises(TimeoutError):
            task.run()
        task.send_key.assert_not_called()
        task.click_relative.assert_not_called()
        combat.return_value.combat_once.assert_not_called()

    @patch("src.tasks.onetime.chiyo_task.Combat")
    def test_swallowed_and_delayed_inputs(self, combat):
        task = task_with_mocks()
        menu = read("activity")
        main = np.full_like(menu, 38)
        other = np.full_like(menu, 6)
        seen = []

        def frames(**kwargs):
            for t, f in (
                (0, main),
                (0.1, main),
                (1.3, main),
                (2.6, main),
                (3.9, None),
                (4.0, other),
                (4.1, menu),
                (4.3, menu),
                (5.0, menu),
                (6.0, other),
            ):
                task.active_time.return_value = t
                seen.append(t)
                yield f
            raise TimeoutError

        task.active_time = Mock(return_value=0.0)
        task.loop = frames
        task._ui_page_appear_in_frame.side_effect = lambda _, f: f is main
        row = Mock()
        row.center.return_value = (125, 285)
        task._read = Mock(side_effect=lambda f, *_: [row] if f is menu else [])
        # 活动列表的转场有时也会被识别为高亮引导，进入活动前不能点击它。
        with patch("src.tasks.onetime.chiyo_task.ui.tutorial", return_value=(46, 83)) as tutorial:
            task.fighting = task.opening = task.in_event = False
            task._progress_reset()
            task.direction = task.focus = 0
            self.assertEqual(task._step(menu)[0], "enter")
            tutorial.assert_not_called()
        with self.assertRaises(TimeoutError):
            task.run()
        self.assertEqual(task.send_key.call_count, 3)
        self.assertEqual(task.click_relative.call_count, 2)
        self.assertEqual(seen[-1], 6.0)
        combat.return_value.combat_once.assert_not_called()

    @patch("src.tasks.onetime.chiyo_task.Combat")
    def test_cn_journey_retries_only_while_arrow_is_visible(self, combat):
        task = task_with_mocks()
        task.active_time = Mock(return_value=0.0)
        lobby = read("cn_lobby")
        covered = lobby.copy()
        covered[270:307, 562:599] = 0
        directions = read("cn_directions")

        def frames(**kwargs):
            task.checked = {0: False, 1: False}
            task.book = ui.ending_book(read("book_two"))
            task.bonuses = set(range(12))
            for t, frame in (
                (0, lobby),
                (1.0, covered),
                (1.5, lobby),
                (2.5, None),
                (3.0, lobby),
                (4.3, lobby),
                (4.5, lobby),
                (5.0, lobby),
                (5.6, lobby),
                (6.2, covered),
                (7.0, directions),
                (8.1, directions),
                (34.0, covered),
            ):
                task.active_time.return_value = t
                yield frame

        task.loop = frames
        with self.assertRaises(TimeoutError):
            task.run()
        self.assertEqual(
            task.click_relative.call_args_list, [call(580 / 800, 289 / 450)] * 3 + [call(529 / 800, 206 / 450)]
        )
        task.send_key.assert_not_called()
        combat.return_value.combat_once.assert_not_called()

    def test_all_done_is_idempotent(self):
        task = task_with_mocks()
        task._progress_reset()
        task.locked = False
        task.book = (True,) * 5
        task.checked = {0: True, 1: True}
        task.active_time = Mock(return_value=5.0)
        view = read("lobby")
        self.assertIsNone(task._lobby(view, view))
        task.active_time.return_value = 7.0
        self.assertEqual(task._lobby(view, view)[0], "ending_rewards")
        rewards = read("four_rewards")
        task._read = Mock(side_effect=lambda _, rect, key: [Mock()] if key != "claim" and rect[0] < 580 else [])
        self.assertIsNone(task._lobby(rewards, rewards))
        task.active_time.return_value = 9.0
        # 结局图鉴已更新，但第五结局一栏尚未显示完成，不能提前报喜。
        self.assertIsNone(task._lobby(rewards, rewards))
        self.assertFalse(task.ending_rewards_verified)
        task._read.side_effect = lambda _, rect, key: [Mock()] if key != "claim" else []
        self.assertEqual(task._lobby(rewards, rewards)[0], "close_rewards")
        self.assertIn(call(ANY, (580, 296, 642, 334), "milestone_complete"), task._read.call_args_list)
        self.assertIsNone(task._lobby(view, view))
        task.active_time.return_value = 11.0
        self.assertEqual(task._lobby(view, view)[0], "done")
        self.assertEqual(task._lobby(view, view)[0], "done")
        task.click_relative.assert_not_called()

    def test_wait_for_matching_ending_count(self):
        task = task_with_mocks()
        task.active_time = Mock(return_value=0.0)
        task._progress_reset()
        task.book_count = 2
        first = read("collection")
        both = read("book_two")
        self.assertIsNone(task._lobby(first, first))
        task.active_time.return_value = 3.0
        self.assertIsNone(task._lobby(first, first))
        self.assertIsNone(task._lobby(both, both))
        task.active_time.return_value = 5.0
        self.assertEqual(task._lobby(both, both)[0], "close_book")
        task.bonuses = set(range(12))
        task.checked = {0: False, 1: False}
        hub = read("lobby")
        self.assertIsNone(task._lobby(hub, hub))
        task.active_time.return_value = 7.0
        self.assertEqual(task._lobby(hub, hub)[0], "journey")
        self.assertEqual(task.focus, 2)

    def test_gated_route_waits_for_timer_and_uses_open_route(self):
        task = task_with_mocks()
        task._progress_reset()
        task.direction = 4
        task.focus = 0
        task.locked = False
        task._stable = Mock(return_value=True)
        task.book = ui.ending_book(read("four_book"))
        self.assertEqual(task.book, (True, True, True, True, False))
        task.checked = {0: False, 1: False}
        view = read("locked_route")
        task._read = Mock(return_value=[])
        self.assertIsNone(task._lobby(view, view))
        self.assertFalse(task.locked)
        box = Mock()
        box.name = "5:07:45:03"
        task._read.return_value = [box]
        self.assertEqual(task._lobby(view, view), ("direction", (529, 206)))
        self.assertTrue(task.locked)
        self.assertEqual(task.focus, 2)
        hub = read("lobby")
        task.checked[0] = True
        task.trial_attempted = False
        self.assertEqual(task._lobby(hub, hub)[0], "trial")
        # 试炼入口点击被连续吞掉时，不能误报为试炼已经结算。
        self.assertEqual(task._lobby(hub, hub)[0], "trial")
        self.assertFalse(task.ss_trial)
        task.checked[1] = True
        self.assertEqual(task._lobby(hub, hub)[0], "ending_rewards")

    def test_trial_records_and_result(self):
        task = task_with_mocks()
        task._progress_reset()
        task.trial_attempted = False
        task._stable = Mock(return_value=True)
        task._numbers = Mock(return_value=[20018])
        records = read("trial_records")
        self.assertTrue(ui.trial_records(records))
        self.assertFalse(ui.trial_records(read("trial")))
        self.assertEqual(task._lobby(records, records)[0], "close_records")
        task.want_trial = True
        self.assertEqual(task._lobby(records, records)[0], "apply_record")
        trial = read("trial")
        self.assertEqual(task._lobby(trial, trial)[0], "trial_launch")
        task.trial_attempted = True
        self.assertEqual(task._lobby(trial, trial)[0], "leave_trial")

    def test_training_support_requires_selection(self):
        task = task_with_mocks()
        task._progress_reset()
        task.focus = 2
        task.book = (True, True, True, True, False)
        self.assertTrue(ui.starborn_support(read("star")))
        self.assertFalse(ui.starborn_support(read("summer")))
        self.assertEqual(task._training(read("summer"), read("summer"))[0], "select")
        self.assertEqual(task._training(read("star_alt"), read("star_alt")), ("train", (297, 364)))
        self.assertEqual(task.star_sessions, 0)
        task.star_sessions = 10
        task.examined.clear()
        task._numbers = Mock(return_value=[300])
        self.assertEqual(task._training(read("star_alt"), read("star_alt")), ("select", (435, 383)))
        self.assertEqual(task._training(read("star"), read("star")), ("train", (435, 364)))

    def test_sweets_and_last_transition(self):
        self.assertEqual(list(ui.desserts(read("dishes"))), [])
        self.assertIn((712, 363), ui.desserts(read("dessert")))
        self.assertEqual(ui.deployment(read("last_transition"))[0], "last_day")

    def test_avoid_training_without_money(self):
        task = task_with_mocks()
        task._progress_reset()
        task.fighting = task.opening = task.in_event = False
        task.focus = task.direction = 2
        task._numbers = Mock(return_value=[820])
        self.assertEqual(task._step(read("no_money"))[0], "close_training")
        self.assertEqual(task._step(read("training"))[0], "perform")

    def test_negative_money_never_pays_for_training(self):
        task = task_with_mocks()
        task._progress_reset()
        task.fighting = task.opening = task.in_event = False
        task.direction = task.focus = 2
        box = Mock(x=100)
        task._read = Mock(return_value=[box])
        for box.name in ("-1626", "−1626", "－1626"):
            self.assertEqual(task._step(read("training"))[0], "perform")

    def test_trial_before_ss_and_no_duplicate_attempt(self):
        task = task_with_mocks()
        task._progress_reset()
        task.book = (True, True, True, True, False)
        task.checked = {0: False}
        task.bonuses = set(range(12))
        task.locked = True
        task.trial_attempted = False
        task._stable = Mock(return_value=True)
        progress = Mock()
        progress.name = "0/1"
        task._read = Mock(return_value=[progress])
        task._numbers = Mock(return_value=[14460])
        missions = read("claimed_rows")
        self.assertEqual(task._lobby(missions, missions)[0], "close_missions")
        self.assertTrue(task.trial_ready)
        view = read("lobby")
        self.assertEqual(task._lobby(view, view)[0], "trial")
        task.trial_attempted = True
        self.assertEqual(task._lobby(view, view)[0], "journey")

    def test_reward_card_before_tutorial(self):
        task = task_with_mocks()
        task._progress_reset()
        task.fighting = task.opening = task.in_event = False
        task.pending_reward = True
        self.assertEqual(task._step(read("reward")), ("obtained", (400, 338)))

    def test_dice_and_conserving_resources(self):
        self.assertEqual(ui.encounter(read("dice")), ("option", (595, 345)))
        self.assertEqual(ui.day_action(read("half_sp"), 2), ("training", (666, 215)))

    def test_record_returns_to_hub_before_trial(self):
        task = task_with_mocks()
        task._progress_reset()
        task.trial_ready = True
        task._stable = Mock(return_value=True)
        task.fighting = task.opening = task.in_event = False
        task.direction = 2
        task._numbers = Mock(return_value=[15800])
        view = read("scored")
        for _ in range(3):
            self.assertEqual(task._step(view), ("record", (675, 378)))

    def test_hunting_guild_only_selects_unfinished_commissions(self):
        first = read("guild")
        self.assertTrue(ui.guild(first))
        self.assertFalse(ui.hunt_details(first))
        self.assertEqual(list(ui.available_hunts(first)), [1, 0])
        self.assertEqual(list(ui.available_hunts(read("hunt_completed"))), [0])
        self.assertFalse(ui.guild(read("map")))
        detail = read("pass")
        self.assertTrue(ui.guild(detail))
        self.assertTrue(ui.hunt_details(detail))
        self.assertTrue(ui.hunt_selected(detail, 1))
        self.assertFalse(ui.hunt_selected(detail, 0))
        self.assertIsNone(ui.hunt_marker(read("map")))
        self.assertEqual(ui.hunt_marker(read("hunt_map")), (564, 400))

    def test_pass_requires_same_price_and_marker_before_travel(self):
        task = task_with_mocks()
        task._progress_reset()
        task._stable = Mock(return_value=True)
        task.fighting = task.opening = task.in_event = False
        task.book = (True, False, False, False, False)
        task.focus = task.direction = 2
        detail = read("pass")
        task._numbers = Mock(side_effect=[[13200], [450]] * 3 + [[13200], [700], [12750], [450], [13100], [12750]])
        for _ in range(3):
            self.assertEqual(task._step(detail), ("pass_buy", (664, 415)))
        self.assertIsNone(task._step(detail))
        self.assertIsNone(task._step(detail))
        self.assertEqual(task.hunt_offer, (1, 13200, 450))
        self.assertIsNone(task._step(read("map")))
        frame = read("hunt_map")
        self.assertIsNone(task._step(frame))
        self.assertEqual(task._step(frame), ("hunt", (564, 400)))
        self.assertIsNone(task.hunt_offer)

    def test_bond_bonus_and_alternative_training(self):
        task = task_with_mocks()
        task._progress_reset()
        task.focus = 2
        task.book = (True, True, True, True, False)
        task.star_sessions = 10
        strong = read("bond")
        weak = read("solo")
        self.assertEqual(ui.assistants(weak), 0)
        self.assertEqual(ui.assistants(strong), 4)
        self.assertTrue(ui.bond_training(strong, 2))
        self.assertFalse(ui.bond_training(weak, 2))
        task._numbers = Mock(return_value=[643])
        self.assertEqual(task._training(strong, strong)[0], "train")
        task.examined.clear()
        task._numbers = Mock(side_effect=[[100], [380], [130], [115]])
        self.assertEqual(task._training(weak, weak), ("select", (297, 383)))
        for i in (0, 1, 3):
            choice = task._best_training(weak, weak, i, False)
        self.assertEqual(choice, 0)

    def test_discounted_hunt_and_all_done(self):
        task = task_with_mocks()
        task._progress_reset()
        task._numbers = Mock(side_effect=[[6935], [950], [9980]])
        detail = read("discount")
        self.assertEqual(task._guild(detail, detail)[0], "pass_buy")
        self.assertEqual(task.hunt_offer, (3, 6935, 950))
        task.hunt_offer = None
        done = read("guild_done")
        self.assertEqual(task._guild(done, done)[0], "guild_done")
        self.assertTrue(task.hunts_done)

    def test_no_replay_after_ss_when_trial_already_claimed(self):
        task = task_with_mocks()
        task._progress_reset()
        task.direction = 2
        task.fighting = task.opening = task.in_event = False
        task._stable = Mock(return_value=True)
        task._numbers = Mock(return_value=[20214])
        task.checked = {0: False, 1: False}
        self.assertEqual(task._step(read("ss"))[0], "record")
        task.trial_attempted = False
        task.want_trial = True
        full = read("full_archive")
        self.assertTrue(ui.full_archive(full))
        self.assertFalse(ui.full_archive(read("trial_records")))
        task._numbers.return_value = [13965]
        self.assertIsNone(task._lobby(full, full))
        regular = read("trial_records")
        self.assertEqual(task._lobby(regular, regular), ("apply_record", (685, 406)))
        self.assertEqual(task.trial_score, 13965)
        self.assertIsNone(ui.tutorial(read("archive_transition")))

    def test_gate_recheck_skips_upgrades_and_play(self):
        task = task_with_mocks()
        task._progress_reset()
        task.book = (True, True, True, True, False)
        task.bonuses = set()
        task.locked = False
        task._stable = Mock(return_value=True)
        for name, action in (("all_daily", "missions_tab"), ("all_challenges", "close_missions")):
            page = read(name)
            self.assertEqual(task._lobby(page, page)[0], action)
        self.assertEqual(task.checked, {0: True, 1: True})
        lobby = read("lobby")
        self.assertEqual(task._lobby(lobby, lobby)[0], "journey")
        self.assertEqual(task.direction, 4)
        countdown = Mock()
        countdown.name = "5:06:57:51"
        task._read = Mock(return_value=[countdown])
        locked = read("locked_route")
        for _ in range(2):
            self.assertEqual(task._lobby(locked, locked)[0], "close_directions")
        self.assertEqual(task._lobby(lobby, lobby)[0], "ending_rewards")
        rewards = read("four_rewards")
        task._read = Mock(
            side_effect=lambda _, rect, key: (
                [Mock()] if key in ("claimed", "milestone_complete") and rect[0] < 580 else []
            )
        )
        self.assertEqual(task._lobby(rewards, rewards)[0], "close_rewards")
        self.assertTrue(task.ending_rewards_verified)
        self.assertEqual(task._lobby(lobby, lobby)[0], "locked")

    def test_dont_click_locked_ending(self):
        view = read("branch")
        self.assertEqual(ui.choose_ending(view, 3), ("select_ending", ui.BRANCHES[3]))
        self.assertEqual(ui.choose_ending(view, 4), ("ending", (400, 402)))

    def test_restart_dialog_is_never_accepted_as_a_quest(self):
        task = task_with_mocks()
        task._progress_reset()
        task.fighting = task.opening = task.in_event = False
        samples = json.loads((Path(__file__).parent / "fixtures/cn_ocr.json").read_text(encoding="utf-8"))
        task.ocr.side_effect = lambda *, match, **_: [Mock()] if any(re.search(m, text) for m in match) else []
        frame = read("restart")
        self.assertTrue(ui.confirm_dialog(frame))
        for text in samples["exclusions"]["chiyo"]["quest_prompt"]:
            with self.subTest(prompt=text):
                self.assertIsNone(task._navigate(frame, frame))
                self.assertFalse(task.opening)
        text = samples["examples"]["chiyo"]["quest_prompt"][0]
        self.assertEqual(task._navigate(frame, frame), ("go_to_quest", (521, 276)))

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
            self.assertEqual(task._lobby(wrong, wrong), ("team", (725, 88)))
            task.team_done = True
            self.assertEqual(task._lobby(wrong, wrong), ("begin", (665, 376)))
        star = read("star")
        self.assertEqual(task._training(star, star), ("select", (297, 383)))
        task.bond_boost = True
        task.star_sessions = 10
        heart = read("star_alt")
        self.assertEqual(task._training(heart, heart), ("train", (297, 364)))
        self.assertFalse(task.examined)

    def test_reward_fifth_column_is_checked_before_done(self):
        task = task_with_mocks()
        task._progress_reset()
        task._stable = Mock(return_value=True)
        task.checked = {0: True, 1: True}
        task.book = (True,) * 5
        task.locked = False
        rewards = read("four_rewards")
        claim = Mock()
        claim.center.return_value = (611, 317)
        task._read = Mock(side_effect=lambda _, rect, key: [claim] if key == "claim" else [])
        for _ in range(3):
            self.assertEqual(task._lobby(rewards, rewards), ("ending_reward", (611, 317)))
        received = read("reward")
        self.assertEqual(task._lobby(received, received)[0], "obtained")
        task._read.side_effect = lambda _, rect, key: [] if key == "claim" else [Mock()]
        self.assertEqual(task._lobby(rewards, rewards)[0], "close_rewards")
        self.assertFalse(task.pending_reward)
        lobby = read("lobby")
        self.assertEqual(task._lobby(lobby, lobby)[0], "done")
