"""Offline queue recovery using the game's saved screen and OCR fixtures."""

import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cv2
import numpy as np
from ok import Box, TaskDisabledException, WaitFailedException
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.core.base_game_task import BaseGameTask
from src.data.page import Page, PageNotFoundError
from src.interaction.game_interaction import GameInteraction
from src.interaction.mouse import InputFocusError
from src.route.navigation import RouteNavigationError
from src.super_queue.control import prepare_start
from src.super_queue.model import Plan
from src.tasks.queue_members import MemberSession, _panel_close_button, _panel_exit_button
from tests.test_home_fixtures import screen_executor
from tests.test_super_queue_host import QueueFixture


class QueueRecoveryCase(QueueFixture):
    """用真实页面图和模板回放队列成员交接，不向游戏发送输入。"""

    def setUp(self):
        super().setUp()
        self.now = 0.0
        self.host.active_time = lambda: self.now
        self.executor.exit_event = None
        self.executor.feature_set = FeatureSet(debug=False, coco_json="", **config["template_matching"])
        self.executor.method.width, self.executor.method.height = 1920, 1080
        self.executor.device_manager.supported_ratio = 16 / 9
        self.actions = []
        self.main = self.screen("screenshot_20260918_224930")
        self.detail = self.screen("screenshot_20261127_222930")
        self.blank = np.zeros_like(self.main)

    @staticmethod
    def screen(name):
        image = cv2.imread(str(Path(__file__).resolve().parents[1] / "ok_templates" / f"{name}.png"))
        assert image is not None
        return cv2.resize(image, (1920, 1080))

    def replay(self, task, timeline):
        del task.ensure_main
        task.check_resolution = Mock()
        task.once_sleep_time = 0.45
        task.sleep = Mock()
        task.ocr = Mock(return_value=[])
        task.map_panel_visible = Mock(return_value=False)
        task.back = Mock(side_effect=AssertionError("不能在未核实的页面返回"))
        frames = iter(timeline)

        def capture():
            self.now, frame = next(frames)
            if isinstance(frame, Exception):
                raise frame
            self.executor.frame = frame
            return frame

        def record(action, *args, **kwargs):
            self.actions.append((self.now, action.center() if isinstance(action, Box) else action, *args))
            return False

        self.executor.next_frame.side_effect = capture
        task.click = task.send_key = record

    def recovering_host(self):
        host = self.host
        host._load(Plan((self.member,), production=False))
        run = host.queue.acquire(self.member.id, time.time())
        host.queue_context = MemberSession(host, host.queue, run)
        return host

    def test_local_focus_recovery_observes_a_fresh_hud_without_executing_a_back_action(self):
        window = self.executor.device_manager.hwnd_window = SimpleNamespace(hwnd=42)
        device = self.executor.interaction = Mock(spec=GameInteraction, hwnd_window=window, has_held_inputs=False)
        self.child.queue_replay_safe = True
        self.child.run.side_effect = [InputFocusError("lost", hwnd=42), True]
        self.executor.next_frame.side_effect = [None, self.blank, self.main]
        self.host.is_loading_screen = Mock(return_value=False)
        self.host.map_panel_visible = Mock(return_value=False)
        self.host.ocr = Mock(return_value=[])
        self.executor.sleep.side_effect = lambda seconds: setattr(self, "now", self.now + seconds)
        prepare_start(self.host, Plan((replace(self.member, retries=0),), production=False, repeat=False))
        with patch("src.core.base_mixin.runtime_mixin.ensure_foreground", return_value=True):
            self.assertEqual(self.host.run().status, "completed")
        self.assertEqual(self.executor.next_frame.call_count, 3)
        self.assertEqual(self.child.run.call_count, 2)
        self.assertEqual(device.method_calls, [])

    def test_safe_member_retry_leaves_each_layer_and_waits_for_stable_hud(self):
        row = replace(self.member, retries=1, retry_interval=0)
        self.child.queue_replay_safe = True
        self.child.run.side_effect = [PageNotFoundError(), True]
        self.replay(
            self.child,
            [
                (0, self.main),
                (0.8, self.main),
                (1.6, self.main),
                (1.9, self.detail),  # 失败后仅检查牵绊升级，重试才允许逐层退出。
                (2, self.detail),
                (2.1, self.detail),
                (2.6, self.detail),
                (3.2, self.detail),
                (3.3, None),
                (3.4, self.blank),
                (3.9, self.screen("screenshot_20261213_010652")),
                (4.5, self.screen("screenshot_20261127_220754")),
                (5.1, self.screen("screenshot_20261127_221520")),
                (5.3, self.main),
                (6, self.main),
                (7, self.main),
            ],
        )
        prepare_start(self.host, Plan((row,), production=False, repeat=False))
        self.assertEqual(self.host.run().status, "completed")
        self.assertEqual(self.actions, [(at, "esc") for at in (2, 2.6, 3.2, 3.9, 4.5, 5.1)])
        self.assertEqual((self.child.run.call_count, self.now), (2, 7))
        self.assertEqual(self.host.snapshot.history[row.id].result, "done")
        self.assertIsNone(self.host.queue_context)
        self.assertNotIn("queue_context", vars(self.child))

    def test_next_task_relocates_close_and_skips_loading_empty_and_unknown_frames(self):
        child = self.child
        self.host._load(Plan((self.member,), production=False))
        shop = self.screen("screenshot_20261127_172905")
        confirm = self.screen("screenshot_20260925_124000")
        panel = self.screen("seed_shop_list")
        loading = shop.copy()
        child.is_loading_screen = lambda frame: frame is loading
        self.replay(
            child,
            [
                (0, shop),
                (0.4, shop),
                (0.5, shop),
                (1, shop),
                (1.1, None),
                (1.9, loading),
                (2, self.blank),
                (2.5, self.blank),
                (2.6, confirm),
                (3, confirm),
                (3.1, panel),
                (3.6, panel),
                (3.7, self.main),
                (4.6, self.main),
                (5.3, self.main),
            ],
        )
        self.host._run_member(self.host.queue.acquire(self.member.id, time.time()))
        self.assertEqual(self.actions, [(0.4, (1618, 339)), (1, (1618, 339)), (3.6, "esc")])
        child.run.assert_called_once()
        self.assertNotIn("queue_context", vars(child))

    def test_confirm_guard_takes_priority_over_visible_close_and_only_active_arrow_is_clicked(self):
        host = self.recovering_host()
        records = self.screen("screenshot_20260916_022346")
        # 登录记录遮罩下还可识别确认勾。即便能分辨前景的关闭叉，归位也不操作。
        self.assertEqual(_panel_close_button(host, records).center(), (1372, 243))
        self.assertTrue(host._main_prompt_visible(records))
        first = self.screen("screenshot_20261126_103132")
        last = self.screen("screenshot_20261126_103140")
        self.replay(
            host,
            [
                (0, records),
                (0.5, records),
                (1, first),
                (1.5, first),
                (2, last),
                (2.5, last),
                (3, self.main),
                (4, self.main),
                (5, self.main),
            ],
        )
        # 模拟末页的“关闭”文字暂时漏识，禁止继续翻页。
        host.ensure_main()
        self.assertEqual(self.actions, [(1.5, (1544, 486))])

    def test_protected_frames_never_reach_the_unknown_panel_handler(self):
        host = self.recovering_host()
        host.queue_context.recover_page = Mock(side_effect=AssertionError("保护帧不能请求退出"))
        screens = [
            None,
            self.blank,
            self.blank[:0],
            self.screen("loading_emblem"),
            self.screen("screenshot_20260924_233956"),
            self.screen("screenshot_20260924_235313"),
            self.screen("login_duplicate"),
            self.screen("0"),
            self.screen("screenshot_20260925_124000"),
        ]
        timeline = [(4 * i + dt, frame) for i, frame in enumerate(screens) for dt in (0, 0.4, 3.2)]
        self.replay(host, [*timeline, *((4 * len(screens) + dt, self.main) for dt in range(3))])
        host.ensure_main()
        self.assertFalse(self.actions)
        host.queue_context.recover_page.assert_not_called()

    def test_focus_recheck_cannot_accept_a_panel_behind_a_confirmation_prompt(self):
        host = self.recovering_host()
        host.queue_context.recover_page = Mock(side_effect=AssertionError("protected screen"))
        for name in ("screenshot_20260916_022346", "login_duplicate", "0", "screenshot_20260925_124000"):
            with self.subTest(name=name):
                self.assertFalse(host._known_screen(self.screen(name)))
        for frame in (None, self.blank, self.blank[:0]):
            self.assertFalse(host._known_screen(frame))
        self.assertTrue(host._known_screen(self.main))
        host.queue_context.recover_page.assert_not_called()

    def test_slow_exit_lookup_cannot_send_input_past_timeout(self):
        host = self.recovering_host()
        panel = self.screen("screenshot_20260917_105124")
        self.replay(host, [(0, panel), (0.5, panel)])

        def late_map_match(frame):
            self.now = 2.1
            return True

        host.map_panel_visible.side_effect = late_map_match
        with self.assertRaises(WaitFailedException):
            host.ensure_main(time_out=2)
        self.assertFalse(self.actions)
        with self.assertRaises(RouteNavigationError):
            host._inspect_frame(None)

    def test_result_panels_picker_inventory_and_map_use_their_own_exits(self):
        host = self.recovering_host()

        def fixture(name, x, y):
            frame = self.blank.copy()
            crop = cv2.imread(str(Path(__file__).parent / "fixtures" / name))
            assert crop is not None
            frame[y : y + crop.shape[0], x : x + crop.shape[1]] = crop
            return frame

        panels = [
            self.screen("home_hatch_result"),
            self.screen("screenshot_20261127_225433"),
            self.screen("screenshot_20260925_153427"),
            fixture("home_orders/ja_material_choice.jpg", 300, 246),
            fixture("home_orders/inventory.jpg", 167, 160),
            fixture("home_forge/equip_slot1_p1.webp", 167, 160),
            self.screen("screenshot_20260925_130033"),
            fixture("map/valley.webp", 548, 298),
            fixture("home_buildings/forge.png", 88, 420),
            fixture("home_buildings/orchard.png", 288, 264),
            fixture("home_buildings/bright_tin_mine.png", 288, 264),
        ]
        timeline = [(i + dt, frame) for i, frame in enumerate(panels) for dt in (0, 0.5)]
        self.replay(host, [*timeline, *((len(panels) + dt, self.main) for dt in range(3))])
        del host.map_panel_visible
        host._map_text = Mock(return_value=[])
        host.ensure_main()
        self.assertEqual(
            self.actions,
            [
                (0.5, 0.5, 0.93),
                (1.5, host.safe_box.center()),
                (2.5, host.safe_box.center()),
                (3.5, (1578, 284)),
                *((i + 0.5, "esc") for i in range(4, len(panels))),
            ],
        )

    def test_exit_label_requires_one_matching_button_and_skips_repeat_or_continue(self):
        executor = screen_executor()
        task = BaseGameTask(executor, self.app)
        japanese = cv2.imread(str(Path(__file__).parent / "fixtures/commission/ja_result_buttons.png"))
        assert japanese is not None
        for name, expected in (
            ("screenshot_20260925_001334", (1280, 943)),
            ("ja_result_buttons", (1280, 943)),
            ("screenshot_20261126_103140", (960, 864)),
            ("screenshot_20261126_103132", None),
            ("screenshot_20261217_230959", None),
        ):
            with self.subTest(name=name):
                frame = japanese if name == "ja_result_buttons" else self.screen(name)
                executor.frame = frame
                executor.method.height, executor.method.width = frame.shape[:2]
                button = _panel_exit_button(task, frame)
                if expected is None:
                    self.assertIsNone(button)
                else:
                    self.assertIsNotNone(button)
                    for actual, target in zip(button.center(), expected, strict=True):
                        self.assertAlmostEqual(actual, target, delta=5)

        with patch.object(task, "ocr", return_value=[Mock(), Mock()]):
            self.assertIsNone(_panel_exit_button(task, self.main))
        with (
            patch.object(task.lang.navigation, "matchers_for_all_locales", return_value=[]),
            patch.object(task, "ocr") as ocr,
        ):
            self.assertIsNone(_panel_exit_button(task, self.main))
            ocr.assert_not_called()

    def test_main_already_visible_and_back_disabled_do_not_send_inputs(self):
        host = self.recovering_host()
        popup = self.screen("screenshot_20261127_172905")
        self.replay(host, [(0, self.main), (0.8, self.main), (1.6, self.main), (2, popup), (3, popup), (4, self.main)])
        host.ensure_main()
        self.assertEqual(self.now, 1.6)
        host.ensure_main(esc=False)
        self.assertEqual(self.now, 4)
        self.assertFalse(self.actions)

    def test_missing_exit_never_confirms_or_backtracks_and_cancellation_propagates(self):
        host = self.recovering_host()
        # 只剩确认勾，没有可核实的关闭入口。超过未知页时限仍不能点确认或按返回。
        confirm = self.screen("screenshot_20260925_124000")
        confirm[:550] = 0
        self.replay(host, [(0, None), (0.1, self.blank), (0.2, confirm), (3.5, confirm), (4, confirm)])
        with self.assertRaises(WaitFailedException):
            host.ensure_main(time_out=4)
        self.assertFalse(self.actions)
        self.executor.next_frame.side_effect = [self.detail, TaskDisabledException()]
        with self.assertRaises(TaskDisabledException):
            host.ensure_main()
        self.assertEqual(self.actions, [(4, "esc")])
        self.assertFalse(host._logged_in)
        self.assertTrue(all(page.parent is None for page in Page.iter_pages()))
        with self.assertRaises(RouteNavigationError):
            host._inspect_frame(None)
