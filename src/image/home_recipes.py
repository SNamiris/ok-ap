"""Match transparent item textures in the production list and the selected recipe pane."""

from pathlib import Path

import cv2
import numpy as np
from cv2.typing import MatLike
from ok.feature.Box import Box

from src.data.home_buildings import ITEM_DIR, HomeBuilding
from src.data.home_orders import BACKPACK_ITEMS, CRAFTS_BY_BUILDING, ITEM_RECIPES
from src.data.home_recipes import HomeRecipe
from src.image.home_items import color_error, crop, detail_area, item_score, item_template, reference_frame

# All dimensions refer to a 1080p game frame, including the transparent margin of the texture.
INGREDIENT_COUNTS = ((0.676, 0.373), (0.703, 0.469), (0.777, 0.496), (0.840, 0.489))
_INGREDIENT_STARS = ((1298, 380), (1350, 485), (1492, 515), (1611, 503))
RECIPE_GRID = (0.245, 0.155, 0.627, 0.861)
RECIPE_TAB_Y = 181
_RECIPE_TAB_STEP = 145
_RECIPE_TAB_BAND = (148, 202, 520, 1170)
_RECIPE_TAB_ICON_TOP = 160 - _RECIPE_TAB_BAND[0]
_RECIPE_TAB_ICON_BOTTOM = 202 - _RECIPE_TAB_BAND[0]
_RECIPE_TAB_HALF_WIDTH = 24
_RECIPE_TAB_MIN_INK = 350
_RECIPE_TAB_FLANK_MAX_INK = 150
_RECIPE_TAB_ACTIVE_ORANGE = 200
_RECIPE_TAB_INACTIVE_ORANGE = 30
_OPTIONAL_RECENT_TAB = 207
_DETAIL = (1573, 311, 144)
_INGREDIENTS = ((1298, 361, 66), (1349, 466, 66))


def recipe_tab_columns(tab_count: int) -> tuple[int, ...]:
    """Return 1080p horizontal icon centers for a 3-, 4-, or 5-tab recipe header."""
    if not 3 <= tab_count <= 5:
        return ()
    center = 848.0 if tab_count == 5 else 842.5
    return tuple(round(center + (index - (tab_count - 1) / 2) * _RECIPE_TAB_STEP) for index in range(tab_count))


def recipe_tab_pos(tab_count: int, index: int) -> tuple[float, float]:
    """Return normalized ``(x, y)`` click coordinates for slot ``index`` in a ``tab_count``-tab bar."""
    columns = recipe_tab_columns(tab_count)
    return columns[index] / 1920, RECIPE_TAB_Y / 1080


def _tab_slot_metrics(
    band_hsv: np.ndarray,
    band_gray: np.ndarray,
    paper_gray: float,
    cx: int,
) -> tuple[int, int]:
    left = cx - _RECIPE_TAB_BAND[2] - _RECIPE_TAB_HALF_WIDTH
    right = cx - _RECIPE_TAB_BAND[2] + _RECIPE_TAB_HALF_WIDTH
    icon_hsv = band_hsv[_RECIPE_TAB_ICON_TOP:_RECIPE_TAB_ICON_BOTTOM, left:right]
    icon_gray = band_gray[_RECIPE_TAB_ICON_TOP:_RECIPE_TAB_ICON_BOTTOM, left:right]
    orange_mask = (
        (icon_hsv[:, :, 0] >= 10) & (icon_hsv[:, :, 0] <= 26) & (icon_hsv[:, :, 1] >= 90) & (icon_hsv[:, :, 2] >= 150)
    )
    ink_count = int((orange_mask | (icon_gray <= paper_gray - 12.0)).sum())
    return ink_count, int(orange_mask.sum())


def _active_tab_index_on_band(
    band_hsv: np.ndarray,
    band_gray: np.ndarray,
    paper_gray: float,
    tab_count: int,
) -> int | None:
    columns = recipe_tab_columns(tab_count)
    if not columns:
        return None
    if tab_count == 3 and any(
        _tab_slot_metrics(band_hsv, band_gray, paper_gray, flank)[0] >= _RECIPE_TAB_FLANK_MAX_INK
        for flank in (558, 1138)
    ):
        return None

    active: list[int] = []
    for index, cx in enumerate(columns):
        ink_count, orange_count = _tab_slot_metrics(band_hsv, band_gray, paper_gray, cx)
        if ink_count < _RECIPE_TAB_MIN_INK:
            return None
        if orange_count >= _RECIPE_TAB_ACTIVE_ORANGE:
            active.append(index)
        elif orange_count > _RECIPE_TAB_INACTIVE_ORANGE:
            return None
    return active[0] if len(active) == 1 else None


