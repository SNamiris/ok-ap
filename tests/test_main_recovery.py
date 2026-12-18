import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import cv2
import numpy as np
from ok import TaskDisabledException, WaitFailedException
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.core.base_game_task import BaseGameTask
from src.data.page import PageNotFoundError, page_claim_popup, page_home, page_login, page_main, page_small_month_card
from src.image.bond_level_up import bond_level_up_visible

ROOT = Path(__file__).resolve().parents[1]


def bond_frame():
    # 720p 的牵绊 3 → 4，有「前往查看」按钮。只保留面板和关闭提示。
    frame = np.zeros((720, 1280, 3), np.uint8)
    frame[256:640, 576:976] = cv2.imread(str(ROOT / "tests/fixtures/login/bond_level_up.png"))
    return frame


class TestBondLevelUp(unittest.TestCase):
    def test_different_characters_levels_and_optional_view_button(self):
        # 牵绊 2 → 3 的实机整图没有跳转按钮。
        other = cv2.imread(str(ROOT / "ok_templates/screenshot_20260925_001303.png"))
        assert other is not None
        for frame in (bond_frame(), other):
            for size in ((1280, 720), (1920, 1080), (2560, 1440), (3840, 2160)):
                with self.subTest(size=size, source=frame.shape):
                    scaled = cv2.resize(frame, size)
                    self.assertTrue(bond_level_up_visible(scaled))
                    self.assertTrue(bond_level_up_visible(cv2.cvtColor(scaled, cv2.COLOR_BGR2BGRA)))

    def test_does_not_depend_on_chinese_labels(self):
        frame = bond_frame()
        frame[274:295, 610:775] = frame[274:295, 760:761]
        frame[300:] = 105
        cv2.putText(frame, "Bond", (616, 290), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1)
        cv2.putText(frame, "Tap anywhere to close", (555, 618), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (202, 202, 202), 1)
        self.assertTrue(bond_level_up_visible(frame))

    def test_incomplete_overlay_and_unrelated_rewards(self):
        self.assertFalse(bond_level_up_visible(None))
        for region, fill in ((np.s_[270:298], 0), (np.s_[275:294, 857:882], 0), (np.s_[598:625], 255)):
            frame = bond_frame()
            frame[region] = fill
            self.assertFalse(bond_level_up_visible(frame))
        for stamp in ("20260920_211647", "20260925_153427", "20260925_123947", "20261208_164835", "20260918_224930"):
            with self.subTest(image=stamp):
                frame = cv2.imread(str(ROOT / f"ok_templates/screenshot_{stamp}.png"))
                self.assertIsNotNone(frame)
                self.assertFalse(bond_level_up_visible(frame))


