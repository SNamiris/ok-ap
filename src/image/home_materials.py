"""Recognition of the material information popup over a selected recipe."""

import numpy as np
from cv2.typing import MatLike

from src.data.home_orders import BACKPACK_ITEMS
from src.image.home_items import crop, detail_area, item_score


def material_detail_open(frame: MatLike) -> bool:
    def level(x, y):
        return np.median(crop(frame, x - 0.002, y - 0.002, x + 0.002, y + 0.002))

    return bool(level(0.300, 0.325) < 90 and level(0.720, 0.321) > 228 and 194 < level(0.500, 0.669) < 228)


def matches_material_detail(frame: MatLike, item: int) -> bool:
    # The popup artwork is larger than the recipe preview. A similar ingot
    # can score 0.83 here, above the usual 0.70 recipe-card cutoff.
    return item_score(detail_area(frame, (571, 532, 200)), BACKPACK_ITEMS[item].icon) >= 0.84
