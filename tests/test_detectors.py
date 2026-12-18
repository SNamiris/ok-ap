"""单帧识别器、滚动和点击适配测试。"""

import unittest
from typing import Any, cast

import numpy as np
from ok import Box

from src.core.base_game_task import BaseGameTask
from src.core.base_mixin.framework_override_mixin import FrameworkOverrideMixin
from src.core.detector import (
    SOURCE_BUTTON,
    SOURCE_OCR,
    SOURCE_TEMPLATE,
    SOURCE_YOLO,
    BlindPointDetector,
    ButtonDetectorAdapter,
    Hit,
    InvertedDetector,
    MultiBoxDetector,
    OcrDetector,
    PredicateDetector,
    TemplateDetector,
    YoloDetector,
)


class FakeTask(BaseGameTask):
    """记录调用参数并返回预设的单帧结果。"""

    def __init__(self):
        self.now = 0.0
        self.frames = []  # 依次返回的帧；耗尽后重复最后一帧
        self.frame_index = 0
        self.calls = []  # 记录 (方法名, 参数)
        self.logs = []

        self.find_feature_result = None
        self.find_one_result = None
        self.yolo_result = []
        self.ocr_result = []
        self.find_button_result = None

    # ── 框架交互 stub ──

    def loop(
        self,
        time_out: float = 10.0,
        yield_frame: bool = True,
        raise_if_time_out: bool | Exception | type[Exception] = True,
    ):
        return BaseGameTask.loop(cast(Any, self), time_out, yield_frame, raise_if_time_out)

    def detect_with_scroll(self, *args, **kwargs):
        return BaseGameTask.detect_with_scroll(cast(Any, self), *args, **kwargs)

    def scroll(self, x, y, count, after_sleep=0, *, step=0, step_sleep=0.0):
        del step, step_sleep
        self.calls.append(("scroll", (x, y, count)))
        if after_sleep:
            self.sleep(after_sleep)

    def next_frame(self):
        if not self.frames:
            return None
        index = min(self.frame_index, len(self.frames) - 1)
        frame = self.frames[index]
        self.frame_index += 1
        return frame

    def active_time(self):
        return self.now

    def sleep(self, timeout):
        self.now += timeout

    def log_info(self, message, notify=False, images=None, screenshot=False):
        self.logs.append(str(message))

    def log_warning(self, message, notify=False, images=None, screenshot=False):
        self.logs.append(str(message))

    def draw_boxes(self, *args, **kwargs):
        pass

    def width(self):
        return 1920

    # ── 识别 stub ──

    def find_feature(self, *args, **kwargs):
        self.calls.append(("find_feature", kwargs))
        return self.find_feature_result

    def find_one(self, *args, **kwargs):
        self.calls.append(("find_one", kwargs))
        return self.find_one_result

    def yolo_detect(self, *args, **kwargs):
        self.calls.append(("yolo_detect", kwargs))
        return list(self.yolo_result)

    def ocr(self, *args, **kwargs):
        self.calls.append(("ocr", kwargs))
        return list(self.ocr_result)

    def find_button(self, box, *args, **kwargs):
        self.calls.append(("find_button", {"box": box, **kwargs}))
        return self.find_button_result


def box(x, y, w=10, h=10, conf=1.0, name=None):
    return Box(x, y, w, h, confidence=conf, name=name)


# ── 识别层 ──────────────────────────────────────────────────


class TestHit(unittest.TestCase):
    def test_truthy_and_fields(self):
        hit = Hit(box=box(1, 2), source=SOURCE_TEMPLATE)
        self.assertTrue(hit)
        self.assertEqual(hit.source, SOURCE_TEMPLATE)
        self.assertEqual(hit.confidence, 1.0)
        self.assertEqual(hit.text, "")

    def test_from_box_reads_confidence(self):
        source_box = box(0, 0, conf=0.75)
        hit = Hit.from_box(source_box, source=SOURCE_YOLO)
        self.assertAlmostEqual(hit.confidence, 0.75)
        self.assertIs(hit.raw, source_box)

    def test_from_box_explicit_confidence_wins(self):
        hit = Hit.from_box(box(0, 0, conf=0.2), confidence=0.9)
        self.assertAlmostEqual(hit.confidence, 0.9)

    def test_from_box_tolerates_missing_confidence(self):
        class Bare:
            x, y, width, height = 0, 0, 1, 1

        hit = Hit.from_box(Bare())
        self.assertEqual(hit.confidence, 1.0)


