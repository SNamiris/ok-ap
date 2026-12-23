"""Read the backpack's nine-column grid without opening individual item panels."""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from functools import cache, lru_cache
from pathlib import Path

import cv2
import numpy as np
from cv2.typing import MatLike

from src.data.home_buildings import ITEM_DIR
from src.data.home_forging import EQUIPMENT_TARGETS
from src.data.home_orders import BACKPACK_ITEMS, PARTICLE_IDS
from src.image.home_items import color_error, item_score, item_template, item_texture, reference_frame

# All food subtypes share the first (all food) tab.
TABS = {31: (526, 258), 32: (702, 258), 33: (879, 258), 34: (1054, 258), 203: (526, 363)}
EQUIP_TABS: dict[int, tuple[int, int]] = {
    1: (437, 463),
    2: (613, 463),
    3: (789, 463),
    4: (966, 463),
    5: (1142, 463),
}
COLUMNS = (313, 432, 551, 671, 790, 909, 1028, 1148, 1267)
RARITY_BGR = np.array([(173, 159, 134), (129, 210, 38), (255, 170, 52), (255, 81, 140), (41, 182, 255)])
ROW_PITCH = 133
SCROLL_TARGET_Y = 250
SCROLL_PX_PER_TICK = 33.65
ITEM_VIEWPORT_BOTTOM = 926
EQUIP_VIEWPORT_BOTTOM = 865
EQUIP_ICON_SIDE = 94
EQUIP_MATCH_THRESHOLD = 0.43
EQUIP_STRONG_MATCH = 0.60
EQUIP_MATCH_MARGIN = 0.03
EQUIP_BADGE_RETRY_FLOOR = 0.22
EQUIP_OVERLAP_BADGE_THRESHOLD = 14.0
EQUIP_OVERLAP_PATCH_THRESHOLD = 24.0
PARTICLE_PILL_ICON_SIDE = 48
PARTICLE_PILL_CORR_MIN = 0.55
PARTICLE_ICON_SIDE = 80
PARTICLE_COL_OFFSETS = (31, 314)
PARTICLE_POPUP_WIDTH_RANGE = (555, 625)
PARTICLE_POPUP_LEFT_RANGE = (820, 1320)
PARTICLE_ROWS = (164, 266, 369, 471, 574)
PARTICLE_SEARCH_PAD = 8
PARTICLE_CORR_MIN = 0.45
PARTICLE_LAB_DE_MAX = 26.0
PARTICLE_LAB_DAB_MAX = 11.0
PARTICLE_LAB_DE_MARGIN = 4.0
PARTICLE_LAB_DAB_MARGIN = 2.5
PARTICLE_EMPTY_STD_MAX = 12.0
PARTICLE_EMPTY_BRIGHT_MIN = 220.0
PARTICLE_EMPTY_TEXT_RATIO_MAX = 0.015


def backpack_tab(item: int) -> int:
    tab = BACKPACK_ITEMS[item].tab
    return 203 if tab in (204, 206) else tab


def active_tab(frame):
    for tab, (x, y) in TABS.items():
        if (frame[y - 13 : y + 13, 175:202, 2] > 185).sum() > 100 and (
            frame[177:201, x - 13 : x + 13, 2] > 185
        ).sum() > 100:
            return tab
    return None


def active_equip_tab(frame: MatLike | None) -> int | None:
    """Return active equipment slot subtab ``1..5``, or ``None`` if not on the equipment backpack page."""
    if not isinstance(frame, np.ndarray):
        return None
    ref = reference_frame(frame)
    if (ref[463 - 13 : 463 + 13, 175:202, 2] > 185).sum() <= 100:
        return None
    for slot, (x, _) in EQUIP_TABS.items():
        if (ref[177:201, x - 13 : x + 13, 2] > 185).sum() > 100:
            return slot
    return None


def backpack_visible(frame: MatLike) -> bool:
    """从任意页面辨认背包时，除高亮分类外，还须核对两条深色页签栏。"""
    ref = reference_frame(frame)
    return bool(
        (ref[160:210, 334:1200].max(axis=2) < 110).mean() > 0.94
        and (ref[210:760, 175:205].max(axis=2) < 110).mean() > 0.70
        and (active_tab(ref) is not None or active_equip_tab(ref) is not None)
    )


