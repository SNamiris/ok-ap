"""Only interact with confirmed resource prompts during a recorded gathering stop."""

from pathlib import Path
from unittest.mock import Mock

import cv2
import numpy as np
from ok import Box
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.route.default_scheduler import PointResult
from tests.test_super_queue_host import QueueFixture

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "gathering"


def prompt(name):
    crop = cv2.imread(str(FIXTURES / name))
    if crop is None:
        raise FileNotFoundError(FIXTURES / name)
    frame = np.zeros((1080, 1920, 3), np.uint8)
    h, w = crop.shape[:2]
    frame[541 : 541 + h, 1064 : 1064 + w] = crop
    return frame


class TestCollectRoute(QueueFixture):
    def test_gathering_ignores_shop_then_waits_for_delayed_prompts_and_tool_actions(self):
        flowers = prompt("two_flowers_ja.png")
        empty = np.zeros_like(flowers)
        shop = cv2.imread(str(FIXTURES.parents[2] / "ok_templates" / "seed_shop_interact.png"))
        assert shop is not None
        frames = iter(
            [
                (0, shop),
                (0.3, empty),
                (0.5, flowers),
                (0.7, flowers),
                (0.9, empty),
                (1.2, prompt("shrub_backlit_ja.png")),
                (1.5, prompt("red_fruit.png")),
                (1.8, empty),
                (2.1, empty),
                (3.2, empty),
                (6.7, prompt("two_dust_ore.png")),
                (7.0, empty),
                (7.3, empty),
                (8.1, empty),
                (12.8, empty),
            ]
        )
        now = 0.0
        pressed = []

        def capture():
            nonlocal now
            now, frame = next(frames)
            return frame

        def read_label(*, frame, **kwargs):
            label = "营地商店" if frame is shop else "低木"
            return [Box(0, 0, 1, 1, name=label, confidence=0.98)]

        self.executor.config = config
        self.executor.locale = "zh_CN"
        self.executor.method.width, self.executor.method.height = 1920, 1080
        # ty: ignore[invalid-argument-type]  ok-script 3.0.27 accepts None for split templates.
        self.executor.feature_set = FeatureSet(debug=False, coco_json=None, **config["template_matching"])
        task = self.host
        task.active_time = lambda: now
        task.next_frame = capture
        task._map_hud = Mock(return_value=True)
        task._can_drive = Mock(return_value=True)
        task._set_mounted = Mock(return_value=True)
        task.send_key = lambda key, **kwargs: pressed.append((now, key))
        task.ocr = read_label
        task.click = Mock()
        with task.watching("collect") as scheduler:
            self.assertIs(scheduler.on_point(0, 1), PointResult.NEXT)
        task._set_mounted.assert_called_once_with(False)
        self.assertEqual(pressed, [(t, "f") for t in (0.5, 0.7, 1.2, 1.5, 6.7)])
        self.assertEqual(task.active_time(), 12.8)
        task.click.assert_not_called()