def _tab_bar_band(frame: MatLike | None) -> tuple[np.ndarray, np.ndarray, float] | None:
    if not isinstance(frame, np.ndarray) or frame.ndim != 3 or frame.shape[0] < 1 or frame.shape[1] < 1:
        return None
    ref = reference_frame(frame)
    top, bottom, left, right = _RECIPE_TAB_BAND
    band = ref[top:bottom, left:right]
    band_gray = cv2.cvtColor(band, cv2.COLOR_BGR2GRAY)
    band_hsv = cv2.cvtColor(band, cv2.COLOR_BGR2HSV)
    # Require the light cream header paper directly above the tab icons so blank/dark frames return None.
    paper_gray = float(np.median(band_gray[:7, :640]))
    paper_sat = float(np.median(band_hsv[:7, :640, 1]))
    if not (200.0 <= paper_gray <= 245.0 and paper_sat <= 40.0):
        return None
    return band_hsv, band_gray, paper_gray


def active_recipe_tab_index(frame: MatLike | None, tab_count: int) -> int | None:
    """Detect the active recipe tab slot ``0..tab_count-1`` from icon color without templates or OCR."""
    if not 3 <= tab_count <= 5:
        return None
    band = _tab_bar_band(frame)
    if band is None:
        return None
    return _active_tab_index_on_band(*band, tab_count)


def recipe_tab_active_at(frame: MatLike | None, x: float) -> bool | None:
    """Check the icon above a localized tab label when the bar has no fixed layout."""
    band = _tab_bar_band(frame)
    cx = round(x * 1920)
    left, right = _RECIPE_TAB_BAND[2:]
    if band is None or not left + _RECIPE_TAB_HALF_WIDTH <= cx <= right - _RECIPE_TAB_HALF_WIDTH:
        return None
    ink, orange = _tab_slot_metrics(*band, cx)
    if ink < _RECIPE_TAB_MIN_INK:
        return None
    if orange >= _RECIPE_TAB_ACTIVE_ORANGE:
        return True
    return False if orange <= _RECIPE_TAB_INACTIVE_ORANGE else None


def _building_tab_state(frame: MatLike | None, building: HomeBuilding) -> tuple[tuple[int, ...], int] | None:
    if not building.has_recipe_tabs:
        return None
    band = _tab_bar_band(frame)
    if band is None:
        return None
    candidates: list[tuple[int, ...]] = [building.tabs]
    if _OPTIONAL_RECENT_TAB in building.tabs:
        without_recent = tuple(tab for tab in building.tabs if tab != _OPTIONAL_RECENT_TAB)
        if len(without_recent) > 1:
            candidates.append(without_recent)
    matches: list[tuple[tuple[int, ...], int]] = []
    for layout in candidates:
        active = _active_tab_index_on_band(*band, len(layout))
        if active is not None:
            matches.append((layout, active))
    return matches[0] if len(matches) == 1 else None


def visible_recipe_tabs(frame: MatLike | None, building: HomeBuilding) -> tuple[int, ...] | None:
    """Return the visible ``tab_id`` order on ``frame``, handling cooking's optional recent tab."""
    state = _building_tab_state(frame, building)
    return state[0] if state is not None else None


def active_recipe_tab(frame: MatLike | None, building: HomeBuilding) -> int | None:
    """Return the active recipe ``tab_id`` on ``frame`` for ``building``, or ``None`` if unreadable."""
    state = _building_tab_state(frame, building)
    return state[0][state[1]] if state is not None else None


def card_scores(gray: np.ndarray, icon: Path, side: int, *, ignore_center: bool) -> np.ndarray:
    template, mask = item_template(icon, side, gray=True, ignore_center=ignore_center)
    # Masked correlation with a minimum contrast. Plain normalized matching also
    # reports very high scores on the almost uniform backgrounds of other cards.
    weights = mask.astype(np.float32)
    count = weights.sum()
    centered = (template - (template * weights).sum() / count) * weights
    centered /= max(np.linalg.norm(centered), 1e-6)
    total = cv2.matchTemplate(gray, weights, cv2.TM_CCORR)
    squares = cv2.matchTemplate(gray * gray, weights, cv2.TM_CCORR)
    energy = squares - total * total / count
    scores = cv2.matchTemplate(gray, centered, cv2.TM_CCORR)
    return scores / np.sqrt(np.maximum(energy, count * 8**2))


