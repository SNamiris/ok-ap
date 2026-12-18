"""Single-frame recognition for the equipment forge grid, detail pane, and material picker."""

from collections.abc import Sequence

import cv2
import numpy as np
from cv2.typing import MatLike
from ok.feature.Box import Box

from src.data.home_buildings import ITEM_DIR
from src.data.home_forging import (
    difficulty_slot_index,
    forge_ui_slots,
    forging_set_tiers,
)
from src.data.home_recipes import FORGING_RECIPES_BY_ID, ForgingRecipe, IngredientSlot
from src.image.home_items import color_error, crop, detail_area, item_score, item_template, reference_frame
from src.image.home_recipes import card_scores, has_red_digits

FORGE_IDLE_SLOT_BOX: tuple[float, float, float, float] = (0.048, 0.610, 0.105, 0.975)
FORGE_QUEUE_CLAIM_BOX: tuple[float, float, float, float] = (0.145, 0.590, 0.195, 0.935)
FORGE_CARD_GRID: tuple[float, float, float, float] = (0.205, 0.155, 0.435, 0.985)
FORGE_INGREDIENT_PLACEMENTS: tuple[tuple[int, int, int], ...] = (
    (1021, 786, 98),
    (1142, 786, 98),
    (1263, 786, 98),
    (1385, 786, 98),
)
FORGE_DROP_FIRST_PLACEMENT: tuple[int, int, int] = (1045, 470, 100)
FORGE_INGREDIENT_COUNTS: tuple[tuple[float, float], ...] = (
    (0.532, 0.767),
    (0.595, 0.767),
    (0.658, 0.767),
    (0.721, 0.767),
)
FORGE_QUANTITY_BOX: tuple[float, float, float, float] = (0.588, 0.884, 0.639, 0.924)


def picker_option_columns(option_count: int) -> tuple[int, ...]:
    """Return 1080p horizontal centers for symmetric 2-choice or 3-choice material picker cards."""
    if option_count <= 0:
        return ()
    return tuple(round(953 + (index - (option_count - 1) / 2) * 148) for index in range(option_count))


def find_forge_set_cards(
    frame: MatLike | None,
    recipe: ForgingRecipe,
    *,
    include_locked: bool = False,
) -> list[Box]:
    """Locate vertical equipment-set cards (``side = 206`` at 1080p) inside ``FORGE_CARD_GRID``."""
    if frame is None or not recipe.icon:
        return []
    icon = ITEM_DIR / recipe.icon
    height, width = frame.shape[:2]
    left, top, right, bottom = FORGE_CARD_GRID
    side = round(206 * height / 1080)
    x, y = round(width * left), round(height * top)
    area = frame[y : round(height * bottom), x : round(width * right)]
    if side < 1 or min(area.shape[:2]) < side:
        return []

    gray = cv2.cvtColor(area, cv2.COLOR_BGR2GRAY).astype(np.float32)
    col_centers = (0.266 * width, 0.378 * width)
    col_tolerance = 0.022 * width

    scores = card_scores(gray, icon, side, ignore_center=False)
    texture, mask = item_template(icon, side, ignore_center=False)
    cards: list[Box] = []
    work = scores.copy()
    radius = side // 2
    for _ in range(6):
        _, score, _, (u, v) = cv2.minMaxLoc(work)
        if score < 0.58:
            break
        cx = x + u + side / 2
        if any(abs(cx - col_x) <= col_tolerance for col_x in col_centers):
            confidence = float(score - color_error(area, texture, mask, u, v))
            if confidence >= 0.48:
                cards.append(Box(x + u, y + v, side, side, name=recipe.name, confidence=confidence))
        work[max(0, v - radius) : v + radius + 1, max(0, u - radius) : u + radius + 1] = 0

    if include_locked and not cards:
        locked_scores = card_scores(gray, icon, side, ignore_center=True)
        locked_tex, locked_mask = item_template(icon, side, ignore_center=True)
        locked_tex_f = locked_tex.astype(np.float32)
        opaque = locked_mask > 0
        tex_median = max(float(np.median(locked_tex_f[opaque])), 1.0)
        work = locked_scores.copy()
        for _ in range(6):
            _, score, _, (u, v) = cv2.minMaxLoc(work)
            if score < 0.40:
                break
            cx = x + u + side / 2
            if any(abs(cx - col_x) <= col_tolerance for col_x in col_centers):
                region = area[v : v + side, u : u + side, :3].astype(np.float32)
                ratio = float(np.median(region[opaque])) / tex_median
                if 0.40 <= ratio <= 0.80:
                    scaled_tex = np.clip(locked_tex_f * ratio, 0, 255).astype(np.uint8)
                    confidence = float(score - color_error(area, scaled_tex, locked_mask, u, v))
                    if confidence >= 0.33:
                        cards.append(Box(x + u, y + v, side, side, name=f"{recipe.name}:locked", confidence=confidence))
            work[max(0, v - radius) : v + radius + 1, max(0, u - radius) : u + radius + 1] = 0

    return sorted(cards, key=lambda card: card.confidence, reverse=True)