def _vector(image):
    small = cv2.resize(image, (24, 24), interpolation=cv2.INTER_AREA).astype(np.float32)
    if small.shape[2] == 4:
        small = (small[:, :, :3] - 232) * (small[:, :, 3:] / 255)
    else:
        small -= 232
    # Ignore the rarity strip, stars, and the food category tag.
    small[:5, :5] = 0
    flat = small[:21].flatten()
    return flat / max(cv2.norm(flat), 1.0)


@cache
def _gallery(tab):
    groups = defaultdict(list)
    for key, item in BACKPACK_ITEMS.items():
        if backpack_tab(key) == tab:
            groups[item.icon].append(key)
    return tuple(groups.values()), np.stack([_vector(item_texture(path)) for path in groups])


def _grade(frame, x, y):
    strip = frame[y + 80 : y + 91, x - 28 : x + 28].astype(np.int16)
    blue, green, red = cv2.split(strip)
    stars = (blue - red > 14) & (blue > green - 3) & (red < 215)
    columns = np.flatnonzero(stars.sum(axis=0) >= 2)
    return round((columns[-1] - columns[0] + 1) / 8.5) if columns.size else 0


def _rows(frame):
    # The last scroll is clamped. Locate the top edge of the first card in
    # each complete row independently of both item art and rarity colour.
    side = frame[:, 269:358, 1][:, np.r_[:12, 77:89]].mean(axis=1)
    edges = np.flatnonzero((side[1:] > 155) & (side[:-1] <= 155)) + 1
    rows = []
    for y in edges:
        if (
            230 <= y <= 810
            and (not rows or y - rows[-1] > 110)
            and side[y - 7 : y - 2].mean() < 140
            and side[y + 3 : y + 16].mean() > 155
        ):
            rows.append(int(y))
    # The selected card has a three pixel highlight around its edges.
    if len(rows) > 1 and rows[1] - rows[0] > 134:
        rows[0] = rows[1] - 133
    elif len(rows) == 1 and rows[0] < 236:
        rows[0] += 3
    return rows


@dataclass(frozen=True, slots=True)
class Cell:
    x: int
    y: int
    items: tuple[int, ...]

    def selected(self, frame) -> bool:
        """卡片选中时左侧和数量下方都有高亮金边，避免把上一件物品的详情当成当前数量。"""
        x, y = self.x, self.y
        left = frame[y + 15 : y + 80, x - 58 : x - 54, 2]
        bottom = frame[y + 119 : y + 125, x - 36 : x + 36, 2]
        return bool(left.mean(axis=0).max() > 150 and bottom.mean(axis=1).max() > 135)

    def number(self, frame):
        return frame[self.y + 98 : self.y + 119, self.x - 37 : self.x + 38]


def _page_scroll_ticks(last_row_y: int) -> int:
    """Compute wheel ticks that land the row below ``last_row_y`` near ``y=250`` (centered in ``[230, 270]``)."""
    return max(4, round((last_row_y + ROW_PITCH - SCROLL_TARGET_Y) / SCROLL_PX_PER_TICK))


def _occupied(frame, x, y):
    return frame[y + 8 : y + 76, x - 46 : x - 37, 1].mean() >= 145


def _card_top(frame, x, y):
    return frame[y + 3 : min(y + 15, ITEM_VIEWPORT_BOTTOM), x - 45 : x - 34, 1].mean() > 155