_card_scores = card_scores


def _recipe_icon(recipe):
    if recipe.icon:
        return ITEM_DIR / recipe.icon
    key = recipe.products[0].item.item_id
    if ITEM_RECIPES.get(key) == recipe:
        return BACKPACK_ITEMS[key].icon
    return None


def find_recipe_cards(frame, recipe: HomeRecipe, building: HomeBuilding):
    icon = _recipe_icon(recipe)
    if not icon or building not in recipe.buildings:
        return []
    compact = building.compact_cards
    height, width = frame.shape[:2]
    left, top, right, bottom = RECIPE_GRID
    side = round((78 if compact else 116) * height / 1080)
    # Include transparent edges of icons in the first row under the tab bar.
    x, y = round(width * left), round(height * (0.225 if building.has_recipe_tabs else top)) - side // 8
    area = frame[y : round(height * bottom), x : round(width * right)]
    if side < 1 or min(area.shape[:2]) < side:
        return []
    # Unavailable recipes can be desaturated. Only the detail check can confirm a selection.
    gray = cv2.cvtColor(area, cv2.COLOR_BGR2GRAY).astype(np.float32)
    scores = _card_scores(gray, icon, side, ignore_center=False)
    if building is HomeBuilding.RESONANCE:
        np.maximum(scores, _card_scores(gray, icon, side, ignore_center=True), out=scores)
    texture, mask = item_template(icon, side)
    threshold = 0.56 if compact else 0.70
    cards = []
    for _ in range(8):
        _, score, _, (u, v) = cv2.minMaxLoc(scores)
        if score < threshold:
            break
        # Luminance alone cannot separate similarly shaded lumber and ingots.
        confidence = score - color_error(area, texture, mask, u, v)
        if confidence >= 0.44:
            cards.append(Box(x + u, y + v, side, side, confidence=confidence))
        radius = side // 2
        scores[max(0, v - radius) : v + radius + 1, max(0, u - radius) : u + radius + 1] = 0
    return sorted(cards, key=lambda card: card.confidence, reverse=True)


def _distinguish_ingredients(frame, expected: HomeRecipe, other: HomeRecipe):
    # Some outputs (the two compasses) share the exact same texture.
    checked = False
    for placement, slot, other_slot in zip(_INGREDIENTS, expected.ingredients, other.ingredients, strict=False):
        name, rival = slot.icon, other_slot.icon
        if not name or not rival or name == rival:
            continue
        area = detail_area(frame, placement)
        score = item_score(area, ITEM_DIR / name)
        if score < 0.70 or score < item_score(area, ITEM_DIR / rival) + 0.03:
            return False
        checked = True
    return checked


def matches_recipe_detail(frame, expected: HomeRecipe, building: HomeBuilding) -> bool:
    choices = CRAFTS_BY_BUILDING.get(building, {}).values()
    icon = _recipe_icon(expected)
    if not icon or expected not in choices:
        return False
    detail = detail_area(frame, _DETAIL)
    score = item_score(detail, icon)
    if score < 0.70:
        return False
    for other in choices:
        if other.recipe_id == expected.recipe_id:
            continue
        other_icon = _recipe_icon(other)
        if other_icon == icon:
            if not _distinguish_ingredients(frame, expected, other):
                return False
        elif other_icon and item_score(detail, other_icon) >= score - 0.03:
            return False
    return True


def _level(frame, x, y):
    return np.median(crop(frame, x - 0.002, y - 0.002, x + 0.002, y + 0.002))


def material_choice_info(frame):
    """Locate the selected material's magnifier in the substitution dialog."""
    if not (
        _level(frame, 0.198, 0.257) > 228
        and _level(frame, 0.797, 0.287) > 228
        and 194 < _level(frame, 0.624, 0.680) < 236
        and _level(frame, 0.775, 0.691) < 95
    ):
        return None
    left, top = 0.321, 0.469
    strip = cv2.cvtColor(crop(frame, left, top, 0.788, 0.520), cv2.COLOR_BGR2GRAY)
    _, _, components, _ = cv2.connectedComponentsWithStats((strip < 167).astype(np.uint8))
    height, width = frame.shape[:2]
    icons = [
        (left + (x + w / 2) / width, top + (y + h / 2) / height)
        for x, y, w, h, area in components[1:]
        if 0.025 * height < h < 0.036 * height and 0.88 < w / h < 1.12 and 0.58 < area / (w * h) < 0.87
    ]
    return icons[0] if len(icons) == 1 else None


