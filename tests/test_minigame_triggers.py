"""通过小游戏触发入口回放截图，模拟取帧时间和输入反馈。"""

import json
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import cv2
import numpy as np
from ok import CaptureException
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.image.jenga_detector import JengaObservation, JengaPiece
from src.tasks.trigger.auto_minigame_task import AutoMinigameTask
from tests.test_super_queue_host import QueueFixture

FIXTURES = Path(__file__).parent / "fixtures"
TREASURE_FRAME = FIXTURES.parents[1] / "ok_templates" / "screenshot_20260917_232643.png"


def screenshot(name):
    frame = cv2.imread(str(FIXTURES / name))
    assert frame is not None, name
    return frame


class TestMinigameTriggers(QueueFixture):
    def setUp(self):
        super().setUp()
        self.executor.exit_event = threading.Event()
        self.executor.device_manager.hwnd_window = SimpleNamespace(hwnd=42)
        self.enterContext(patch("win32gui.GetForegroundWindow", return_value=42))

    def task_for(self, game, frame):
        executor = self.executor
        executor.nullable_frame.return_value = frame
        if game == "宝箱开锁":
            # ty: ignore[invalid-argument-type]  ok-script 3.0.27 FeatureSet.__init__ 漏标 str | None
            executor.feature_set = FeatureSet(debug=False, coco_json=None, **config["template_matching"])
            executor.device_manager.supported_ratio = 16 / 9
            executor.method.height, executor.method.width = frame.shape[:2]
        task = AutoMinigameTask(executor, self.app)
        task.config = {**task.default_config, game: True}
        task.enable()
        executor.interaction.reset_mock()
        task.ensure_in_front = Mock(side_effect=AssertionError("小游戏不应抢占前台"))
        return task

    def test_only_the_enabled_game_matching_the_frame_runs(self):
        chest = screenshot(TREASURE_FRAME)
        task = self.task_for("宝箱开锁", chest)
        dispatch = Mock()
        task._place_totems = dispatch.jenga
        task._play_song = dispatch.rhythm
        task._unlock_chest = dispatch.treasure
        task._play_kibo_pair = dispatch.kibo
        task.ocr = Mock(return_value=[SimpleNamespace(name="奇波好伙伴")])
        for game, frame, expected in (
            ("祖赞卡之梯", screenshot("jenga/new_hud.png"), call.jenga(42)),
            ("音游", screenshot("rhythm/blue_red.png"), call.rhythm(42)),
            ("宝箱开锁", chest, call.treasure(42)),
            ("奇波好伙伴", screenshot("kibo/kibo_full.jpg"), call.kibo(42)),
        ):
            task.executor.nullable_frame.return_value = frame
            for enabled in (False, True):
                with self.subTest(game=game, enabled=enabled):
                    task.config.update(dict.fromkeys(task.games, True))
                    task.config[game] = enabled
                    dispatch.reset_mock()
                    task.run()
                    self.assertEqual(dispatch.mock_calls, [expected] if enabled else [])

    def test_jenga_only_drops_in_the_predicted_window_and_retries_release(self):
        # 第 18 层的第一次可投放机会。调度延迟超过 15 ms 时不能补按。
        rows = json.loads((FIXTURES / "jenga/eighteenth_current_contact.json").read_text())["rows"]
        for late in (0.0, 0.020):
            with self.subTest(late=late), patch("src.tasks.trigger.auto_jenga_task.time") as clock:
                frame = screenshot("jenga/start.png")
                task = self.task_for("祖赞卡之梯", frame)
                device = task.executor.interaction
                device.send_key_up.side_effect = [False, True]
                clock.perf_counter.return_value = rows[0]["t"]
                samples = iter(enumerate(rows))

                def capture():
                    if clock.perf_counter.return_value >= 3.8:
                        return screenshot("jenga/complete.png")
                    index, row = next(samples)
                    clock.perf_counter.return_value = row["t"]
                    task.executor.method.frame_timestamp = row["t"] - row["age"]
                    data = row["obs"]
                    task._jenga_detector.detect.return_value = (
                        JengaObservation(*(JengaPiece(**data[k]) for k in ("held", "tower", "bird"))) if data else None
                    )
                    frame[0, 0] = index
                    return frame

                def advance(seconds):
                    clock.perf_counter.return_value += seconds + late

                task._jenga_detector.detect = Mock()
                task.next_frame = capture
                clock.sleep.side_effect = advance
                task.run()
                self.assertTrue(clock.sleep.called)
                pulse = [call.send_key_down("f", activate=False), call.send_key_up("f"), call.send_key_up("f")]
                self.assertEqual(device.method_calls, [] if late else pulse)

    def test_rhythm_never_replays_expired_notes_and_releases_a_hold_on_capture_loss(self):
        # 三帧实录仅保留轨道，补回同一玩法的固定说明图标。
        legend = screenshot("rhythm/blue_red.png")[650:800, 1835:1885]
        frames = [screenshot(f"rhythm/dark_blue_hold_{pos}.png") for pos in ("far", "middle", "near")]
        for frame in frames:
            frame[650:800, 1835:1885] = legend
        frames.append(screenshot("rhythm/hit_effect.png"))

        for arrival, hit in ((0.86, True), (1.02, False)):
            with (
                self.subTest(arrival=arrival),
                patch("src.tasks.trigger.auto_rhythm_task.time") as clock,
                patch("src.tasks.trigger.auto_rhythm_task.threading.Thread"),
            ):
                task = self.task_for("音游", frames[0])
                device = task.executor.interaction
                clock.perf_counter.return_value = 0.0
                samples = iter(zip((0.0, 0.250, 0.358, arrival), frames, strict=True))

                def capture():
                    sample = next(samples, None)
                    if sample is None:
                        device.send_key_up.assert_not_called()
                        raise CaptureException("lost capture")
                    device.send_key_down.assert_not_called()
                    at, image = sample
                    task.executor.method.frame_timestamp = clock.perf_counter.return_value = at
                    return image

                task.next_frame = Mock(side_effect=capture)
                task.run()
                self.assertEqual(task.next_frame.call_count, len(frames) + 1)
                expected = [call.send_key_down("a", activate=False), call.send_key_up("a")]
                self.assertEqual(device.method_calls, expected if hit else [])
                self.assertFalse(task._held_keys)

    def test_treasure_retries_a_visible_band_then_confirms_the_empty_track(self):
        frame = screenshot(TREASURE_FRAME)
        task = self.task_for("宝箱开锁", frame)
        task.config["画调试框"] = False
        key = frame[408:435, 1243:1264].copy()
        frame[408:435, 1243:1264] = 0
        remaining = [338, 578, 698]
        attempts = []
        now = 0.0
        closed = np.zeros_like(frame)

        def capture():
            if not remaining:
                return closed
            image = frame.copy()
            y = remaining[0]
            image[y - 13 : y + 14, 1243:1264] = key
            return image

        def click(box):
            self.assertEqual(box.center()[1], remaining[0])
            attempts.append((remaining[0], now))
            if len(attempts) > 2:  # 前两次点击被吞，条带仍然可见。
                box.crop_frame(frame)[:] = 0
                remaining.pop(0)

        def advance(seconds):
            nonlocal now
            now += seconds

        task.executor.nullable_frame.side_effect = capture
        task.next_frame = capture
        task.active_time = lambda: now
        task.sleep = advance
        task.click = click
        task.run()
        self.assertEqual([y for y, _ in attempts], [338, 338, 338, 578, 698])
        self.assertGreaterEqual(attempts[2][1] - attempts[0][1], 0.7)
        self.assertFalse(remaining)
        self.assertGreaterEqual(now - attempts[-1][1], 2.5)
        self.assertLess(now, 25)
        self.assertEqual(task._state, task.WAIT_TREASURE)