def grid(frame, tab):
    """Return matched item cells and wheel ticks to the next unread row."""
    rows = _rows(frame)
    cards = []
    for y in rows:
        for x in COLUMNS:
            if not _occupied(frame, x, y):
                break
            cards.append((x, y))
    if not cards:
        return [], 0

    groups, vectors = _gallery(tab)
    samples = np.stack([_vector(frame[y - 1 : y + 94, x - 47 : x + 48]) for x, y in cards])
    scores = cv2.gemm(samples, vectors, 1, np.empty((0, 0), np.float32), 0, flags=cv2.GEMM_2_T)
    cells = []
    for (x, y), row in zip(cards, scores, strict=True):
        best, other = np.argsort(row)[-2:][::-1]
        # The card edge and the icon can be a couple of pixels out of sync
        # during a tab change. Keep the same cutoff and still verify with
        # the masked template below when only an offset matches.
        if row[best] < 0.77 and not any(
            vectors[best] @ _vector(frame[y - 1 + dy : y + 94 + dy, x - 47 : x + 48]) >= 0.77 for dy in (2, -2)
        ):
            continue
        if row[best] < 0.92 or row[best] - row[other] < 0.025:
            area = frame[y - 5 : y + 98, x - 51 : x + 52]
            first, second = sorted(
                ((item_score(area, BACKPACK_ITEMS[groups[i][0]].icon), i) for i in (best, other)), reverse=True
            )
            if first[0] < 0.58 or first[0] - second[0] < 0.045:
                continue
            best = first[1]
        group = groups[best]
        if len({BACKPACK_ITEMS[key].rarity for key in group}) > 1:
            bar = frame[y + 94 : y + 96, x + 30 : x + 42].mean(axis=(0, 1))
            rarity = np.linalg.norm(RARITY_BGR - bar, axis=1).argmin()
            group = [key for key in group if BACKPACK_ITEMS[key].rarity == rarity]
        if any(BACKPACK_ITEMS[key].grade for key in group):
            grade = _grade(frame, x, y)
            group = [key for key in group if BACKPACK_ITEMS[key].grade == grade]
        if group:
            cells.append(Cell(x, y, tuple(group)))
    # A wheel tick moves about 33.65 reference pixels. Target y=250 so the next
    # unread row clears the y=230 top cutoff without clipping the fifth row.
    next_top = rows[-1] + ROW_PITCH
    more = cards[-1][0] == COLUMNS[-1] and (
        next_top > ITEM_VIEWPORT_BOTTOM - 6 or _card_top(frame, COLUMNS[0], next_top)
    )
    return cells, _page_scroll_ticks(rows[-1]) if more else 0


def equip_rows(frame: MatLike) -> list[int]:
    """Locate visible row top edges in 1080p reference coordinates on an equipment backpack page."""
    ref = reference_frame(frame)
    return [y for y in _rows(ref) if y + 64 <= EQUIP_VIEWPORT_BOTTOM]


def _equip_row_columns(ref: MatLike, y: int) -> tuple[int, ...]:
    cols: list[int] = []
    for x in COLUMNS:
        if not _occupied(ref, x, y):
            break
        cols.append(x)
    return tuple(cols)


def equip_viewport_signature(frame: MatLike) -> MatLike:
    """Downsampled signature of the equipment card viewport ``ref[235:865, 260:1320]``."""
    ref = reference_frame(frame)
    return cv2.resize(ref[235:EQUIP_VIEWPORT_BOTTOM, 260:1320], (144, 84), interpolation=cv2.INTER_AREA)


def equip_scroll_ticks(frame: MatLike, rows: Sequence[int] | None = None) -> int:
    """Return adaptive wheel ticks when another row may lie past the bottom toolbar, else 0."""
    ref = reference_frame(frame)
    resolved_rows = equip_rows(ref) if rows is None else list(rows)
    if not resolved_rows:
        return 0
    last_cols = _equip_row_columns(ref, resolved_rows[-1])
    next_top = resolved_rows[-1] + ROW_PITCH
    more = (
        bool(last_cols)
        and last_cols[-1] == COLUMNS[-1]
        and (
            next_top > EQUIP_VIEWPORT_BOTTOM - 6
            or ref[next_top + 3 : min(next_top + 15, EQUIP_VIEWPORT_BOTTOM), 268:279, 1].mean() > 155
        )
    )
    return _page_scroll_ticks(resolved_rows[-1]) if more else 0


@lru_cache(maxsize=32)
def _equip_templates(icon_name: str) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    path = ITEM_DIR / Path(icon_name).name
    texture, m_full = item_template(path, EQUIP_ICON_SIDE)
    m_badge = m_full.copy()
    m_badge[:20, :20] = 0
    m_badge[:18, 56:] = 0
    m_badge[64:, 58:] = 0
    return texture, m_full, m_badge


def _masked_template_score(area: MatLike, texture: np.ndarray, mask: np.ndarray) -> float:
    scores = cv2.matchTemplate(area, texture, cv2.TM_CCOEFF_NORMED, mask=mask)
    scores[~np.isfinite(scores) | (scores > 1.001)] = 0
    _, score, _, (u, v) = cv2.minMaxLoc(scores)
    return float(score - color_error(area, texture, mask, u, v))


