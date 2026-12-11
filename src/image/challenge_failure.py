"""Find the revive button on the challenge failure screen."""

import cv2
import numpy as np

from src.image.combat_hud import hud_crop
from src.image.team_portraits import valid_frame

_BUTTON_LEFT = 735
_BUTTON_TOP = 750
_UPGRADE_ICON_CENTERS = (615, 852, 1090, 1327)


def _bright_components(region, minimum):
    gray = cv2.cvtColor(region, cv2.COLOR_BGR2GRAY)
    return cv2.connectedComponentsWithStats((gray >= minimum).astype(np.uint8))[2][1:]


def _has_upgrade_icons(frame):
    # The failure screen shows four evenly spaced upgrade icons above the button.
    for center in _UPGRADE_ICON_CENTERS:
        region = hud_crop(frame, center - 43, 530, center + 43, 614)
        if not any(
            18 <= width <= 68
            and 23 <= height <= 60
            and abs(x + width / 2 - 43) <= 16
            and 24 <= y + height / 2 <= 54
            and area >= 0.30 * width * height
            for x, y, width, height, area in _bright_components(region, 170)
        ):
            return False
    return True


def revive_button(frame: np.ndarray | None) -> tuple[int, int] | None:
    """Return the button center in frame pixels when the page layout is confirmed."""
    if not valid_frame(frame):
        return None

    region = hud_crop(frame, _BUTTON_LEFT, _BUTTON_TOP, 1155, 850)
    for x, y, width, height, area in _bright_components(region, 205):
        if (
            315 <= width <= 380
            and 39 <= height <= 61
            and abs(x + width / 2 + _BUTTON_LEFT - 945) <= 18
            and abs(y + height / 2 + _BUTTON_TOP - 800) <= 12
            and area >= 0.78 * width * height
        ):
            if not _has_upgrade_icons(frame):
                return None
            frame_height, frame_width = frame.shape[:2]
            return (
                round((x + width / 2 + _BUTTON_LEFT) * frame_width / 1920),
                round((y + height / 2 + _BUTTON_TOP) * frame_height / 1080),
            )
    return None