def material_slot_selected(frame, x: int) -> bool:
    """Check the gold top border of the requested slot on a 1920×1080 picker frame."""
    # Golden ingredients (notably new moon potatoes) can fill the width of
    # the swatch from y=391 down, even on an unselected card.
    strip = frame[360:378, x - 36 : x + 36]
    hsv = cv2.cvtColor(strip, cv2.COLOR_BGR2HSV)
    gold = cv2.inRange(hsv, np.array([12, 32, 190]), np.array([35, 255, 255]))
    return bool((gold > 0).mean(axis=1).max() > 0.5)


def product_grade(frame) -> int:
    """Read the centered row of one to five stars below the selected product."""
    strip = crop(frame, 1500 / 1920, 356 / 1080, 1635 / 1920, 394 / 1080)
    # Gold artwork breaks up the blue outline, while blue artwork joins
    # adjacent outlines. The bright cores stay separate on both backgrounds.
    cores = cv2.inRange(cv2.resize(strip, (135, 38)), np.array([211, 211, 211]), np.array([255, 255, 255]))
    _, _, shapes, _ = cv2.connectedComponentsWithStats(cores)
    centers = sorted(
        x + w / 2
        for x, y, w, h, area in shapes[1:]
        if 6 <= w <= 14 and 9 <= h <= 17 and 30 <= area <= 90 and 14 <= y + h / 2 <= 21
    )
    # Reject a clipped or incomplete row instead of accepting a lower grade.
    grade = len(centers)
    if not 1 <= grade <= 5:
        return 0
    first = 69 - (grade - 1) * 19.4 / 2
    return grade if all(abs(x - (first + i * 19.4)) <= 3 for i, x in enumerate(centers)) else 0


def ingredient_grade(frame, index: int) -> int:
    """Read the small star row on a selected ingredient, never inferring it from the dish."""
    cx, cy = _INGREDIENT_STARS[index]
    strip = crop(frame, (cx - 30) / 1920, (cy - 10) / 1080, (cx + 30) / 1920, (cy + 10) / 1080)
    cores = cv2.inRange(cv2.resize(strip, (60, 20)), np.array([211, 211, 211]), np.array([255, 255, 255]))
    _, _, shapes, _ = cv2.connectedComponentsWithStats(cores)
    centers = sorted(
        x + w / 2
        for x, y, w, h, area in shapes[1:]
        if 3 <= w <= 10 and 4 <= h <= 12 and 10 <= area <= 50 and abs(y + h / 2 - 10) <= 2
    )
    grade = len(centers)
    if not 1 <= grade <= 5:
        return 0
    first = 30 - (grade - 1) * 9.3 / 2
    return grade if all(abs(x - (first + i * 9.3)) <= 2.5 for i, x in enumerate(centers)) else 0


def has_red_digits(frame: MatLike, number: MatLike) -> bool:
    """Return True when ``number`` contains red marks matching digit dimensions on ``frame``."""
    if number.size == 0:
        return False
    height, width = frame.shape[:2]
    hue, saturation, brightness = cv2.split(cv2.cvtColor(number, cv2.COLOR_BGR2HSV))
    red = ((hue <= 9) | (hue >= 173)) & (saturation >= 108) & (brightness >= 175)
    _, _, glyphs, _ = cv2.connectedComponentsWithStats(red.astype(np.uint8))
    # Only count red marks with the size of a digit. Nearby ingredient artwork can also be red.
    return any(
        top > 0
        and top + h < number.shape[0]
        and width * 0.001 <= w <= width * 0.013
        and height * 0.007 <= h <= height * 0.021
        and area >= 0.16 * w * h
        for _, top, w, h, area in glyphs[1:]
    )


def has_red_ingredient_count(frame):
    return any(
        has_red_digits(frame, crop(frame, x - 0.035, y - 0.012, x + 0.035, y + 0.012)) for x, y in INGREDIENT_COUNTS
    )