def equip_cell_score(frame: MatLike, x: int, y: int, icon: str) -> float:
    """Compute ``94x94`` dual-mask single-target match score at 1080p cell ``(x, y)`` for ``icon``."""
    ref = reference_frame(frame)
    y0 = max(0, y - 4)
    y1 = min(ref.shape[0], y + 98)
    x0 = max(0, x - 51)
    x1 = min(ref.shape[1], x + 51)
    area = ref[y0:y1, x0:x1]
    if area.shape[0] < EQUIP_ICON_SIDE or area.shape[1] < EQUIP_ICON_SIDE:
        return 0.0
    texture, m_full, m_badge = _equip_templates(icon)
    visible = EQUIP_VIEWPORT_BOTTOM - y - 4
    if visible < EQUIP_ICON_SIDE:
        if visible <= 0:
            return 0.0
        m_full = m_full.copy()
        m_badge = m_badge.copy()
        m_full[visible:] = 0
        m_badge[visible:] = 0
        if not m_full.any():
            return 0.0
    score_full = _masked_template_score(area, texture, m_full)
    if EQUIP_BADGE_RETRY_FLOOR <= score_full < EQUIP_MATCH_THRESHOLD and m_badge.any():
        return max(score_full, _masked_template_score(area, texture, m_badge))
    return score_full


@cache
def _equip_rivals(icon: str) -> tuple[str, ...]:
    slots = {t.slot for t in EQUIPMENT_TARGETS.values() if t.item.icon == icon}
    return tuple(
        t.item.icon for t in EQUIPMENT_TARGETS.values() if t.slot in slots and t.item.icon and t.item.icon != icon
    )


def match_equip_cells(
    frame: MatLike,
    icon: str,
    *,
    rows: Sequence[int] | None = None,
) -> list[tuple[int, int]]:
    """Return ``(x, y)`` 1080p coordinates of all occupied cells in ``rows`` matching ``icon``."""
    ref = reference_frame(frame)
    resolved_rows = equip_rows(ref) if rows is None else rows
    hits: list[tuple[int, int]] = []
    for y in resolved_rows:
        for x in _equip_row_columns(ref, y):
            score = equip_cell_score(ref, x, y, icon)
            if score < EQUIP_MATCH_THRESHOLD:
                continue
            # Resampling and worn-item badges can lift a similar silhouette above
            # the cutoff. Only borderline hits need the slower same-slot comparison.
            if score < EQUIP_STRONG_MATCH and any(
                equip_cell_score(ref, x, y, other) >= score - EQUIP_MATCH_MARGIN for other in _equip_rivals(icon)
            ):
                continue
            hits.append((x, y))
    return hits


def _cell_patch_diff(prev_ref: MatLike, py: int, curr_ref: MatLike, cy: int, x: int) -> float:
    base_cap = np.median(prev_ref[py + 8 : py + 16, x + 43 : x + 45].astype(np.float32), axis=(0, 1))
    base = cv2.resize(
        prev_ref[py + 4 : py + 72, x - 45 : x + 46],
        (10, 10),
        interpolation=cv2.INTER_AREA,
    ).astype(np.float32)
    best = float("inf")
    for dy in range(-3, 4):
        top = cy + 4 + dy
        bottom = cy + 72 + dy
        cap_top = cy + 8 + dy
        cap_bottom = cy + 16 + dy
        if top < 0 or bottom > curr_ref.shape[0] or cap_top < 0 or cap_bottom > curr_ref.shape[0]:
            continue
        shifted_cap = np.median(curr_ref[cap_top:cap_bottom, x + 43 : x + 45].astype(np.float32), axis=(0, 1))
        if float(np.abs(base_cap - shifted_cap).max()) >= EQUIP_OVERLAP_BADGE_THRESHOLD:
            continue
        shifted = cv2.resize(
            curr_ref[top:bottom, x - 45 : x + 46],
            (10, 10),
            interpolation=cv2.INTER_AREA,
        ).astype(np.float32)
        diff = float(np.abs(base - shifted).max())
        if diff < best:
            best = diff
    return best


def _rows_visually_identical(
    prev_ref: MatLike,
    prev_row_idx: int,
    py: int,
    curr_ref: MatLike,
    curr_row_idx: int,
    cy: int,
) -> bool:
    prev_cols = _equip_row_columns(prev_ref, py)
    curr_cols = _equip_row_columns(curr_ref, cy)
    if not prev_cols or prev_cols != curr_cols:
        return False
    skip_first = (prev_row_idx == 0 or curr_row_idx == 0) and len(prev_cols) > 1
    check_cols = prev_cols[1:] if skip_first else prev_cols
    return all(_cell_patch_diff(prev_ref, py, curr_ref, cy, x) < EQUIP_OVERLAP_PATCH_THRESHOLD for x in check_cols)


