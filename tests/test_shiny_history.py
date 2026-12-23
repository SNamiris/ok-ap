import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import cv2
import numpy as np

from src.config import make_bottom_left_black
from src.route.base_scheduler import RoutePause
from src.route.navigation import RouteInputReleaseError
from src.route.recovery import RouteRecoverySupport
from src.route.shiny_alert import ShinyAlert
from src.route.task import BaseRouteTask


class ShinyHistoryTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch("src.route.shiny_alert.HISTORY", self.folder))
        self.task = Mock(on_shiny_found=None)
        self.frame = np.full((90, 160, 3), 255, np.uint8)

    def test_keeps_last_twelve_notifications_and_unrelated_files(self):
        other = self.folder / "shiny-manual.png"
        other.write_bytes(b"keep")
        directory = self.folder / "shiny-20000101-000000-000000.png"
        directory.mkdir()
        paths = []
        for index in range(14):
            masked = make_bottom_left_black(np.full_like(self.frame, index))
            alert = ShinyAlert("found", self.frame, notification_frame=masked)
            alert.save_notification()
            alert.save_notification()
            saved = alert.saved_path
            assert saved is not None
            paths.append(saved)
            np.testing.assert_array_equal(cv2.imdecode(np.frombuffer(saved.read_bytes(), np.uint8), 1), masked)
        self.assertCountEqual(self.folder.iterdir(), [other, directory, *paths[-12:]])
        self.assertEqual(other.read_bytes(), b"keep")

    def test_no_history_for_normal_pause_raw_fallback_or_unmasked_copy(self):
        for exc in (
            RoutePause("pause", self.frame, notification_frame=make_bottom_left_black(self.frame.copy())),
            ShinyAlert("found", self.frame, notification_frame=None),
            ShinyAlert("found", self.frame, notification_frame=self.frame.copy()),
        ):
            with self.assertRaises(RoutePause), BaseRouteTask._watch_frames(self.task, object(), None):
                raise exc
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_disk_error_after_pause_does_not_swallow_notification(self):
        alert = ShinyAlert("found", self.frame, notification_frame=make_bottom_left_black(self.frame.copy()))

        pause_counts = []

        def fail(*_):
            pause_counts.append(self.task.executor.pause.call_count)
            raise OSError("disk full")

        with (
            patch("src.route.shiny_alert.atomic_write", side_effect=fail),
            self.assertRaises(ShinyAlert) as raised,
            BaseRouteTask._watch_frames(self.task, object(), None),
        ):
            raise alert
        self.assertEqual(pause_counts, [1])
        self.assertIs(raised.exception, alert)
        self.task.log_info.assert_called_once_with("found", notify=True, images=alert.notification_frame)
        self.assertIsNone(self.task.scheduler)

    def test_recovery_reports_the_original_alert_after_retrying_key_release(self):
        alert = ShinyAlert("found", self.frame, notification_frame=make_bottom_left_black(self.frame.copy()))
        error = RouteInputReleaseError("stuck", pending=("w",))
        error.__context__ = alert
        self.task.loop.return_value = range(2)
        self.task.executor.interaction.send_key_up.side_effect = [False, True]
        with self.assertRaises(ShinyAlert) as raised:
            RouteRecoverySupport._wait_to_retry(self.task, error, 1)
        self.assertIs(raised.exception, alert)
        self.task.executor.pause.assert_called_once()
        self.task.log_info.assert_called_once_with("found", notify=True, images=alert.notification_frame)
        self.assertEqual(list(self.folder.iterdir()), [alert.saved_path])