class TestTemplateDetector(unittest.TestCase):
    def setUp(self):
        self.task = FakeTask()

    def test_miss_returns_none(self):
        self.task.find_feature_result = None
        detector = TemplateDetector("f")
        self.task._resolve_detector(detector)
        self.assertIsNone(detector.detect(object()))

    def test_hit_normalized(self):
        self.task.find_feature_result = box(5, 5, conf=0.8)
        detector = TemplateDetector("f")
        self.task._resolve_detector(detector)
        hit = detector.detect(object())
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit.source, SOURCE_TEMPLATE)
        self.assertAlmostEqual(hit.confidence, 0.8)

    def test_frame_is_forwarded_not_reacquired(self):
        """判据必须用传入的 frame，不得自行取帧。"""
        sentinel = object()
        detector = TemplateDetector("f", box=box(0, 0))
        self.task._resolve_detector(detector)
        detector.detect(sentinel)
        call = next(c for c in self.task.calls if c[0] == "find_feature")
        self.assertIs(call[1]["frame"], sentinel)

    def test_variance_defaults_applied_when_zero(self):
        """find_feature 不传 box 时默认 variance 要生效，否则搜不到移动图标。"""
        detector = TemplateDetector("f")
        self.task._resolve_detector(detector)
        detector.detect(object())
        call = next(c for c in self.task.calls if c[0] == "find_feature")
        self.assertGreater(call[1]["horizontal_variance"], 0)
        self.assertGreater(call[1]["vertical_variance"], 0)

    def test_find_one_mode(self):
        self.task.find_one_result = box(1, 1)
        detector = TemplateDetector("f", use_find_one=True)
        self.task._resolve_detector(detector)
        detector.detect(object())
        self.assertEqual(self.task.calls[-1][0], "find_one")

    def test_attach_is_idempotent(self):
        detector = TemplateDetector("f")
        self.task._resolve_detector(detector)
        first = detector._task
        self.task._resolve_detector(detector)
        self.assertIs(detector._task, first)


class TestYoloDetector(unittest.TestCase):
    def setUp(self):
        self.task = FakeTask()

    def test_picks_max_conf_by_default(self):
        self.task.yolo_result = [box(0, 0, conf=0.5), box(50, 50, conf=0.9)]
        detector = YoloDetector("t")
        self.task._resolve_detector(detector)
        hit = detector.detect(object())
        assert hit is not None
        self.assertEqual(hit.box.x, 50)
        self.assertEqual(hit.source, SOURCE_YOLO)

    def test_pick_first(self):
        self.task.yolo_result = [box(0, 0, conf=0.5), box(50, 50, conf=0.9)]
        detector = YoloDetector("t", pick="first")
        self.task._resolve_detector(detector)
        hit = detector.detect(object())
        assert hit is not None
        self.assertEqual(hit.box.x, 0)

    def test_pick_leftmost(self):
        self.task.yolo_result = [box(80, 0), box(20, 0), box(50, 0)]
        detector = YoloDetector("t", pick="leftmost")
        self.task._resolve_detector(detector)
        hit = detector.detect(object())
        assert hit is not None
        self.assertEqual(hit.box.x, 20)

    def test_pick_topmost(self):
        self.task.yolo_result = [box(0, 80), box(0, 20), box(0, 50)]
        detector = YoloDetector("t", pick="topmost")
        self.task._resolve_detector(detector)
        hit = detector.detect(object())
        assert hit is not None
        self.assertEqual(hit.box.y, 20)

    def test_pick_center_uses_box_anchor(self):
        # 搜索区域中心在 (500,500)；候选里 (495,495) 比 (10,10) 更近
        self.task.yolo_result = [box(10, 10, 10, 10), box(490, 490, 10, 10)]
        detector = YoloDetector("t", box=box(0, 0, 1000, 1000), pick="center")
        self.task._resolve_detector(detector)
        hit = detector.detect(object())
        assert hit is not None
        self.assertEqual(hit.box.x, 490)

    def test_empty_result(self):
        self.task.yolo_result = []
        detector = YoloDetector("t")
        self.task._resolve_detector(detector)
        self.assertIsNone(detector.detect(object()))

    def test_invalid_pick_rejected(self):
        with self.assertRaises(ValueError):
            YoloDetector("t", pick="nonsense")