def detect_overlap_rows(
    prev_frame: MatLike,
    prev_rows: Sequence[int],
    curr_frame: MatLike,
    curr_rows: Sequence[int],
) -> int:
    """Return largest ``k`` where ``prev_rows[-k:]`` visually matches ``curr_rows[:k]`` cell-by-cell."""
    if not prev_rows or not curr_rows:
        return 0
    prev_ref = reference_frame(prev_frame)
    curr_ref = reference_frame(curr_frame)
    max_k = min(len(prev_rows), len(curr_rows))
    prev_count = len(prev_rows)
    for k in range(max_k, 0, -1):
        if all(
            _rows_visually_identical(
                prev_ref,
                prev_count - k + offset,
                prev_rows[prev_count - k + offset],
                curr_ref,
                offset,
                curr_rows[offset],
            )
            for offset in range(k)
        ):
            return k
    return 0


@dataclass(frozen=True, slots=True)
class ParticleSlot:
    x: int
    y: int
    item: int

    def number(self, frame: MatLike) -> MatLike:
        return frame[self.y + 36 : self.y + 62, self.x + 83 : self.x + 235]


@cache
def _particle_gallery() -> tuple[tuple[int, ...], np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    ids = tuple(sorted(PARTICLE_IDS))
    grays: list[np.ndarray] = []
    masks: list[np.ndarray] = []
    labs: list[np.ndarray] = []
    for pid in ids:
        bgr, mask = item_template(BACKPACK_ITEMS[pid].icon, PARTICLE_ICON_SIDE)
        grays.append(cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY).astype(np.float32))
        masks.append(mask)
        labs.append(cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB).astype(np.float32))
    mean_gray = np.mean(grays, axis=0).astype(np.uint8)
    common_mask = np.bitwise_and.reduce(masks)
    mask_bool = common_mask.astype(bool)
    t_labs = np.stack([lab[mask_bool] for lab in labs])
    return ids, mean_gray, common_mask, mask_bool, t_labs


@cache
def _particle_pill_template() -> tuple[MatLike, MatLike]:
    _, mean_gray, common_mask, _, _ = _particle_gallery()
    tpl = cv2.resize(mean_gray, (PARTICLE_PILL_ICON_SIDE, PARTICLE_PILL_ICON_SIDE), interpolation=cv2.INTER_AREA)
    msk = cv2.resize(common_mask, (PARTICLE_PILL_ICON_SIDE, PARTICLE_PILL_ICON_SIDE), interpolation=cv2.INTER_NEAREST)
    return tpl, msk


