import gettext
import logging
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import cv2
import numpy as np
from ok import Box, CannotFindException
from ok.feature.Box import find_boxes_by_name
from ok.feature.FeatureSet import FeatureSet
from onnxocr.onnx_paddleocr import ONNXPaddleOcr

from src.account.context import AccountScope
from src.config import config
from src.data.feature_list import FeatureList
from src.data.lang import get_lang_accessor
from src.data.page import page_main
from src.tasks.onetime.commission_daily_task import (
    BOARD_POWER_BOX,
    CHEST_CLAIM_BOX,
    CHEST_CLAIM_BUTTON,
    CHEST_POWER_BOX,
    CHEST_REWARD_BOX,
    COMMISSION_COSTS,
    COMMISSION_LABEL_BOX,
    COMMISSION_NAME_KEYS,
    COMMISSION_PAGES,
    COMMISSION_START_BOX,
    COMMISSION_TITLE_BOX,
    EVENT_CHEST_POWER_BOX,
    EVENT_OBJECTIVE_BOX,
    EVENT_TEAM_TITLE_BOX,
    CommissionDailyTask,
    EventStage,
)

SCREENSHOTS = Path(__file__).resolve().parents[1] / "ok_templates"
FIXTURES = Path(__file__).parent / "fixtures" / "commission"
SCREEN_PAIRS = {
    "CN": (SCREENSHOTS / "screenshot_20260924_232613.png", SCREENSHOTS / "screenshot_20260925_001334.png"),
    # 日文实机样本保留原分辨率下的目标按钮和相邻按钮。
    "JP": (FIXTURES / "ja_start_buttons.png", FIXTURES / "ja_result_buttons.png"),
}


def _imread(path: Path) -> np.ndarray:
    frame = cv2.imread(str(path))
    assert frame is not None, f"无法读取测试样本: {path}"
    return frame