class TestOcrDetector(unittest.TestCase):
    def setUp(self):
        self.task = FakeTask()

    def test_hit_carries_text_and_raw(self):
        result_box = box(3, 4)
        result_box.name = "确认"
        self.task.ocr_result = [result_box]
        detector = OcrDetector("确认")
        self.task._resolve_detector(detector)
        hit = detector.detect(object())
        assert hit is not None
        self.assertEqual(hit.source, SOURCE_OCR)
        self.assertEqual(hit.text, "确认")
        self.assertEqual(hit.raw, [result_box])

    def test_miss_on_empty_list(self):
        self.task.ocr_result = []
        detector = OcrDetector("确认")
        self.task._resolve_detector(detector)
        self.assertIsNone(detector.detect(object()))

    def test_first_pick_is_default(self):
        self.task.ocr_result = [box(1, 1, conf=0.99), box(9, 9, conf=0.1)]
        detector = OcrDetector("x")
        self.task._resolve_detector(detector)
        hit = detector.detect(object())
        assert hit is not None
        self.assertEqual(hit.box.x, 1)

    def test_region_params_forwarded(self):
        detector = OcrDetector("x", x=0.1, y=0.2, to_x=0.3, to_y=0.4, lib="paddleocr")
        self.task._resolve_detector(detector)
        detector.detect(object())
        call = next(c for c in self.task.calls if c[0] == "ocr")[1]
        self.assertEqual(call["lib"], "paddleocr")
        self.assertAlmostEqual(call["to_y"], 0.4)

    def test_name_from_regex(self):
        import re

        self.assertEqual(OcrDetector(re.compile(r"第\d+页")).name, r"第\d+页")

    def test_invalid_pick_rejected(self):
        """非法 pick 应在构造时立刻报错，而不是等到运行时静默取错候选。"""
        with self.assertRaises(ValueError):
            OcrDetector("x", pick="last")  # 曾有 docstring 误写 PICK_LAST，实际不存在

    def test_topmost_pick(self):
        from src.core.detector.ocr_detector import PICK_TOPMOST

        self.task.ocr_result = [box(1, 90), box(9, 20)]
        detector = OcrDetector("x", pick=PICK_TOPMOST)
        self.task._resolve_detector(detector)
        hit = detector.detect(object())
        assert hit is not None
        self.assertEqual(hit.box.y, 20)


class TestButtonDetectorAdapter(unittest.TestCase):
    def setUp(self):
        self.task = FakeTask()

    def test_hit(self):
        self.task.find_button_result = box(7, 7)
        adapter = ButtonDetectorAdapter(box=box(0, 0, 100, 40))
        self.task._resolve_detector(adapter)
        hit = adapter.detect(object())
        assert hit is not None
        self.assertEqual(hit.source, SOURCE_BUTTON)

    def test_thresholds_forwarded(self):
        sentinel = object()
        adapter = ButtonDetectorAdapter(box=box(0, 0), thresholds=sentinel)
        self.task._resolve_detector(adapter)
        adapter.detect(object())
        call = next(c for c in self.task.calls if c[0] == "find_button")[1]
        self.assertIs(call["thresholds"], sentinel)

    def test_miss(self):
        self.task.find_button_result = None
        adapter = ButtonDetectorAdapter(box=box(0, 0))
        self.task._resolve_detector(adapter)
        self.assertIsNone(adapter.detect(object()))