def active_difficulty_index(frame: MatLike | None, tier_count: int) -> int | None:
    """Detect the active left-aligned difficulty slot ``0..tier_count-1`` without OCR."""
    if frame is None or not 1 <= tier_count <= 4:
        return None
    ref = reference_frame(frame)
    gray = cv2.cvtColor(ref, cv2.COLOR_BGR2GRAY)
    # Require the light detail-sheet paper outside the capsule strip so blank dark frames return None.
    if float(np.median(gray[274:280, 1390:1430])) < 180.0:
        return None

    selected: list[int] = []
    for k in range(tier_count):
        nx = 1032 + 96 * k
        top_med = float(np.median(gray[274:280, nx - 10 : nx + 10]))
        bot_med = float(np.median(gray[335:341, nx - 10 : nx + 10]))
        level = (top_med + bot_med) / 2.0
        if 55.0 <= level <= 150.0:
            selected.append(k)
        elif level < 185.0:
            return None
    return selected[0] if len(selected) == 1 else None


def _slot_best_score(area: MatLike, icons: Sequence[str]) -> float:
    return max((float(item_score(area, ITEM_DIR / icon)) for icon in icons), default=0.0)


def selected_forge_option(frame: MatLike, index: int, slot: IngredientSlot) -> int | None:
    """Identify the actual ingredient before charging an order's unreserved stock."""
    if len(slot.options) == 1:
        return 0
    area = detail_area(frame, FORGE_INGREDIENT_PLACEMENTS[index])
    ranked = sorted(
        ((float(item_score(area, ITEM_DIR / opt.item.icon)), i) for i, opt in enumerate(slot.options) if opt.item.icon),
        reverse=True,
    )
    if len(ranked) < 2 or len(ranked) != len(slot.options):
        return None
    if ranked[0][0] < 0.72 or ranked[0][0] - ranked[1][0] < 0.03:
        return None
    return ranked[0][1]


def matches_forge_recipe_detail(frame: MatLike | None, recipe: ForgingRecipe) -> bool:
    """Verify that the right detail pane shows ``recipe``'s exact set and difficulty tier."""
    if frame is None:
        return False
    expected_k, tier_count = difficulty_slot_index(recipe)
    if active_difficulty_index(frame, tier_count) != expected_k:
        return False

    ui_slots = forge_ui_slots(recipe)
    if len(ui_slots) != len(FORGE_INGREDIENT_PLACEMENTS):
        return False

    areas = [detail_area(frame, placement) for placement in FORGE_INGREDIENT_PLACEMENTS]
    expected_icons = [tuple(opt.item.icon for opt in slot.options if opt.item.icon) for slot in ui_slots]
    slot_scores: list[float] = []
    for area, icons in zip(areas, expected_icons, strict=True):
        if not icons:
            return False
        score = _slot_best_score(area, icons)
        if score < 0.72:
            return False
        slot_scores.append(score)

    drop_icons = [product.item.icon for product in recipe.possible_products if product.item.icon]
    if not drop_icons:
        return False
    drop_area = detail_area(frame, FORGE_DROP_FIRST_PLACEMENT)
    if _slot_best_score(drop_area, drop_icons) < 0.72:
        return False

    for rival in FORGING_RECIPES_BY_ID.values():
        if rival.recipe_id == recipe.recipe_id:
            continue
        rival_k, _ = difficulty_slot_index(rival)
        if rival_k != expected_k:
            continue
        rival_slots = forge_ui_slots(rival)
        if len(rival_slots) != len(areas):
            continue
        distinguished = False
        for area, score, icons, rival_slot in zip(areas, slot_scores, expected_icons, rival_slots, strict=True):
            rival_icons = tuple(opt.item.icon for opt in rival_slot.options if opt.item.icon)
            if set(icons) == set(rival_icons):
                continue
            if score >= _slot_best_score(area, rival_icons) + 0.03:
                distinguished = True
                break
        if not distinguished:
            return False
    return True