class TestCommissionButtons(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # ty: ignore[invalid-argument-type]  ok-script 3.0.27 FeatureSet.__init__ 漏标 str | None
        cls.templates = FeatureSet(debug=False, coco_json=None, **config["template_matching"])
        cls.auto_off = _imread(SCREENSHOTS / "screenshot_20260924_233956.png")
        cls.battle = _imread(SCREENSHOTS / "screenshot_20260924_235313.png")
        cls.listing = _imread(SCREENSHOTS / "screenshot_20260923_223434.png")

    def replay(self, start, result, size=(1920, 1080)):
        executor = Mock(feature_set=self.templates, pause_start=None)
        executor.method.width, executor.method.height = size
        executor.device_manager.supported_ratio = 16 / 9

        def frames():
            for frame in (start, self.auto_off, self.auto_off, self.battle, self.auto_off, result, self.listing):
                executor.frame = cv2.resize(frame, size)
                yield executor.frame

        executor.next_frame.side_effect = frames()
        task = CommissionDailyTask(executor, Mock())
        task.config = {"使用游戏内自动战斗": True}
        task.ui_ensure = Mock()
        task.ocr = Mock(return_value=[])
        task.sleep = Mock()
        task.click = Mock()
        task.send_key = Mock()
        with patch("src.tasks.onetime.commission_daily_task.Combat") as combat:
            task.run_once()
            combat.assert_not_called()
        task.send_key.assert_called_once_with("f1")
        return [call.args[0] for call in task.click.call_args_list]

    def test_clicks_start_and_return_in_each_locale(self):
        for locale, pair in SCREEN_PAIRS.items():
            start, result = (_imread(path) for path in pair)
            for width, height in ((1920, 1080), (2560, 1440)):
                with self.subTest(locale=locale, size=(width, height)):
                    clicks = self.replay(start, result, (width, height))
                    self.assertEqual(len(clicks), 2)
                    button_bounds = ((1382, 917, 1771, 972), (1153, 919, 1411, 969))
                    for box, bounds in zip(clicks, button_bounds, strict=True):
                        x, y = box.center()
                        left, top, right, bottom = bounds
                        self.assertTrue(left <= x * 1920 / width <= right and top <= y * 1080 / height <= bottom)

    def test_team_list_and_retry_do_not_trigger_clicks(self):
        start, result = (_imread(path) for path in SCREEN_PAIRS["JP"])
        # 抹掉目标按钮文字，保留按钮底色及相邻的「チームリスト」和「再挑戦」。
        start[930:958, 1500:1650] = start[944, 1490]
        result[930:958, 1240:1325] = result[944, 1230]
        self.assertEqual(self.replay(start, result), [])

    def test_auto_combat_state_on_dungeon_and_menu_screens(self):
        executor = Mock(feature_set=self.templates, pause_start=None)
        executor.method.width, executor.method.height = 1920, 1080
        executor.device_manager.supported_ratio = 16 / 9
        task = CommissionDailyTask(executor, Mock())
        for frame, expected in ((self.battle, True), (self.auto_off, False), (self.listing, None)):
            with self.subTest(expected=expected):
                self.assertIs(task._game_auto_combat_enabled(frame), expected)


class TestCommissionCombat(unittest.TestCase):
    def test_default_fights_only_with_auto_off_and_waits_for_chest(self):
        for initially_on in (False, True):
            with self.subTest(initially_on=initially_on):
                self.replay_combat(initially_on)

    def replay_combat(self, initially_on):
        executor = Mock(pause_start=None)
        executor.method.width, executor.method.height = 1920, 1080
        executor.device_manager.supported_ratio = 16 / 9
        task = CommissionDailyTask(executor, Mock())
        task.config = {}
        task.ui_ensure = Mock()
        task.sleep = Mock()
        task._ui_page_appear_in_frame = lambda page, frame=None: frame == "board"
        task.is_loading_screen = Mock(return_value=False)
        task.find_button = Mock(side_effect=lambda box, *, frame, thresholds: "return" if frame == "result" else None)
        states = {
            "entry": initially_on,
            "before": initially_on,
            "investigate": False,
            "wave1": False,
            "gap": False,
            "wave2": False,
            "chest": False,
            "claim": False,
            "auto": True,
            "opening": False,
        }
        frames = iter(
            (
                "entry",
                "before",
                "hidden",
                "investigate",
                "wave1",
                "gap",
                "wave2",
                "chest",
                "claim",
                "auto",
                "opening",
                "result",
                "board",
            )
        )

        def advance(timeout):
            for frame in frames:
                executor.frame = frame
                yield frame
            self.fail("The commission did not return to the board")

        task.loop = Mock(side_effect=advance)
        task._game_auto_combat_enabled = lambda frame: states.get(frame)
        labels = {
            "investigate": "前往调查 0/1",
            "gap": "击败敌人波次 1/2",
            "chest": "宝箱を開けて、クエスト報酬を受け取る",
        }
        task.ocr = Mock(side_effect=lambda box, frame: [Box(0, 0, 1, 1, name=labels.get(frame, ""))])
        events = []
        task.send_key = Mock(side_effect=lambda key, **kwargs: events.append((task.frame, key)))
        task.click = Mock(side_effect=lambda button: events.append((task.frame, button)))

        def combat_once(*, raise_if_not_found):
            self.assertIs(states.get(task.frame), False)
            if task.frame in ("wave1", "wave2"):
                events.append((task.frame, "fight"))
                return True
            return False

        with patch("src.tasks.onetime.commission_daily_task.Combat") as combat:
            combat.return_value.combat_once.side_effect = combat_once
            task.run_once()

        expected = [("before", "f1")] if initially_on else []
        expected.extend(
            [("investigate", "w"), ("wave1", "fight"), ("wave2", "fight"), ("claim", "f1"), ("result", "return")]
        )
        self.assertEqual(events, expected)


class TestDailyCommissionBalance(unittest.TestCase):
    def setUp(self):
        self.task = task = CommissionDailyTask(Mock(pause_start=None), Mock())
        task.config = {"选择委托": "银光闪闪", "使用游戏内自动战斗": True}
        task.is_loading_screen = lambda frame=None: frame == "loading"
        task._handle_bond_level_up = lambda frame: frame == "popup"
        task._ui_page_appear_in_frame = lambda page, frame=None: frame not in ("other_group", "unknown")
        task.box_of_screen = Mock(side_effect=lambda *bounds: bounds)
        task.ocr = Mock(side_effect=lambda match, box, frame: frame != "other_stage")
        self.navigate = task.ui_ensure = Mock(return_value=True)
        self.read = task._read_power = Mock(side_effect=lambda frame, bounds: frame if isinstance(frame, int) else None)
        self.fight = task.run_once = Mock()
        self.clock = 0
        task.active_time = lambda: self.clock

    def frames(self, *sequence):
        def advance():
            for frame in sequence:
                self.clock += 1
                yield frame
            self.fail("Unexpected frame read")

        self.task.next_frame = Mock(side_effect=advance())

    def test_confirmation_ignores_old_balance_overlays_and_unrelated_stages(self):
        self.frames(120, None, "loading", "popup", "other_group", "other_stage", 120, 121, "unreadable", 30, 30, 0)
        checkpoint = self.task.advance_commission({}, until_empty=True)
        self.assertEqual(checkpoint, {"battles": 1})
        self.assertEqual(self.fight.call_count, 1)
        self.assertNotIn(page_main, [call.args[0] for call in self.navigate.call_args_list])
        assert checkpoint is not None
        self.assertIsNone(self.task.advance_commission(checkpoint, until_empty=True))
        self.assertEqual(self.fight.call_count, 2)
        reads = [call.args[0] for call in self.read.call_args_list]
        self.assertEqual(reads, [120, 120, 121, "unreadable", 30, 30, 0])
        self.assertEqual([call.args[0] for call in self.navigate.call_args_list].count(page_main), 1)

    def test_wrong_page_never_supplies_the_balance_and_no_power_stops_without_combat(self):
        self.frames("other_group", "unknown", None)
        with self.assertRaises(CannotFindException):
            self.task._get_power()
        self.read.assert_not_called()
        self.frames(29)
        self.assertIsNone(self.task.advance_commission({}, until_empty=True))
        self.fight.assert_not_called()
        self.navigate.assert_called_with(page_main)


class TestEventCommission(unittest.TestCase):
    def setUp(self):
        task = CommissionDailyTask(Mock(pause_start=None), Mock())
        task.config = {"选择委托": "祖灵战歌", "使用游戏内自动战斗": True}
        task.box_of_screen = Mock(side_effect=lambda *bounds: bounds)
        task._handle_bond_level_up = Mock(return_value=False)
        task.is_loading_screen = lambda frame=None: frame == "loading"
        task._ui_page_appear_in_frame = lambda page, frame=None: frame == "main"
        task._event_menu_visible = lambda frame: frame in ("list", "banner", "missing")
        task._event_menu_target = lambda frame, names: {"list": "row", "banner": "view"}.get(frame)
        task._event_challenge = lambda frame, names: (
            "challenge" if frame in self.boards or frame == "unreadable" else None
        )
        task._read_event_stage = lambda frame: self.boards.get(frame)
        task.find_button = Mock(
            side_effect=lambda box, *, frame, thresholds: (
                "start" if box == COMMISSION_START_BOX and frame in ("team", "wrong") else None
            )
        )
        task.ocr = Mock(
            side_effect=lambda box, *, frame, match: (
                box == EVENT_TEAM_TITLE_BOX and frame == "team" and match == "告灵之章"
            )
        )
        task._game_auto_combat_enabled = lambda frame: True if frame == "battle" else None
        task.click = task.send_key = Mock(side_effect=lambda action: self.actions.append((self.now, action)))
        self.finish = Mock()
        task._finish_commission = self.finish
        task.ui_ensure = task.detect_with_scroll = Mock(side_effect=AssertionError("活动不走普通委托选关"))
        task.active_time = lambda: self.now
        self.now = 0
        self.actions = []
        self.task = task
        self.boards = {
            "board": EventStage("告灵之章", 61, 30),
            "other": EventStage("归胜之章", 31, 30),
            "changed": EventStage("告灵之章", 31, 20),
            "paid": EventStage("告灵之章", 31, 30),
            "low": EventStage("告灵之章", 1, 30),
        }

    def frames(self, *sequence):
        def advance():
            for self.now, frame in sequence:
                yield frame
            self.fail("已到达目标后仍在请求下一帧")

        self.task.next_frame = Mock(side_effect=advance())

    def test_lost_inputs_and_delayed_transitions_use_only_current_source(self):
        self.frames(
            (1, "main"),
            (1.2, "main"),
            (2, "main"),
            (3, "main"),
            (4, None),
            (5, "missing"),
            (6, "list"),
            (7, "list"),
            (8, "list"),
            (9, "unknown"),
            (10, "banner"),
            (10.2, "banner"),
            (11, "banner"),
            (12, "loading"),
            (13, "unreadable"),
            (14, "board"),
            (15, "board"),
            (16, "other"),
            (17, "wrong"),
            (18, "team"),
            (19, "team"),
            (20, "loading"),
            (21, "battle"),
        )
        self.assertEqual(self.task.run_once(), self.boards["board"])
        self.assertEqual(
            self.actions,
            [
                (1, "f1"),
                (2, "f1"),
                (3, "f1"),
                (6, "row"),
                (7, "row"),
                (8, "row"),
                (10, "view"),
                (11, "view"),
                (14, "challenge"),
                (15, "challenge"),
                (18, "start"),
                (19, "start"),
            ],
        )
        self.finish.assert_called_once()
        self.assertEqual(self.finish.call_args.args, (True, 30))
        self.assertEqual(self.task.config["选择委托"], "祖灵战歌")

    def test_repeat_requires_same_chapter_and_cost_and_lower_power_then_exits(self):
        self.frames(
            (1, "board"),
            (2, "team"),
            (3, "battle"),
            (4, "board"),
            (5, "other"),
            (6, "changed"),
            (7, "paid"),
            (7.1, "paid"),
            (8, "team"),
            (9, "battle"),
            (10, "low"),
            (11, "low"),
            (12, "low"),
            (13, "loading"),
            (14, "unknown"),
            (15, "banner"),
            (16, "banner"),
            (17, "main"),
        )
        checkpoint = self.task.advance_commission({}, until_empty=True)
        self.assertEqual(checkpoint, {"battles": 1, "event_stage": self.boards["paid"]})
        self.assertEqual(self.finish.call_count, 1)
        self.assertEqual(self.actions, [(1, "challenge"), (2, "start")])
        assert checkpoint is not None
        self.assertIsNone(self.task.advance_commission(checkpoint, until_empty=True))
        self.assertEqual(self.finish.call_count, 2)
        self.assertEqual(
            self.actions,
            [
                (1, "challenge"),
                (2, "start"),
                (7.1, "challenge"),
                (8, "start"),
                (11, "esc"),
                (12, "esc"),
                (15, "esc"),
                (16, "esc"),
            ],
        )

    def test_confirmation_stays_on_board_and_exit_retries_only_on_event_screens(self):
        self.frames(
            (1, "board"),
            (2, "other"),
            (3, "changed"),
            (4, "unreadable"),
            (5, "paid"),
            (5.2, "paid"),
            (6, "paid"),
            (7, None),
            (8, "loading"),
            (9, "unknown"),
            (10, "banner"),
            (11, "banner"),
            (12, "main"),
        )
        self.assertEqual(self.task._confirm_event(self.boards["board"]), self.boards["paid"])
        self.assertEqual(self.actions, [])
        self.task.leave_commission()
        self.assertEqual(self.actions, [(5.2, "esc"), (6, "esc"), (10, "esc"), (11, "esc")])

    def test_queue_exit_does_not_accept_old_balance_or_disappearing_board(self):
        self.frames((1, "board"), (2, "main"), (62, "unknown"))
        with self.assertRaises(TimeoutError):
            self.task._confirm_event(self.boards["board"])
        self.assertEqual(self.actions, [])

    def test_unavailable_event_or_unverified_power_times_out_without_starting(self):
        for screen in ("missing", "unknown", "unreadable", "other", "changed"):
            with self.subTest(screen=screen):
                self.now = 0
                self.frames((1, screen), (62, screen))
                with self.assertRaises(TimeoutError):
                    self.task.run_once(self.boards["paid"])
                self.assertEqual(self.actions, [])
                self.finish.assert_not_called()

    def test_confirmed_stage_uses_fresh_balance_even_after_regeneration(self):
        self.frames((1, "board"), (2, "team"), (3, "battle"))
        self.assertEqual(self.task.run_once(self.boards["paid"]), self.boards["board"])
        self.assertEqual(self.actions, [(1, "challenge"), (2, "start")])

    def test_no_power_and_already_at_main_do_not_emit_extra_input(self):
        self.frames((1, "low"), (2, "main"))
        self.assertIsNone(self.task.advance_commission({}, until_empty=True))
        self.finish.assert_not_called()
        self.assertEqual(self.actions, [])

    def test_resume_from_main_reenters_only_the_confirmed_chapter(self):
        self.frames(
            (1, "main"),
            (2, "list"),
            (3, "banner"),
            (4, "other"),
            (5, "changed"),
            (6, "paid"),
            (7, "team"),
            (8, "battle"),
        )
        self.task.run_once(self.boards["paid"])
        self.assertEqual(self.actions, [(1, "f1"), (2, "row"), (3, "view"), (6, "challenge"), (7, "start")])


class TestCommissionOcr(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ocr = ONNXPaddleOcr(
            logger=logging.getLogger(__name__), use_angle_cls=False, use_npu=False, use_openvino=True
        )

    def make_task(self, width=1920, height=1080):
        executor = Mock(config=config, locale="zh_CN", pause_start=None, text_fix={}, ocr_po_translation=None)
        executor.method.width, executor.method.height = width, height
        executor.device_manager.supported_ratio = 16 / 9
        executor.blocked_by_pause.return_value = False
        executor.ocr_lib.return_value = self.ocr
        task = CommissionDailyTask(executor, Mock())
        task.config = {"选择委托": "银光闪闪"}
        return task

    def test_event_opens_selected_chapter_and_claims_with_event_power(self):
        for size in ((1920, 1080), (2560, 1440)):
            with self.subTest(size=size):
                self.replay_event(size)

    def replay_event(self, size):
        task = self.make_task(*size)
        task.config = {"选择委托": "祖灵战歌"}
        # 仅保留实机界面的识别区域，章节卡片和星数均不参与判断。
        menu, banner, board, team, reward, chest = (
            cv2.resize(_imread(FIXTURES / f"zh_event_{state}.png"), size)
            for state in ("menu", "banner", "board", "team", "reward", "chest")
        )
        result = cv2.resize(_imread(SCREEN_PAIRS["JP"][1]), size)
        self.assertEqual(task._read_power(chest, EVENT_CHEST_POWER_BOX), 133)
        self.assertIsNone(task._read_power(chest, CHEST_POWER_BOX))
        self.assertEqual(task._read_event_stage(board), EventStage("告灵之章", 132, 30))
        self.assertIsNone(task._event_challenge(board, ["无关活动"]))
        self.assertIsNone(task._event_menu_target(banner, ["无关活动"]))
        task.next_frame = Mock(return_value=board)
        self.assertFalse(task.should_ensure_main_on_start())
        task._ui_page_appear_in_frame = Mock(return_value=False)
        task._game_auto_combat_enabled = lambda frame: False if frame is reward else None
        task.sleep = Mock()
        task.click = Mock()
        task.send_key = Mock()
        now = 0
        task.active_time = lambda: now

        def frames():
            nonlocal now
            for frame in (menu, banner, board, team, reward, reward, chest, result, board):
                now += 1
                task.executor.frame = frame
                yield frame
            self.fail("未识别结算返回的活动关卡页")

        task.next_frame = Mock(side_effect=frames())
        with patch("src.tasks.onetime.commission_daily_task.Combat") as combat:
            combat.return_value.combat_once.return_value = False
            task.run_once()
        combat.return_value.combat_once.assert_called_once()
        self.assertTrue(task.ocr(frame=reward, box=task.box_of_screen(*EVENT_OBJECTIVE_BOX)))
        task.send_key.assert_not_called()
        expected = [(134, 672), (1568, 866), (1530, 994), (1576, 944), (1399, 749), (1281, 943)]
        clicks = [call.args[0].center() for call in task.click.call_args_list]
        for (x, y), (expected_x, expected_y) in zip(clicks, expected, strict=True):
            self.assertAlmostEqual(x * 1920 / size[0], expected_x, delta=10)
            self.assertAlmostEqual(y * 1080 / size[1], expected_y, delta=10)

    def test_chest_switches_from_three_to_one_then_returns(self):
        for size in ((1920, 1080), (2560, 1440)):
            with self.subTest(size=size):
                clicks = self.replay_chest(size)
                expected = [(1227, 409), (1252, 457), (1399, 749), (1399, 749), (1281, 943)]
                for (x, y), (ex, ey) in zip(clicks, expected, strict=True):
                    self.assertAlmostEqual(x * 1920 / size[0], ex, delta=10)
                    self.assertAlmostEqual(y * 1080 / size[1], ey, delta=10)

    def replay_chest(self, size):
        # 实机 46/300，默认选中 3 倍。保留原位置的体力、倍数、消耗和两个结算按钮。
        task = self.make_task(*size)
        default, options, selected = (
            cv2.resize(_imread(FIXTURES / f"zh_chest_{state}.png"), size)
            for state in ("default", "options", "selected")
        )
        result = cv2.resize(_imread(SCREEN_PAIRS["JP"][1]), size)
        board = cv2.resize(_imread(FIXTURES / "ja_material_labels.png"), size)
        self.assertEqual(task._read_power(default, CHEST_POWER_BOX), 46)

        def frames():
            # 第一次领取被吞，同一倍数和体力仍清晰可见时补发。
            for frame in (default, options, selected, selected, result, board):
                task.executor.frame = frame
                yield frame

        task.executor.next_frame.side_effect = frames()
        task._game_auto_combat_enabled = Mock(return_value=None)
        task._ui_page_appear_in_frame = lambda page, frame: frame is board
        task.sleep = Mock()
        task.click = Mock()
        task._finish_commission(True, COMMISSION_COSTS["daily_material"])
        return [call.args[0].center() for call in task.click.call_args_list]

    def test_power_on_board_and_chest_at_multiple_resolutions(self):
        board = _imread(SCREENSHOTS / "screenshot_20260923_223434.png")
        chest = _imread(FIXTURES / "zh_chest_options.png")
        self.make_task().box_of_screen(*CHEST_POWER_BOX).crop_frame(chest)[:] = _imread(FIXTURES / "zh_power_69.png")
        for width in (1280, 1920, 2560, 3840):
            with self.subTest(width=width):
                size = width, width * 9 // 16
                task = self.make_task(*size)
                self.assertEqual(task._read_power(cv2.resize(board, size), BOARD_POWER_BOX), 179)
                self.assertEqual(task._read_power(cv2.resize(chest, size), CHEST_POWER_BOX), 69)

    def test_daily_confirmation_reads_the_target_and_balance_from_the_same_screenshot(self):
        board = _imread(SCREENSHOTS / "screenshot_20260923_223434.png")
        task = self.make_task()
        task.next_frame = Mock(side_effect=[board])
        task.find_one = Mock(return_value=None)
        self.assertEqual(task._get_power(before=209), 179)

    def test_changed_power_stops_resending_even_if_old_frame_reappears(self):
        task = self.make_task()
        task.loop = Mock(return_value=["chest", "chest", "chest", "board"])
        task.is_loading_screen = Mock(return_value=False)
        task._game_auto_combat_enabled = Mock(return_value=None)
        task._ui_page_appear_in_frame = Mock(side_effect=lambda _, frame: frame == "board")
        claim = Mock()
        task.find_button = Mock(
            side_effect=lambda *a, frame, thresholds: (
                claim if frame == "chest" and thresholds is CHEST_CLAIM_BUTTON else None
            )
        )
        task._read_power = Mock(side_effect=[180, 90, 180])
        task._chest_action = Mock(return_value=claim)
        task.sleep = Mock()
        task.click = Mock()
        task._finish_commission(True, 30)
        task.click.assert_called_once_with(claim)

    def test_chest_uses_actual_power_when_ocr_reads_slash_as_one(self):
        task = self.make_task()
        frame = _imread(FIXTURES / "zh_chest_options.png")
        # Issue #111: 69/300 is read as 691300 on the original 1080p client.
        power_region = task.box_of_screen(*CHEST_POWER_BOX).crop_frame(frame)
        power_region[:] = _imread(FIXTURES / "zh_power_69.png")
        for cost, y in ((30, 502), (40, 457)):
            with self.subTest(cost=cost):
                action = task._chest_action(frame, Mock(), cost)
                self.assertIsNotNone(action)
                self.assertAlmostEqual(action.center()[1], y, delta=10)

    def test_board_split_keeps_the_seven_and_reads_both_sides_in_one_batch(self):
        task = self.make_task()
        board = _imread(SCREENSHOTS / "screenshot_20260923_223434.png")
        task.ocr = Mock(return_value=[Box(0, 0, 1, 1, name="1791300")])
        reader = Mock(wraps=self.ocr)
        task.executor.ocr_lib.return_value = reader
        self.assertEqual(task._read_power(board, BOARD_POWER_BOX), 179)
        reader.ocr.assert_called_once()
        self.assertEqual(len(reader.ocr.call_args.args[0]), 2)
        self.assertEqual(reader.ocr.call_args.kwargs, {"det": False, "cls": False})
        for right in (("30", 1.0), ("000", 1.0), ("300", 0.1)):
            reader.ocr.return_value = [[("179", 1.0), right]]
            self.assertIsNone(task._read_power(board, BOARD_POWER_BOX))

    def test_explicit_power_accepts_overflow_and_missing_dividers_are_not_guessed(self):
        task = self.make_task()
        blank = np.zeros((1080, 1920, 3), dtype=np.uint8)
        for text, expected in (
            (" 311 ／ 300 ", 311),
            ("0/300", 0),
            ("42/0", None),
            ("121300", None),
            ("691300", None),
            ("69300", None),
            ("1300", None),
            ("691300+", None),
        ):
            with self.subTest(text=text):
                task.ocr = Mock(return_value=[Box(0, 0, 1, 1, name=text)])
                self.assertEqual(task._read_power(blank, BOARD_POWER_BOX), expected)
        task.executor.ocr_lib.assert_not_called()

    def test_chest_selects_highest_affordable_option_for_each_cost(self):
        task = self.make_task()
        frame = _imread(FIXTURES / "zh_chest_options.png")
        claim = task.find_button(task.box_of_screen(*CHEST_CLAIM_BOX), frame=frame, thresholds=CHEST_CLAIM_BUTTON)
        self.assertIsNotNone(claim)
        task.ocr = Mock(return_value=task.ocr(box=task.box_of_screen(*CHEST_REWARD_BOX), frame=frame))
        for group, cost in COMMISSION_COSTS.items():
            for power, y in (
                (cost - 1, None),
                (cost, 457),
                (2 * cost - 1, 457),
                (2 * cost, 502),
                (3 * cost - 1, 502),
                (3 * cost, 546),
                (300, 546),
            ):
                with self.subTest(group=group, power=power):
                    task._read_power = Mock(return_value=power)
                    action = task._chest_action(frame, claim, cost)
                    if y is None:
                        self.assertIsNone(action)
                    else:
                        self.assertAlmostEqual(action.center()[1], y, delta=10)

    def test_claim_requires_readable_power_and_matching_displayed_cost(self):
        task = self.make_task()
        frame = _imread(FIXTURES / "zh_chest_selected.png")
        claim = task.find_button(task.box_of_screen(*CHEST_CLAIM_BOX), frame=frame, thresholds=CHEST_CLAIM_BUTTON)
        self.assertIsNotNone(claim)
        # 46 点体力两种关卡都应选 1 倍，但画面显示消耗 30，不能按武备的 40 结算。
        self.assertIsNone(task._chest_action(frame, claim, 40))
        frame[30:82, 1700:1890] = 0
        self.assertIsNone(task._chest_action(frame, claim, 30))

    def test_japanese_menu_and_ocr_agree_on_every_stage(self):
        task = self.make_task()
        translations = gettext.translation("ok", localedir=SCREENSHOTS.parent / "i18n", languages=["ja_JP"])
        stages = task.sub_task_config_type["选择委托"]["options"]
        self.assertEqual(len(stages), 21)
        labels = [Box(0, 0, 1, 1, name=translations.gettext(stage)) for stage in stages]
        jp = get_lang_accessor("ja_JP").commission
        for stage, label in zip(stages, labels, strict=True):
            with self.subTest(stage=stage):
                self.assertNotEqual(label.name, stage)
                key = COMMISSION_NAME_KEYS[task.commission_types[stage]][stage]
                names = task.lang.commission.matchers_for_all_locales(key)
                self.assertIn(stage, names)
                self.assertEqual(find_boxes_by_name(labels, [getattr(jp, key)]), [label])
                self.assertEqual(find_boxes_by_name([*labels, Box(0, 0, 1, 1, name="")], names), [label])

    def test_japanese_equipment_stages_accept_whole_names_from_both_versions(self):
        jp = get_lang_accessor("ja_JP").commission
        menu = gettext.translation("ok", localedir=SCREENSHOTS.parent / "i18n", languages=["ja_JP"])
        for stage, current, previous in (
            ("苍雷之卫", "蒼雷の防護", "蒼雷の護り"),
            ("烈炎之佑", "烈炎の加護", "烈炎の護り"),
            ("湍流之守", "急流の守護", "急流の護り"),
            ("丘薮之陲", "丘陵の境界", "丘陵の辺境"),
            ("长风之护", "大気の抱擁", "大気の護り"),
            ("严寒之屏", "厳寒の防壁", "厳寒の壁"),
            ("日月之捍", "陽月の防衛", "日月の守り"),
            ("急炽之御", "急熾の障壁", "急熾の守り"),
        ):
            with self.subTest(stage=stage):
                self.assertEqual(menu.gettext(stage), current)
                matcher = getattr(jp, COMMISSION_NAME_KEYS["daily_equipment"][stage])
                labels = [Box(0, 0, 1, 1, name=s) for s in (current, previous, f"{current} IV", f"依頼・{previous}")]
                self.assertEqual(find_boxes_by_name(labels, [matcher]), labels[:2])

    def test_traditional_chinese_matches_only_the_requested_stage(self):
        # 台服 3384957 的关卡名。「無懼的戰砧」等名称与简体逐字转换的结果不同。
        expected = {
            "银光闪闪": "銀光閃閃",
            "结晶萃取": "結晶萃取",
            "千锤百炼": "千錘百鍊",
            "无惧之战砧": "無懼的戰砧",
            "凋零的挽歌": "凋零的輓歌",
            "温和的雷鸣": "溫和的雷鳴",
            "深巢梦魇": "深巢夢魘",
            "林间幻梦": "林間幻夢",
            "吞噬之渊": "吞噬之淵",
            "焚灼之域": "焚灼之域",
            "苍雷之卫": "蒼雷之衛",
            "烈炎之佑": "烈炎之佑",
            "常青之庇": "常青之庇",
            "湍流之守": "湍流之守",
            "丘薮之陲": "丘藪之陲",
            "长风之护": "長風之護",
            "厚岩之盾": "厚岩之盾",
            "严寒之屏": "嚴寒之屏",
            "日月之捍": "日月之捍",
            "急炽之御": "急熾之御",
            "祖灵战歌": "祖靈戰歌",
        }
        task = self.make_task()
        self.assertEqual(set(expected), set(task.commission_types))
        tw = get_lang_accessor("zh_TW").commission
        menu = gettext.translation("ok", localedir=SCREENSHOTS.parent / "i18n", languages=["zh_TW"])
        self.assertEqual(menu.gettext("选择委托"), "選擇委託")
        self.assertEqual(menu.gettext("每日委托-武备获取"), "每日委託-武備獲得")
        labels = {stage: Box(0, 0, 1, 1, name=name) for stage, name in expected.items()}
        candidates = [*labels.values(), Box(0, 0, 1, 1, name="")]
        for stage, label in labels.items():
            with self.subTest(stage=stage):
                key = COMMISSION_NAME_KEYS[task.commission_types[stage]][stage]
                self.assertEqual(menu.gettext(stage), label.name)
                # 即使简繁同名也要检查繁体词条，避免其他语言的匹配规则掩盖漏填。
                self.assertEqual(find_boxes_by_name(candidates, [getattr(tw, key)]), [label])
                names = task.lang.commission.matchers_for_all_locales(key)
                self.assertEqual(find_boxes_by_name(candidates, names), [label])

    def test_traditional_chinese_variants_match_whole_stage_names(self):
        tw = get_lang_accessor("zh_TW").commission
        # 卡片 OCR 会读出「錬」，台服的委托掉落说明另有「急熾之禦」写法。
        for matcher, text in (
            (tw.hundredfold_tempering, "千錘百錬"),
            (tw.hundredfold_tempering, "千錘百煉"),
            (tw.searing_guard, "急熾之禦"),
        ):
            with self.subTest(text=text):
                label = Box(0, 0, 1, 1, name=text)
                description = Box(0, 0, 1, 1, name=f"委託-{text}Ⅴ")
                self.assertEqual(find_boxes_by_name([label, description], matcher), [label])

    def test_material_list_and_selected_title_on_screenshots(self):
        samples = (
            (SCREENSHOTS / "screenshot_20260923_223434.png", "银光闪闪"),
            (FIXTURES / "ja_material_labels.png", "银光闪闪"),
            (FIXTURES / "zh_tw_material_labels.png", "千锤百炼"),
        )
        for path, selected in samples:
            frame = _imread(path)
            height, width = frame.shape[:2]
            task = self.make_task(width, height)
            task.executor.frame = frame
            task.find_one = Mock(return_value=None)
            with self.subTest(path=path.name, region="page"):
                for group, page in COMMISSION_PAGES.items():
                    self.assertEqual(task.ui_page_appear(page), group == "daily_material")
                button = task._single_challenge_button(frame)
                self.assertIsNotNone(button)
                x, y = button.center()
                self.assertGreater(x / width, 0.84)
                self.assertAlmostEqual(y / height, 0.82 if path.name.startswith("ja_") else 0.73, delta=0.02)
            centers = []
            for stage, key in COMMISSION_NAME_KEYS["daily_material"].items():
                with self.subTest(path=path.name, stage=stage):
                    names = task.lang.commission.matchers_for_all_locales(key)
                    cards = task.ocr(match=names, box=task.box_of_screen(*COMMISSION_LABEL_BOX), frame=frame)
                    self.assertEqual(len(cards), 1)
                    centers.append(cards[0].center()[0])
                    title = task.ocr(match=names, box=task.box_of_screen(*COMMISSION_TITLE_BOX), frame=frame)
                    self.assertEqual(bool(title), stage == selected)
            self.assertEqual(centers, sorted(set(centers)))

    def test_issue_194_selects_visible_card_or_starts_selected_stage_without_scrolling(self):
        # 保留原图中的卡片、标题和单人挑战按钮。第三张卡片读作「千錘百錬」，标题读作「千錘百鍊」。
        frame = _imread(FIXTURES / "zh_tw_material_labels.png")
        for stage, center in (("银光闪闪", (331, 645)), ("结晶萃取", (612, 707)), ("千锤百炼", (1744, 789))):
            with self.subTest(stage=stage):
                task = self.make_task()
                task.config = {"选择委托": stage, "使用游戏内自动战斗": True}
                task.executor.frame = frame
                task.executor.next_frame.return_value = frame
                task.ui_ensure = Mock()
                task._ui_page_appear_in_frame = Mock(return_value=True)
                task._game_auto_combat_enabled = Mock(side_effect=[None, True])
                task._finish_commission = Mock()
                task.sleep = Mock()
                task.scroll = Mock(side_effect=AssertionError("三张卡片均可见，不应滚动"))
                task.click = Mock()
                task.run_once()
                task.click.assert_called_once()
                target = task.click.call_args.args[0]
                x, y = getattr(target, "box", target).center()
                self.assertAlmostEqual(x, center[0], delta=10)
                self.assertAlmostEqual(y, center[1], delta=10)

    def test_each_run_uses_the_current_account_stage_in_both_regions(self):
        task = self.make_task()
        task.ui_ensure = Mock()
        task._ui_page_appear_in_frame = Mock(return_value=True)
        task.sleep = Mock()
        task.click = Mock()
        task.find_button = Mock(return_value=None)
        task._single_challenge_button = Mock(return_value=Box(100, 100, 15, 10))
        task.find_one = lambda feature, frame: frame == "combat" and feature == FeatureList.auto_combat_setting
        task.is_loading_screen = Mock(return_value=False)
        task.loop = lambda timeout: iter(("list", "detail", "combat") if timeout == 120 else ("done",))
        task.detect_with_scroll = lambda detector, **_: task._resolve_detector(detector).detect("cards")
        task.ocr = lambda match, frame, **_: find_boxes_by_name(labels_by_frame[frame], match)
        for group, stage, label in (
            ("daily_boss", "凋零的挽歌", "凋落の挽歌"),
            ("daily_equipment", "长风之护", "大気の護り"),
        ):
            with self.subTest(stage=stage):
                target = Box(10, 20, 50, 10, name=label)
                other = Box(80, 20, 50, 10, name="銀の輝き")
                labels_by_frame = {"list": [other], "cards": [other, target], "detail": [target]}
                settings = {"CommissionDailyTask": {"选择委托": stage, "使用游戏内自动战斗": True}}
                task.click.reset_mock()
                with task.use_account(AccountScope("acc_00000000000a", "first", settings.get)):
                    task.run_once()
                task.ui_ensure.assert_called_with(COMMISSION_PAGES[group])
                self.assertEqual(task.click.call_count, 2)
                self.assertIs(task.click.call_args_list[0].args[0].box, target)
                self.assertEqual(task.config["选择委托"], "银光闪闪")