class TestCombinators(unittest.TestCase):
    def setUp(self):
        self.task = FakeTask()

    def test_multibox_returns_first_hit(self):
        hits = []

        def make(value):
            def predicate(frame):
                hits.append(value)
                return box(value, value) if value else None

            return PredicateDetector(predicate, name=str(value))

        combo = MultiBoxDetector([make(None), make(5), make(9)])
        self.task._resolve_detector(combo)
        hit = combo.detect(object())
        assert hit is not None
        self.assertEqual(hit.box.x, 5)
        self.assertEqual(hits, [None, 5])  # 命中即停，第三项未执行

    def test_multibox_all_miss(self):
        combo = MultiBoxDetector(
            [
                PredicateDetector(lambda f: None, name="a"),
                PredicateDetector(lambda f: None, name="b"),
            ]
        )
        self.task._resolve_detector(combo)
        self.assertIsNone(combo.detect(object()))

    def test_multibox_rejects_empty(self):
        with self.assertRaises(ValueError):
            MultiBoxDetector([])

    def test_multibox_attaches_inner_detectors(self):
        inner = TemplateDetector("f")
        combo = MultiBoxDetector([inner])
        self.task._resolve_detector(combo)
        self.assertIs(inner._task, self.task)

    def test_inverted_detector(self):
        inner = PredicateDetector(lambda f: box(1, 1) if f == "present" else None)
        inverted = InvertedDetector(inner, box=box(2, 2))
        self.task._resolve_detector(inverted)
        self.assertIsNone(inverted.detect("present"))
        self.assertIsNotNone(inverted.detect("absent"))

    def test_inverted_hit_source_reflects_inner_name(self):
        """取反命中的 source 应带原判据名，而不是裸的前缀。

        detector 上没有 ``source`` 属性（那是 Hit 的字段），早期实现
        ``getattr(self._detector, 'source', '')`` 恒为空 → source 永远是 'not'。
        """
        inner = PredicateDetector(lambda f: None, name="band_gone")
        inverted = InvertedDetector(inner, box=box(2, 2))
        hit = inverted.detect(object())
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit.source, "not_band_gone")

    def test_inverted_without_box_never_hits(self):
        """取反判据无法推出点击目标，未给 box 时不应命中。"""
        inner = PredicateDetector(lambda f: None)
        inverted = InvertedDetector(inner)
        self.task._resolve_detector(inverted)
        self.assertIsNone(inverted.detect(object()))

    def test_blind_point_always_hits(self):
        blind = BlindPointDetector(900, 540)
        hit = blind.detect(object())
        assert hit is not None
        self.assertEqual((hit.box.x, hit.box.y), (900, 540))

    def test_predicate_bool_with_box(self):
        target = box(3, 3)
        detector = PredicateDetector(lambda f: True, box=target)
        self.task._resolve_detector(detector)
        hit = detector.detect(object())
        assert hit is not None
        self.assertEqual(hit.box, target)

    def test_predicate_bool_without_box_misses(self):
        detector = PredicateDetector(lambda f: True)
        self.task._resolve_detector(detector)
        self.assertIsNone(detector.detect(object()))