def particle_pill_pos(frame: MatLike | None) -> tuple[int, int] | None:
    """Locate the top-right elemental-particle pill even as currency digit widths shift it horizontally."""
    if not isinstance(frame, np.ndarray):
        return None
    ref = reference_frame(frame)
    tpl, msk = _particle_pill_template()
    roi = cv2.cvtColor(ref[14:82, 1150:1760], cv2.COLOR_BGR2GRAY)
    scores = cv2.matchTemplate(roi, tpl, cv2.TM_CCOEFF_NORMED, mask=msk)
    scores[~np.isfinite(scores) | (scores > 1.001)] = 0
    _, corr, _, (u, v) = cv2.minMaxLoc(scores)
    if corr < PARTICLE_PILL_CORR_MIN:
        return None
    return (min(1780, 1150 + u + 56), 14 + v + PARTICLE_PILL_ICON_SIDE // 2)


def particle_popup_left(frame: MatLike | None) -> int | None:
    """Return the left x-coordinate (1080p ref) of the open elemental-particle popup, or ``None``.

    The popup anchors beneath the right-aligned currency bar and shifts horizontally whenever
    coin or particle digit widths change, so detect its 590px bright divider band dynamically.
    """
    if not isinstance(frame, np.ndarray):
        return None
    ref = reference_frame(frame)
    col_bright = (ref[150:162, 800:1910].min(axis=2) > 175).mean(axis=0) > 0.75
    best_len = best_start = cur = 0
    for i, val in enumerate(col_bright):
        if val:
            cur += 1
            if cur > best_len:
                best_len = cur
                best_start = i - cur + 1
        else:
            cur = 0
    min_w, max_w = PARTICLE_POPUP_WIDTH_RANGE
    if not (min_w <= best_len <= max_w):
        return None
    left = 800 + best_start
    min_x, max_x = PARTICLE_POPUP_LEFT_RANGE
    if not (min_x <= left <= max_x):
        return None
    if not (
        (ref[108:148, left + 22 : left + 567].min(axis=2) > 175).mean() > 0.70
        and (ref[108:148, max(0, left - 155) : max(1, left - 13)].max(axis=2) < 90).mean() > 0.85
        and (ref[160:245, left + 22 : left + 572].min(axis=2) > 175).mean() > 0.65
    ):
        return None
    return left


def particle_popup_visible(frame: MatLike | None) -> bool:
    """Detect the translucent elemental-particle breakdown popup anchored under the top-right pill."""
    return particle_popup_left(frame) is not None


def _particle_slot_empty(ref: MatLike, cx: int, ry: int) -> bool:
    """Confirm a skipped grid slot is genuinely empty card backdrop with no text or occluded icon."""
    icon_patch = ref[ry : ry + PARTICLE_ICON_SIDE, cx : cx + PARTICLE_ICON_SIDE]
    # Include the title and progress bar: a covered icon and number alone do not prove an empty slot.
    details = ref[ry : ry + 74, cx + 83 : cx + 235]
    return bool(
        float(icon_patch.std()) < PARTICLE_EMPTY_STD_MAX
        and float(icon_patch.min(axis=2).mean()) > PARTICLE_EMPTY_BRIGHT_MIN
        and float((details.max(axis=2) < 160).mean()) < PARTICLE_EMPTY_TEXT_RATIO_MAX
    )


def particle_slots(frame: MatLike) -> list[ParticleSlot] | None:
    """Locate and color-classify every occupied particle card in the popup.

    Returns ``None`` when the popup is not open or any occupied slot is occluded,
    ambiguous, duplicated, or leaves an unexpected gap, signalling a fresh-frame retry.
    """
    ref = reference_frame(frame)
    left = particle_popup_left(ref)
    if left is None:
        return None
    ids, mean_gray, common_mask, mask_bool, t_labs = _particle_gallery()
    pad = PARTICLE_SEARCH_PAD
    side = PARTICLE_ICON_SIDE
    cols = tuple(left + dx for dx in PARTICLE_COL_OFFSETS)
    slots: list[ParticleSlot] = []
    seen: set[int] = set()
    saw_empty = False
    for ry in PARTICLE_ROWS:
        for cx in cols:
            area = ref[ry - pad : ry + side + pad, cx - pad : cx + side + pad]
            gray_area = cv2.cvtColor(area, cv2.COLOR_BGR2GRAY)
            scores = cv2.matchTemplate(gray_area, mean_gray, cv2.TM_CCOEFF_NORMED, mask=common_mask)
            scores[~np.isfinite(scores) | (scores > 1.001)] = 0
            _, corr, _, (u, v) = cv2.minMaxLoc(scores)
            if corr < PARTICLE_CORR_MIN:
                if not _particle_slot_empty(ref, cx, ry):
                    return None
                saw_empty = True
                continue
            if saw_empty:
                return None
            patch_lab = cv2.cvtColor(area[v : v + side, u : u + side], cv2.COLOR_BGR2LAB).astype(np.float32)[mask_bool]
            diff = t_labs - patch_lab[None, :, :]
            des = np.linalg.norm(diff, axis=2).mean(axis=1)
            dabs = np.linalg.norm(diff[:, :, 1:], axis=2).mean(axis=1)
            by_de = np.argsort(des)
            by_dab = np.argsort(dabs)
            best = int(by_de[0])
            if (
                best != int(by_dab[0])
                or float(des[best]) > PARTICLE_LAB_DE_MAX
                or float(dabs[best]) > PARTICLE_LAB_DAB_MAX
                or float(des[by_de[1]] - des[best]) < PARTICLE_LAB_DE_MARGIN
                or float(dabs[by_dab[1]] - dabs[best]) < PARTICLE_LAB_DAB_MARGIN
            ):
                return None
            pid = ids[best]
            if pid in seen:
                return None
            seen.add(pid)
            slots.append(ParticleSlot(cx - pad + u, ry - pad + v, pid))
    return slots
