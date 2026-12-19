"""用实际交互图标核对自动收集重试时的选中行和黑名单。"""

from pathlib import Path
from unittest.mock import Mock, call

import cv2
import numpy as np
from ok import Box
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.tasks.trigger.auto_pickup_task import AutoPickupTask
from tests.test_super_queue_host import QueueFixture

FIXTURES = Path(__file__).parent / "fixtures/gathering"


class TestAutoPickupTask(QueueFixture):
    def test_retries_only_while_the_selected_resource_is_allowed(self):
        # ty: ignore[invalid-argument-type]  ok-script 3.0.27 FeatureSet.__init__ 漏标 str | None
        self.executor.feature_set = FeatureSet(debug=False, coco_json=None, **config["template_matching"])
        self.executor.method.width, self.executor.method.height = 1920, 1080
        self.app.locale = "zh_CN"
        for category, image, allowed, blocked, rule in (
            ("拾取", "two_yams_zh.png", "山药", "营地商 店", ""),
            ("挖矿", "two_dust_ore.png", "尘石", "坚岩", "^坚.{1,2}$"),
            ("砍树", "red_fruit.png", "红果树", "低木", "低木"),
        ):
            with self.subTest(category=category):
                frame = np.zeros((1080, 1920, 3), np.uint8)
                crop = cv2.imread(str(FIXTURES / image))
                assert crop is not None
                frame[541:646, 1064:1204] = crop[:, :140]
                self.executor.frame = frame
                task = AutoPickupTask(self.executor, self.app)
                task.config = dict(task.default_config, 拾取=False)
                task.config.update({category: True, f"{category}黑名单": rule})
                task.active_time = Mock(side_effect=(i / 10 for i in range(10)))
                task.next_frame = Mock(side_effect=[frame.copy() for _ in range(3)])
                task.ocr = Mock(
                    side_effect=[[Box(0, 0, 30, 10, name=name, confidence=0.95)] for name in [allowed] * 3 + [blocked]]
                )
                task.send_key = Mock(side_effect=[False, False, True])
                self.assertTrue(task.run())
                self.assertEqual(task.send_key.call_args_list, [call("f", after_sleep=0.1)] * 3)
                self.assertEqual(task.ocr.call_count, 4)