class TestScrollDelay(unittest.TestCase):
    def test_scroll_waits_after_operation(self):
        from unittest.mock import patch

        calls = []

        class MockBaseTask:
            def scroll(self, x, y, count):
                calls.append(("scroll", x, y, count))

        class Task(FrameworkOverrideMixin, MockBaseTask):
            def get_game_hwnd(self):
                return 1

            def sleep(self, timeout):
                calls.append(("sleep", timeout))

        def run_at_window(_hwnd, func, _x, _y, _wait, *args):
            func(*args)

        with patch("src.core.base_mixin.framework_override_mixin.run_at_window_pos", side_effect=run_at_window):
            Task().scroll(10, 20, -3, after_sleep=0.42)
        self.assertEqual(calls, [("scroll", 10, 20, -3), ("sleep", 0.42)])

    def test_scroll_relative_coordinates_route_once_through_run_at_window_pos(self):
        from unittest.mock import patch

        calls = []

        class MockBaseTask:
            width = 1920
            height = 1080

            def scroll(self, x, y, count):
                calls.append(("scroll", x, y, count))

            def scroll_relative(self, x, y, count):
                self.scroll(int(self.width * x), int(self.height * y), count)

        class Task(FrameworkOverrideMixin, MockBaseTask):
            def get_game_hwnd(self):
                return 1

            def sleep(self, timeout):
                calls.append(("sleep", timeout))

        run_count = 0

        def run_at_window(_hwnd, func, x, y, _wait, *args):
            nonlocal run_count
            run_count += 1
            calls.append(("pos", x, y))
            func(*args)

        with patch("src.core.base_mixin.framework_override_mixin.run_at_window_pos", side_effect=run_at_window):
            Task().scroll(0.5, 0.25, -4, after_sleep=0.2)
            Task().scroll_relative(0.5, 0.25, 2, after_sleep=0.1)
        self.assertEqual(run_count, 2)
        self.assertEqual(
            calls,
            [
                ("pos", 960, 270),
                ("scroll", 960, 270, -4),
                ("sleep", 0.2),
                ("pos", 960, 270),
                ("scroll", 960, 270, 2),
                ("sleep", 0.1),
            ],
        )

    def test_chunked_scroll_batches_once_locally_and_per_chunk_in_child_or_cloud_sessions(self):
        from unittest.mock import patch

        from src.interaction import mouse

        calls = []

        class MockBaseTask:
            width = 1920
            height = 1080

            def scroll(self, x, y, count):
                calls.append(("scroll", x, y, count))

            def scroll_relative(self, x, y, count):
                self.scroll(int(self.width * x), int(self.height * y), count)

        class Task(FrameworkOverrideMixin, MockBaseTask):
            def get_game_hwnd(self):
                return 1

            def sleep(self, timeout):
                calls.append(("sleep", timeout))

        run_funcs = []

        def run_at_window(_hwnd, func, x, y, _wait, *args):
            run_funcs.append(func)
            calls.append(("pos", x, y))
            func(*args)

        # 1) Local Windows: single cursor park sends all chunks spaced by step_sleep.
        with (
            patch.object(mouse, "window_input_handlers", None),
            patch("src.core.base_mixin.framework_override_mixin.run_at_window_pos", side_effect=run_at_window),
        ):
            Task().scroll_relative(0.5, 0.5, -10, after_sleep=0.19, step=4, step_sleep=0.06)
        self.assertEqual(len(run_funcs), 1)
        self.assertEqual(
            calls,
            [
                ("pos", 960, 540),
                ("scroll", 960, 540, -4),
                ("sleep", 0.06),
                ("scroll", 960, 540, -4),
                ("sleep", 0.06),
                ("scroll", 960, 540, -2),
                ("sleep", 0.19),
            ],
        )

        # 2) Child session: bypasses host run_at_window_pos and spaces each chunk.
        calls.clear()
        run_funcs.clear()
        with (
            patch(
                "src.core.base_mixin.framework_override_mixin.is_child_session_interaction",
                return_value=True,
            ),
            patch("src.core.base_mixin.framework_override_mixin.run_at_window_pos", side_effect=run_at_window),
        ):
            Task().scroll_relative(0.5, 0.5, -9, after_sleep=0.19, step=4, step_sleep=0.06)
        self.assertEqual(run_funcs, [])
        self.assertEqual(
            calls,
            [
                ("scroll", 960, 540, -4),
                ("sleep", 0.06),
                ("scroll", 960, 540, -4),
                ("sleep", 0.06),
                ("scroll", 960, 540, -1),
                ("sleep", 0.19),
            ],
        )

        # 3) Cloud game (window_input_handlers bound): passes BaseTask.scroll directly to run_at_window_pos.
        calls.clear()
        run_funcs.clear()
        with (
            patch.object(mouse, "window_input_handlers", {"run_at_window_pos": run_at_window}),
            patch("src.core.base_mixin.framework_override_mixin.run_at_window_pos", side_effect=run_at_window),
        ):
            Task().scroll_relative(0.5, 0.5, -9, after_sleep=0.19, step=4, step_sleep=0.06)
        self.assertEqual(len(run_funcs), 3)
        self.assertTrue(all(getattr(fn, "__func__", None) is MockBaseTask.scroll for fn in run_funcs))
        self.assertEqual(
            calls,
            [
                ("pos", 960, 540),
                ("scroll", 960, 540, -4),
                ("sleep", 0.06),
                ("pos", 960, 540),
                ("scroll", 960, 540, -4),
                ("sleep", 0.06),
                ("pos", 960, 540),
                ("scroll", 960, 540, -1),
                ("sleep", 0.19),
            ],
        )

    def test_find_one_forwards_box_coordinate_arguments(self):
        received = {}

        class MockBaseTask:
            def find_one(self, feature_name=None, *args, **kwargs):
                received["feature_name"] = feature_name
                received["kwargs"] = kwargs
                return "ok"

        class Task(FrameworkOverrideMixin, MockBaseTask):
            pass

        result = Task().find_one(feature_name="btn", x=0.1, y=0.2, to_x=0.8, to_y=0.9, width=0.5, height=0.4)
        self.assertEqual(result, "ok")
        self.assertEqual(received["feature_name"], "btn")
        self.assertEqual(
            received["kwargs"],
            {"x": 0.1, "y": 0.2, "to_x": 0.8, "to_y": 0.9, "width": 0.5, "height": 0.4},
        )