def matches_forge_set_any_tier(frame: MatLike | None, recipe: ForgingRecipe) -> bool:
    """Verify that the right detail pane currently shows the active difficulty tier of ``recipe``'s set."""
    if frame is None:
        return False
    tiers = forging_set_tiers(recipe)
    k = active_difficulty_index(frame, len(tiers))
    if k is None:
        return False
    target_difficulty = tiers[k]
    candidate = next(
        (r for r in FORGING_RECIPES_BY_ID.values() if r.name == recipe.name and r.difficulty == target_difficulty),
        recipe if recipe.difficulty == target_difficulty else None,
    )
    return candidate is not None and matches_forge_recipe_detail(frame, candidate)


def forge_slot_has_red_count(frame: MatLike | None, slot_index: int) -> bool:
    """Check whether UI ingredient slot ``slot_index`` (``0..3``) displays a red insufficient count."""
    if frame is None or not 0 <= slot_index < len(FORGE_INGREDIENT_COUNTS):
        return False
    x, y = FORGE_INGREDIENT_COUNTS[slot_index]
    number = crop(frame, x - 0.028, y - 0.014, x + 0.028, y + 0.014)
    return has_red_digits(frame, number)


def has_forge_red_ingredient_count(frame: MatLike | None) -> bool:
    """Return True if any of the 4 forge ingredient slots shows a red insufficient count."""
    return frame is not None and any(
        forge_slot_has_red_count(frame, idx) for idx in range(len(FORGE_INGREDIENT_COUNTS))
    )


def picker_option_has_red_count(frame: MatLike | None, x: int) -> bool:
    """Check whether option column ``x`` (1080p) in the material substitution dialog has a red count."""
    if frame is None:
        return False
    ref = reference_frame(frame)
    left = max(0, x - 51)
    right = min(ref.shape[1], x + 51)
    strip = ref[473:506, left:right]
    return has_red_digits(ref, strip)


def forge_targeting_unset(frame: MatLike | None) -> bool:
    """Verify that the targeting ``+`` button at ``(1813, 676)`` shows the empty gold ``+`` state."""
    if frame is None:
        return False
    ref = reference_frame(frame)
    button = ref[656:696, 1793:1833]
    hsv = cv2.cvtColor(button, cv2.COLOR_BGR2HSV)
    gold = (hsv[:, :, 0] >= 10) & (hsv[:, :, 0] <= 30) & (hsv[:, :, 1] >= 45) & (hsv[:, :, 2] >= 160)
    return float(gold.mean()) >= 0.50


def forge_quantity_controls_visible(frame: MatLike | None, *, require_untargeted: bool = False) -> bool:
    """Verify the ``-`` ``(1046, 977)`` and ``+`` ``(1311, 977)`` buttons exist (blocking locked ``前往委托``)."""
    if frame is None:
        return False
    ref = reference_frame(frame)
    gray = cv2.cvtColor(ref, cv2.COLOR_BGR2GRAY)
    minus_med = float(np.median(gray[959:995, 1028:1064]))
    plus_med = float(np.median(gray[959:995, 1293:1329]))
    paper_med = float(np.median(gray[955:998, 1130:1226]))
    controls_ok = 60.0 <= minus_med <= 145.0 and 60.0 <= plus_med <= 145.0 and paper_med >= 180.0
    if not controls_ok:
        return False
    return not require_untargeted or forge_targeting_unset(frame)
