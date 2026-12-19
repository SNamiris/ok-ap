"""用星结原图回放图标门禁、光圈形状、颜色选项和点击冷却。"""

import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import cv2
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.tasks.trigger.star_link_assist_task import StarLinkAssistTask

SOURCE = Path(__file__).resolve().parents[1] / "ok_templates" / "screenshot_20260918_021625.png"


class TestStarLinkAssistTask(unittest.TestCase):
    def test_only_click_enabled_arcs_while_the_star_link_icon_is_visible_and_ready(self):
        templates = FeatureSet(debug=False, coco_json="", **config["template_matching"])
        executor = Mock(feature_set=templates, exit_event=None)
        executor.method.width, executor.method.height = 1920, 1080
        executor.device_manager.supported_ratio = 16 / 9
        task = StarLinkAssistTask(executor, Mock())
        task.config = {**task.default_config, "按 E 开关星结": False, "检测黄色": False, "画调试框": False}
        task.click = Mock()
        task.log_info = Mock()
        self.enterContext(patch("src.tasks.trigger.star_link_assist_task.background_blocked", return_value=False))

        scene = cv2.imread(str(SOURCE))
        assert scene is not None
        scene[475:610, 900:1035] = 30
        center = (962, 542)
        green, yellow = (0, 255, 0), (0, 255, 255)
        for now, icon, color, solid, clicks in (
            (0.0, False, green, False, 0),
            (0.4, True, green, True, 0),
            (0.8, True, yellow, False, 0),
            (1.2, True, green, False, 1),
            (1.3, True, green, False, 1),
            (1.6, True, green, False, 2),
        ):
            with self.subTest(at=now):
                frame = scene.copy()
                if not icon:
                    frame[940:1010, 1700:1770] = 0
                if solid:
                    cv2.circle(frame, center, 52, color, thickness=-1)
                else:
                    cv2.ellipse(frame, center, (52, 52), 0, -60, 60, color, thickness=5)
                task.active_time = Mock(return_value=now)
                task.next_frame = Mock(return_value=frame)
                task.run()
                self.assertEqual(task.click.call_count, clicks)
        for click in task.click.call_args_list:
            x, y = click.args[0].center()
            self.assertAlmostEqual(x, center[0], delta=8)
            self.assertAlmostEqual(y, center[1], delta=8)