class TestFrameworkOverrideClick(unittest.TestCase):
    def setUp(self):
        class MockBaseTask:
            def __init__(self):
                self.calls = []

            def click(self, x=-1, y=-1, *args, **kwargs):
                self.calls.append(("click", x, y, kwargs))
                if isinstance(x, Box):
                    return self.click_box(x, *args, **kwargs)
                return True

            def click_box(self, box=None, *args, **kwargs):
                self.calls.append(("click_box", box, kwargs))
                return True

        class Task(FrameworkOverrideMixin, MockBaseTask):
            def __init__(self):
                super().__init__()
                self.logger = None

        self.task = Task()

    def test_click_hit_unpacks_box(self):
        hit = Hit(box=box(10, 20))
        self.task.click(hit)
        self.assertEqual(len(self.task.calls), 2)
        self.assertEqual(self.task.calls[0][0], "click")
        self.assertEqual(self.task.calls[0][1], hit.box)
        self.assertEqual(self.task.calls[1][0], "click_box")
        self.assertEqual(self.task.calls[1][1], hit.box)

    def test_click_none_safe(self):
        result = self.task.click(None)
        self.assertFalse(result)
        self.assertEqual(self.task.calls, [])

    def test_click_box_hit_unpacks_box(self):
        hit = Hit(box=box(30, 40))
        self.task.click_box(hit)
        self.assertEqual(self.task.calls[0][0], "click_box")
        self.assertEqual(self.task.calls[0][1], hit.box)

    def test_click_keyword_box_hit_unpacks_box(self):
        hit = Hit(box=box(50, 60))
        self.task.click(box=hit)
        self.assertEqual(self.task.calls[0][3]["box"], hit.box)


