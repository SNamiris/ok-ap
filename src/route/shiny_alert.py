"""Bounded local history of confirmed shiny notifications."""

import re
from datetime import datetime
from pathlib import Path

import cv2

from src.core.user_data import REPORTS_DIR
from src.image.frame_processes import uid_rect
from src.route.base_scheduler import RoutePause
from src.workshop.store import atomic_write

HISTORY = REPORTS_DIR / "shiny"
_FILE = re.compile(r"shiny-[0-9]{8}-[0-9]{6}-[0-9]{6}\.png")


class ShinyAlert(RoutePause):
    """The detector has already marked the badge and masked the player ID."""

    def __init__(self, message, frame, *, notification_frame, area_id: int | None = None):
        super().__init__(message, frame, notification_frame=notification_frame, area_id=area_id)
        self.saved_path: Path | None = None

    def save_notification(self):
        if self.saved_path is not None:
            return
        # RoutePause defaults to the raw frame. Never persist that fallback or an unsuccessful mask.
        image = self.notification_frame
        if image is self.frame:
            raise ValueError("Missing shiny notification image")
        height, width = image.shape[:2]
        x, y, w, h = uid_rect(width, height)
        if image[y : y + h, x : x + w].any():
            raise ValueError("Unmasked shiny notification image")
        ok, encoded = cv2.imencode(".png", image)
        if not ok:
            raise OSError("Failed to encode the shiny notification")
        path = HISTORY / datetime.now().strftime("shiny-%Y%m%d-%H%M%S-%f.png")
        atomic_write(path, encoded.tobytes())
        self.saved_path = path
        previous = sorted(
            p for p in HISTORY.iterdir() if p != path and _FILE.fullmatch(p.name) and p.is_file() and not p.is_symlink()
        )
        for old in previous[:-11]:
            old.unlink(missing_ok=True)


def notify_route_pause(task, exc: RoutePause, message: str):
    """Save only at the final notification, after the host has paused or protected the route."""
    if isinstance(exc, ShinyAlert):
        try:
            exc.save_notification()
        except Exception:
            task.logger.exception("Could not save shiny notification")
    task.log_info(message, notify=True, images=exc.notification_frame)