class TestMainRecovery(unittest.TestCase):
    def advance_time(self, timeout):
        self.now += timeout

    def navigation_task(self):
        executor = Mock(exit_event=None, pause_start=None)
        executor.method.width, executor.method.height = 1920, 1080
        executor.device_manager.supported_ratio = 16 / 9
        executor.feature_set.find_feature.return_value = []
        task = BaseGameTask(executor, Mock())
        task._logged_in = False
        task.check_resolution = Mock()
        task.info_set = Mock()
        task.tr = lambda message: message
        self.now = 0.0
        task.active_time = lambda: self.now
        task.sleep = self.advance_time
        task.is_loading_screen = lambda frame=None: False
        task.next_frame = object
        return task

    def loading_task(self):
        task = self.navigation_task()
        task.is_loading_screen = lambda frame=None: self.now < 40
        task._ui_page_appear_in_frame = lambda page, frame: page is page_main
        return task

    def test_login_can_load_for_more_than_thirty_seconds(self):
        task = self.loading_task()
        task.ensure_main()
        self.assertTrue(task._logged_in)
        self.assertGreaterEqual(self.now, 40)

    def test_shorter_caller_timeout_still_applies_during_loading(self):
        task = self.loading_task()
        with self.assertRaises(WaitFailedException):
            task.ensure_main(time_out=5)
        self.assertLess(self.now, 5.2)
        self.assertFalse(task._logged_in)

    def test_4k_main_hud_settles_without_opening_menu(self):
        # Issue #272 的两张 3840x2160 原图只保留右上角色按钮及周围背景，按原坐标回放。
        templates = FeatureSet(debug=False, coco_json="", **config["template_matching"])
        for name in ("main_4k_1640.png", "main_4k_1645.png"):
            with self.subTest(name=name):
                hud = cv2.imread(str(Path(__file__).parent / "fixtures" / "login" / name))
                self.assertIsNotNone(hud)
                frame = np.zeros((2160, 3840, 3), np.uint8)
                frame[48:128, 3664:3760] = hud
                executor = Mock(feature_set=templates, frame=frame, exit_event=None)
                executor.method.width, executor.method.height = 3840, 2160
                executor.device_manager.supported_ratio = 16 / 9
                task = self.navigation_task()
                task._executor = executor
                task.next_frame = Mock(return_value=frame)
                task.back = Mock()
                task.send_key = Mock()

                task.ensure_main(time_out=5)

                self.assertTrue(task._logged_in)
                task.back.assert_not_called()
                task.send_key.assert_not_called()

    def replay_login(self, timeline):
        task = self.navigation_task()
        frames = iter(timeline)
        visible = None

        def next_frame():
            nonlocal visible
            self.now, visible = next(frames)
            return object()

        task.next_frame = next_frame
        task.is_loading_screen = lambda frame: visible == "loading"
        task._ui_page_appear_in_frame = lambda page, frame: page is visible
        task.box_of_screen = lambda *bounds: bounds
        clicked = []
        task.click = Mock(side_effect=lambda box: clicked.append(visible))
        task.back = Mock()
        task.ensure_main()
        task.back.assert_not_called()
        self.assertTrue(task._logged_in)
        return clicked

    def test_login_waits_through_both_brief_main_screens(self):
        clicked = self.replay_login(
            [
                (0, page_login),
                (2, "loading"),
                (54, page_main),
                (54.8, page_main),
                (55, page_small_month_card),
                (57, page_small_month_card),
                (59, None),
                (61, page_main),
                (63, page_main),
                (64, page_claim_popup),
                (66, page_main),
                (66.8, page_main),
                (67.6, page_main),
            ]
        )
        self.assertEqual(clicked, [page_login, page_small_month_card, page_small_month_card, page_claim_popup])
        self.assertEqual(self.now, 67.6)

    def test_card_may_have_disappeared_before_detection(self):
        clicked = self.replay_login(
            [
                (0, page_main),
                (0.5, None),
                (1, page_claim_popup),
                (3, page_main),
                (3.8, page_main),
                (4.6, page_main),
            ]
        )
        self.assertEqual(clicked, [page_claim_popup])
        self.assertEqual(self.now, 4.6)

    def test_login_without_card_needs_no_reward_click(self):
        clicked = self.replay_login(
            [
                (0, page_login),
                (2, "loading"),
                (20, page_main),
                (20.8, page_main),
                (21.6, page_main),
            ]
        )
        self.assertEqual(clicked, [page_login])

    def test_capture_gap_can_skip_the_entire_animation(self):
        clicked = self.replay_login(
            [
                (0, page_main),
                (0.6, page_main),
                (8, page_main),
                (8.4, page_claim_popup),
                (10, page_main),
                (10.8, page_main),
                (11.6, page_main),
            ]
        )
        self.assertEqual(clicked, [page_claim_popup])

    def test_persistent_card_retries_until_active_timeout(self):
        task = self.navigation_task()
        task.is_loading_screen = lambda frame=None: False
        task._ui_page_appear_in_frame = lambda page, frame: page is page_small_month_card
        task.box_of_screen = Mock()
        task.click = Mock()
        task.back = Mock()
        with self.assertRaises(WaitFailedException):
            task.ensure_main(time_out=6)
        self.assertEqual(task.click.call_count, 4)
        task.back.assert_not_called()
        self.assertFalse(task._logged_in)

    def test_bond_over_main_retries_only_on_fresh_visible_frames(self):
        task = self.navigation_task()
        task._logged_in = True
        panel = bond_frame()
        main = object()
        loading = panel.copy()
        task.is_loading_screen = lambda frame: frame is loading
        task._ui_page_appear_in_frame = lambda page, frame: page is page_main and (frame is panel or frame is main)
        task.box_of_screen = lambda *bounds: bounds
        frames = iter(
            [
                (0, panel),
                (0.2, panel),
                (0.6, panel),
                (1.2, panel),
                (2, None),
                (3, loading),
                (4, object()),
                (5, main),
                (5.8, main),
                (6.6, main),
            ]
        )

        def next_frame():
            self.now, frame = next(frames)
            return frame

        task.next_frame = next_frame
        clicks = []
        task.click = lambda box: clicks.append((self.now, box))
        task.ensure_main()
        self.assertEqual(clicks, [(t, task.safe_box) for t in (0, 0.6, 1.2)])
        self.assertEqual(self.now, 6.6)

    def test_bond_blocks_non_main_shortcut_and_can_chain_into_a_reward(self):
        task = self.navigation_task()
        panel = bond_frame()
        task.next_frame = Mock(side_effect=[panel, panel, page_home])
        task._ui_page_appear_in_frame = lambda page, frame: page is page_home
        task.box_of_screen = lambda *bounds: bounds
        task.click = Mock()
        self.assertTrue(task.ui_ensure(page_home))
        task.click.assert_called_once_with(task.safe_box)
        self.assertEqual(task.next_frame.call_count, 3)

        task.next_frame = Mock(side_effect=[panel, page_claim_popup, page_main])
        task._ui_page_appear_in_frame = lambda page, frame: page is frame
        task._logged_in = True
        self.now += 1
        task.ensure_main()
        self.assertEqual(task.click.call_count, 3)

    def test_bond_timeout_and_cancellation(self):
        task = self.navigation_task()
        panel = bond_frame()
        task.next_frame = Mock(return_value=panel)
        task.box_of_screen = lambda *bounds: bounds
        task.click = Mock()
        with self.assertRaises(WaitFailedException):
            task.ensure_main(time_out=1.2)
        self.assertEqual(task.click.call_count, 3)
        self.now += 1
        task.next_frame.side_effect = [panel, TaskDisabledException()]
        with self.assertRaises(TaskDisabledException):
            task.ensure_main()
        self.assertEqual(task.click.call_count, 4)

    def test_bond_appearing_during_unknown_page_recovery_preempts_login(self):
        task = self.navigation_task()
        task.ui_ensure = Mock(side_effect=[PageNotFoundError(), True])
        task.next_frame = Mock(return_value=bond_frame())
        task.box_of_screen = lambda *bounds: bounds
        task.click = Mock()
        task.handle_login = Mock(return_value=False)
        task.ensure_main()
        task.click.assert_called_once_with(task.safe_box)
        task.handle_login.assert_not_called()
        self.assertEqual(task.ui_ensure.call_count, 2)

    def test_popup_retry_uses_remaining_active_time(self):
        task = self.navigation_task()
        task.ui_ensure = Mock(side_effect=[PageNotFoundError(), True])
        task.handle_login = Mock(return_value=True)
        task.ensure_main(time_out=600)
        self.assertEqual(
            task.ui_ensure.call_args_list,
            [
                call(page_main, time_out=600),
                call(page_main, time_out=600 - task.once_sleep_time),
            ],
        )

    def test_cancelled_navigation_does_not_mark_logged_in(self):
        task = self.navigation_task()
        task.ui_ensure = Mock(return_value=False)
        with self.assertRaises(TaskDisabledException):
            task.ensure_main()
        self.assertFalse(task._logged_in)

    def test_unknown_confirmation_is_not_clicked_or_dismissed(self):
        task = self.navigation_task()
        task.ui_ensure = Mock(side_effect=PageNotFoundError())
        task.next_frame = Mock(return_value=bond_frame())
        task._main_prompt_visible = Mock(return_value=True)
        task.click = Mock()
        task.handle_login = Mock()
        task.handle_claim_popup = Mock()
        task.back = Mock()
        self.assertFalse(task._ensure_main(True))
        task.click.assert_not_called()
        task.handle_login.assert_not_called()
        task.handle_claim_popup.assert_not_called()
        task.back.assert_not_called()

    def test_new_frame_without_unknown_history_only_uses_explicit_close(self):
        task = self.navigation_task()
        task.ui_ensure = Mock(side_effect=PageNotFoundError())
        task.handle_login = Mock(return_value=False)
        task.handle_claim_popup = Mock(return_value=False)
        task.sleep = Mock()
        task.back = Mock()
        task.find_one = Mock(side_effect=[None, object()])
        self.assertFalse(task._ensure_main(True))
        task.back.assert_not_called()
        self.assertFalse(task._ensure_main(True))
        task.back.assert_called_once_with()

    def fullscreen_task(self):
        # F1 活动与建筑详情共用右上角四瓣叉，原 close_button 在屏幕中部。
        panel = cv2.imread(str(ROOT / "ok_templates/screenshot_20261127_222930.png"))
        assert panel is not None
        task = self.navigation_task()
        task.find_one = Mock(return_value=None)
        task.handle_login = Mock(return_value=False)
        task._ui_page_appear_in_frame = lambda page, frame: page is page_main and frame is page_main
        return task, panel

    def test_fullscreen_close_requires_permission_and_a_visible_exit_on_the_fresh_frame(self):
        task, panel = self.fullscreen_task()
        loading = panel.copy()
        task.is_loading_screen = lambda frame: frame is loading
        task.ui_ensure = Mock(side_effect=PageNotFoundError())
        task.back = Mock()
        task.next_frame = Mock(side_effect=[panel, None, loading, panel // 8, np.zeros_like(panel)])

        # 不允许返回、转场、残影和退出入口消失时均不应发送输入。
        self.assertFalse(task._ensure_main(False))
        for _ in range(4):
            self.assertFalse(task._ensure_main(True))
        task.back.assert_not_called()

    def test_fullscreen_close_rechecks_each_frame_and_waits_for_main(self):
        # 前两次按键被吞，第三次后切页有延迟。始终使用新帧确认主界面。
        task, panel = self.fullscreen_task()
        blank = np.zeros_like(panel)
        actions = []
        task.back = lambda: actions.append(self.now)

        def next_frame():
            if len(actions) < 3:
                return panel
            return blank if self.now < actions[-1] + 1.8 else page_main

        task.next_frame = next_frame
        task.ensure_main(time_out=22)
        self.assertEqual(len(actions), 3)
        self.assertTrue(task._logged_in)
        self.assertGreaterEqual(self.now - actions[-1], 1.8 + task.LOGIN_MAIN_STABLE_SECONDS)


class TestUnknownPageEscape(unittest.TestCase):
    """回放真实画面，使用原有页面图、战斗检测和模板，只替换取帧、时钟与输入。"""

    @staticmethod
    def screen(name):
        frame = cv2.imread(str(ROOT / "ok_templates" / f"{name}.png"))
        assert frame is not None
        return frame

    @classmethod
    def setUpClass(cls):
        cls.templates = FeatureSet(debug=False, coco_json="", **config["template_matching"])
        # 建筑管理页只有右上角弯箭头，既不在页面图里，也没有四瓣叉。
        cls.unknown = cls.screen("screenshot_20261213_010652")
        cls.main = cls.screen("screenshot_20260918_224930")

    def setUp(self):
        self.backs = []

    def task(self, host=None):
        executor = Mock(feature_set=self.templates, exit_event=None, pause_start=None)
        executor.method.width, executor.method.height = 1920, 1080
        executor.device_manager.supported_ratio = 16 / 9
        task = BaseGameTask(executor, Mock())
        if host is not None:
            vars(task)["queue_context"] = SimpleNamespace(host=host, check=Mock())
        task.check_resolution = task.info_set = task.sleep = Mock()
        task.active_time = lambda: self.now
        task.back = Mock(side_effect=lambda: self.backs.append(self.now))
        task.click = task.send_key = Mock(side_effect=AssertionError("不应点击或执行其他按键"))
        return task

    def replay(self, task, frames, **kwargs):
        self.now = 0
        sequence = iter(frames)

        def next_frame():
            self.now, frame = next(sequence)
            if isinstance(frame, Exception):
                raise frame
            task.executor.frame = frame
            return frame

        task.next_frame = next_frame
        task.ensure_main(**kwargs)
        self.assertTrue(task._logged_in)

    def main_frames(self, at):
        return [(at + delay, self.main) for delay in (0, 0.8, 1.6)]

    def test_unknown_page_tries_once_even_after_lost_input_and_delayed_transition(self):
        frames = [(t, self.unknown) for t in (0, 2.9, 3.1, 3.2, 6.4, 7, 10.1)]
        self.replay(self.task(), [*frames, *self.main_frames(11)])
        self.assertEqual(self.backs, [3.1])
        self.assertEqual(self.now, 12.6)

    def test_visible_exit_takes_priority_and_does_not_spend_the_unknown_attempt(self):
        close = self.screen("screenshot_20261127_222930")
        self.replay(
            self.task(),
            [(0, close), (3.1, close), (5, self.unknown), (8.1, self.unknown), *self.main_frames(9)],
        )
        self.assertEqual(self.backs, [3.1, 8.1])

    def test_protected_frames_restart_the_three_seconds(self):
        for name in (
            "loading_emblem",
            "screenshot_20260924_233956",  # 无血条，自动战斗未开启
            "screenshot_20260924_235313",  # 战斗托管中
            "login_duplicate",
            "0",  # 同时带确认勾和取消叉
            "screenshot_20260915_215005",
            "screenshot_20260925_124000",
        ):
            with self.subTest(name=name):
                protected = self.screen(name)
                self.backs.clear()
                self.replay(
                    self.task(),
                    [
                        (0, self.unknown),
                        (2.9, protected),
                        (6.2, protected),
                        (7, self.unknown),
                        (9.9, self.unknown),
                        (10.1, self.unknown),
                        *self.main_frames(11),
                    ],
                )
                self.assertEqual(self.backs, [10.1])

    def test_esc_does_not_confirm_the_resulting_dialog_or_press_again(self):
        dialog = self.screen("0")
        self.replay(
            self.task(),
            [
                (0, self.unknown),
                (3.1, self.unknown),
                (3.2, dialog),
                (7, dialog),
                (8, self.unknown),
                (11.2, self.unknown),
                *self.main_frames(12),
            ],
        )
        self.assertEqual(self.backs, [3.1])

    def test_back_disabled_or_main_appears_at_deadline(self):
        self.replay(self.task(), [(0, self.unknown), (3.2, self.unknown), *self.main_frames(4)], esc=False)
        self.replay(self.task(), [(0, self.unknown), (2.9, self.unknown), *self.main_frames(3.1)])
        self.assertEqual(self.backs, [])

    def test_capture_returning_after_caller_deadline_cannot_trigger_escape(self):
        with self.assertRaisesRegex(RuntimeError, "Failed to ensure main"):
            self.replay(self.task(), [(0, self.unknown), (3.1, self.unknown)], time_out=2)
        self.assertEqual(self.backs, [])

    def test_blank_frames_enemy_bar_and_world_without_character_button_never_receive_esc(self):
        battle = self.unknown.copy()
        bar = cv2.imread(str(ROOT / "tests/fixtures/combat/boss_bar.png"))
        assert bar is not None
        battle[82 : 82 + bar.shape[0], 643 : 643 + bar.shape[1]] = bar
        world = self.main.copy()
        world[24:72, 1830:1876] = 0
        for frame in (None, np.zeros_like(self.main), self.unknown // 8, battle, world):
            self.replay(self.task(), [(0, frame), (3.2, frame), *self.main_frames(4)])
        self.assertEqual(self.backs, [])

    def test_retry_and_next_member_share_one_attempt_until_main_or_a_new_run(self):
        host = self.task()
        host.execution_id = "first"
        stalled = [(0, self.unknown), (3.1, self.unknown), (3.2, self.unknown), (5.1, self.unknown)]
        for _ in range(2):
            with self.assertRaises(WaitFailedException):
                self.replay(self.task(host), stalled, time_out=5)
        self.assertEqual(self.backs, [3.1])
        self.replay(self.task(host), [*stalled, *self.main_frames(6)])
        self.assertEqual(self.backs, [3.1])
        with self.assertRaises(TaskDisabledException):
            self.replay(self.task(host), [*stalled, (6, TaskDisabledException())])
        self.assertEqual(self.backs, [3.1, 3.1])
        host.execution_id = "next"
        self.replay(self.task(host), [*stalled, *self.main_frames(6)])
        self.assertEqual(self.backs, [3.1] * 3)