class TestDetectorResolution(unittest.TestCase):
    def setUp(self):
        self.task = FakeTask()

    def test_non_detector_rejected(self):
        with self.assertRaises(TypeError):
            self.task._resolve_detector(object())

    def test_none_passes_through(self):
        self.assertIsNone(self.task._resolve_detector(None))

    def test_plain_callable_detector_accepted(self):
        class Custom:
            name = "custom"

            def detect(self, frame):
                return None

        self.assertIsInstance(self.task._resolve_detector(Custom()), Custom)

    def test_unattached_detectors_raise_runtime_error(self):
        """未 attach 时直接 detect 应报明确的 RuntimeError 而非 AttributeError。"""
        dummy_frame = object()
        with self.assertRaises(RuntimeError) as ctx:
            OcrDetector("test").detect(dummy_frame)
        self.assertIn("未绑定任务宿主", str(ctx.exception))

        with self.assertRaises(RuntimeError) as ctx:
            TemplateDetector("feat").detect(dummy_frame)
        self.assertIn("未绑定任务宿主", str(ctx.exception))

        with self.assertRaises(RuntimeError) as ctx:
            YoloDetector("target").detect(dummy_frame)
        self.assertIn("未绑定任务宿主", str(ctx.exception))

        with self.assertRaises(RuntimeError) as ctx:
            ButtonDetectorAdapter(box=Box(0, 0, 10, 10)).detect(dummy_frame)
        self.assertIn("未绑定任务宿主", str(ctx.exception))

    def test_inverted_detector_attaches_inner(self):
        """InvertedDetector 应能递归 attach 内部判据。"""
        inner = TemplateDetector("f")
        inv = InvertedDetector(inner, box=Box(1, 1, 10, 10))
        self.task._resolve_detector(inv)
        self.assertIs(inner._task, self.task)

    def test_scroll_retries_lost_wheel_without_counting_new_pages(self):
        page = np.zeros((120, 120, 3), np.uint8)
        target = page.copy()
        self.task.frames = [page, None, page, page, target]
        box = Box(0, 0, 100, 100)
        hit = self.task.detect_with_scroll(
            PredicateDetector(lambda frame: frame is target, box=box),
            box,
            max_scrolls=1,
            max_attempts=1,
        )
        self.assertIs(hit.box, box)
        self.assertEqual([c[0] for c in self.task.calls], ["scroll"] * 3)

    def test_scroll_stops_when_the_list_is_obscured(self):
        page = np.zeros((120, 120, 3), np.uint8)
        self.task.frames = [page, page.copy()]
        hit = self.task.detect_with_scroll(
            PredicateDetector(lambda _: False),
            Box(0, 0, 100, 100),
            visible=lambda frame: frame is page,
            raise_if_not_found=False,
        )
        self.assertIsNone(hit)
        self.assertEqual([c[0] for c in self.task.calls], ["scroll"])

    def test_detect_with_scroll_auto_attaches_ocr_detector(self):
        """detect_with_scroll 必须自动调用 _resolve_detector 绑定宿主。"""
        self.task.frames = [object()]
        self.task.ocr_result = [Box(10, 20, 30, 40, confidence=0.9, name="委托")]

        detector = OcrDetector("委托")
        self.assertIsNone(detector._task)

        hit = self.task.detect_with_scroll(
            detector=detector,
            box=Box(0, 0, 100, 100),
            scroll_count=3,
        )
        self.assertIsNotNone(hit)
        self.assertIs(detector._task, self.task)
        self.assertEqual(hit.box.x, 10)
        self.assertEqual(hit.box.y, 20)

    def test_detect_with_scroll_auto_attaches_template_detector(self):
        """detect_with_scroll 传入 TemplateDetector 同样应自动绑定宿主。"""
        self.task.frames = [object()]
        self.task.find_feature_result = Box(15, 25, 30, 40, confidence=0.85)

        detector = TemplateDetector("icon")
        self.assertIsNone(detector._task)

        hit = self.task.detect_with_scroll(
            detector=detector,
            box=Box(0, 0, 100, 100),
            scroll_count=-3,
        )
        self.assertIsNotNone(hit)
        self.assertIs(detector._task, self.task)
        self.assertEqual(hit.box.x, 15)
        self.assertEqual(hit.box.y, 25)


if __name__ == "__main__":
    unittest.main()
