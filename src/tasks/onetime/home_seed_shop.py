"""Stage seed quantities, submit batch purchases, and verify the refreshed shop."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING
from unicodedata import normalize

import cv2
import numpy as np

from src.data.page import page_claim_popup
from src.image.stability import hamming_distance, perceptual_hash

if TYPE_CHECKING:
    from src.core.base_game_task import BaseGameTask


_GRID = (86, 241, 800, 978)
_TITLE = (325, 140, 575, 212)
_BATCH = (510, 978, 778, 1028)
_BATCH_ON = (638, 988, 690, 1016)
_BATCH_OFF = (716, 988, 770, 1016)
_DETAIL_NAME = (1200, 715, 1565, 778)
_DETAIL_STOCK = (1600, 715, 1776, 781)
_DETAIL_QUANTITY = (1454, 885, 1534, 941)
_MINIMUM_BUTTON = (1225, 889, 1280, 944)
_MAXIMUM_BUTTON = (1701, 889, 1757, 944)
_BATCH_PURCHASE = (1550, 985, 1775, 1030)
_NUMBER = re.compile(r"^\s*\d+\s*$")
_MINIMUM_LABEL = re.compile(r"^\s*MIN\s*$", re.IGNORECASE)
_MAXIMUM_LABEL = re.compile(r"^\s*MAX\s*$", re.IGNORECASE)
_COLUMNS = (178, 358, 537, 717)
_ROW_HEIGHT = 234
_VISIBLE_TITLES = (255, 793)
_MAX_SHOP_PAGES = 16


@dataclass(frozen=True)
class _Card:
    column: int
    title_y: float
    product: str
    limit: int | None
    sold_out: bool


def _box(task, coordinates):
    x, y, right, bottom = coordinates
    return task.box_of_screen(x / 1920, y / 1080, right / 1920, bottom / 1080)


def _ocr(task, frame, coordinates, match, **kwargs):
    return task.ocr(box=_box(task, coordinates), frame=frame, match=match, threshold=0.65, **kwargs)


def _number(text):
    match = re.search(r"\d+\s*$", normalize("NFKC", text))
    return int(match[0]) if match else None


def _shop_frame(task, frame):
    return bool(_ocr(task, frame, _TITLE, task.lang.home.seed_shop))


def _batch_status(task, frame):
    home = task.lang.home
    labels = _ocr(task, frame, _BATCH, [home.seed_shop_batch, home.seed_shop_batch_on, home.seed_shop_batch_off])
    names = [label.name for label in labels]
    if not all(
        any(pattern.search(name) for name in names)
        for pattern in (home.seed_shop_batch, home.seed_shop_batch_on, home.seed_shop_batch_off)
    ):
        return None
    on = np.median(_box(task, _BATCH_ON).crop_frame(frame))
    off = np.median(_box(task, _BATCH_OFF).crop_frame(frame))
    # The selected half of the segmented control is white, the other is translucent.
    if abs(on - off) < 32 or max(on, off) < 170:
        return None
    return bool(on > off)


def _wait_frame(task, matches):
    for frame in task.loop(time_out=3, raise_if_time_out=False):
        if frame is not None and matches(frame):
            return frame
    return None


def _cards(task, frame):
    home = task.lang.home
    hits = _ocr(task, frame, _GRID, [home.seed_product, home.seed_shop_stock, home.seed_shop_sold_out])
    screen_height, screen_width = frame.shape[:2]
    columns = [[] for _ in _COLUMNS]
    for hit in hits:
        x, y = hit.center()
        x, y = x * 1920 / screen_width, y * 1080 / screen_height
        column = min(range(len(_COLUMNS)), key=lambda i: abs(_COLUMNS[i] - x))
        if abs(_COLUMNS[column] - x) <= 80:
            columns[column].append((y, hit.name))

    cards = []
    for column, labels in enumerate(columns):
        titles = [
            (y, name[: match.end()])
            for y, name in labels
            if (match := home.seed_product.search(name)) and _VISIBLE_TITLES[0] <= y <= _VISIBLE_TITLES[1]
        ]
        for y, product in titles:
            stock = next(
                (name for yy, name in labels if abs(yy - y - 128) <= 23 and home.seed_shop_stock.search(name)), None
            )
            sold_out = any(home.seed_shop_sold_out.search(name) for yy, name in labels if 53 <= yy - y <= 93)
            cards.append(_Card(column, y, product.strip(), _number(stock) if stock else None, sold_out))
        # The selected-quantity overlay can obscure the product title. Its stock badge stays readable.
        for y, stock in labels:
            title_y = y - 128
            if (
                home.seed_shop_stock.search(stock)
                and _VISIBLE_TITLES[0] <= title_y <= _VISIBLE_TITLES[1]
                and not any(abs(title_y - title) <= 23 for title, _ in titles)
            ):
                cards.append(_Card(column, title_y, "", _number(stock), False))
    cards.sort(key=lambda card: card.title_y)
    return _complete_rows(task, frame, cards)


def _complete_rows(task, frame, cards):
    """Confirm OCR covers the geometry of every fully visible card."""
    if not cards:
        return []
    first = cards[0].title_y
    groups = {}
    for card in cards:
        row = round((card.title_y - first) / _ROW_HEIGHT)
        groups.setdefault(row, []).append(card)
    low, high = _VISIBLE_TITLES
    ordered = []
    first_row = -1 if first - _ROW_HEIGHT >= low else 0
    for row in range(first_row, int((high - first) / _ROW_HEIGHT) + 1):
        current = groups.get(row, [])
        y = np.median([card.title_y for card in current]) if current else first + row * _ROW_HEIGHT
        seen = {card.column for card in current}
        for column, x in enumerate(_COLUMNS):
            # Occupied cards, including sold-out ones, have a separate dark price footer.
            body = _box(task, (x - 50, y + 141, x + 50, y + 157)).crop_frame(frame)
            footer = _box(task, (x - 50, y + 173, x + 50, y + 186)).crop_frame(frame)
            if np.median(body) - np.median(footer) >= 25 and column not in seen:
                return []
        ordered.extend(sorted(current, key=lambda card: card.column))
    return ordered if len(ordered) == len(cards) else []


def _white_quantity(image):
    # Keep only the white counter on the selected card's otherwise dark header.
    mask = np.where(np.min(image, axis=2) > 174, 0, 255).astype(np.uint8)
    padded = np.pad(mask, 6, constant_values=255)
    return cv2.resize(cv2.cvtColor(padded, cv2.COLOR_GRAY2BGR), None, fx=2, fy=2, interpolation=cv2.INTER_LINEAR)


def _maximum_control(task, frame):
    if _ocr(task, frame, _MAXIMUM_BUTTON, _MAXIMUM_LABEL):
        return True
    # A pointer over MAX can obscure its short label. The same bar still shows MIN and its value.
    return bool(_ocr(task, frame, _MINIMUM_BUTTON, _MINIMUM_LABEL) and _detail_quantity(task, frame))


def _detail_quantity(task, frame):
    hits = _ocr(task, frame, _DETAIL_QUANTITY, _NUMBER, target_height=2160)
    return _number(hits[0].name) if len(hits) == 1 else None


def _selected_quantity(task, frame, card):
    y = card.title_y
    right = _COLUMNS[card.column] + 76
    coordinates = (right - 45, y - 20, right, y + 15)
    crop = _box(task, coordinates).crop_frame(frame)
    if np.median(crop) >= 145:
        return None
    hits = _ocr(task, frame, coordinates, _NUMBER, frame_processor=_white_quantity)
    return _number(hits[0].name) if len(hits) == 1 else None


def _detail_matches(task, frame, card):
    names = _ocr(task, frame, _DETAIL_NAME, task.lang.home.seed_product)
    return any(not card.product or card.product in name.name for name in names)


def _stage_card(task, frame, card):
    if card.sold_out:
        return frame
    quantity = _selected_quantity(task, frame, card)
    if card.limit is not None and card.limit == quantity:
        return frame
    if not _shop_frame(task, frame) or _batch_status(task, frame) is not True:
        return None
    # Click the body of the recognized seed card, below the header's remove control.
    x, y = _COLUMNS[card.column], card.title_y + 72
    task.click(_box(task, (x - 2, y - 2, x + 2, y + 2)))

    def detail_ready(current):
        return (
            _detail_matches(task, current, card)
            and _selected_quantity(task, current, card) is not None
            and (card.limit == 1 or _maximum_control(task, current))
        )

    detail = _wait_frame(task, detail_ready)
    if detail is None or not _shop_frame(task, detail):
        return None
    limit = card.limit
    if limit is None:
        limits = _ocr(task, detail, _DETAIL_STOCK, task.lang.home.seed_shop_stock)
        limit = _number(limits[0].name) if len(limits) == 1 else None
        if limit is None:
            return None
    if limit <= 0:
        return None
    if limit == 1:
        return detail if _selected_quantity(task, detail, card) == 1 else None

    # The MAX control is above the bottom purchase action and has its own verified OCR region.
    task.click(_box(task, _MAXIMUM_BUTTON))

    def maximum_selected(current):
        if not _detail_matches(task, current, card):
            return False
        return _detail_quantity(task, current) == limit and _selected_quantity(task, current, card) == limit

    return _wait_frame(task, maximum_selected)


def _grid_view(task):
    for frame in task.loop(time_out=3, raise_if_time_out=False):
        if frame is not None and _shop_frame(task, frame) and (cards := _cards(task, frame)):
            return frame, cards
    return None


def _same_grid_view(task, before, after):
    previous_frame, previous_cards = before
    current_frame, current_cards = after
    if len(previous_cards) != len(current_cards):
        return False
    for previous, current in zip(previous_cards, current_cards, strict=True):
        if previous.column != current.column or abs(previous.title_y - current.title_y) > 8:
            return False
        # Compare the seed illustration and price inside each card. The translucent gaps,
        # surrounding animation and changing OCR of selected titles do not track scroll position.
        x = _COLUMNS[previous.column]
        y = previous.title_y
        box = _box(task, (x - 49, y + 29, x + 49, y + 185))
        if (
            hamming_distance(
                perceptual_hash(box.crop_frame(previous_frame)), perceptual_hash(box.crop_frame(current_frame))
            )
            > 4
        ):
            return False
    return True


def _page_staged(task, frame):
    cards = _cards(task, frame)
    return bool(cards) and all(
        card.sold_out or (card.limit is not None and _selected_quantity(task, frame, card) == card.limit)
        for card in cards
    )


def _open_batch_view(task):
    frame = _wait_frame(task, lambda current: _shop_frame(task, current) and _batch_status(task, current) is not None)
    if frame is None:
        task.log_warning("栗栗花种子小铺或批量购买开关无法确认")
        return None
    if not _batch_status(task, frame):
        task.click(_box(task, _BATCH_ON))
        frame = _wait_frame(task, lambda current: _shop_frame(task, current) and _batch_status(task, current) is True)
        if frame is None:
            task.log_warning("栗栗花小铺未能切到批量购买模式")
    return frame


def _stage_seed_page(task, frame, cards):
    for card in cards:
        frame = _stage_card(task, frame, card)
        if frame is None:
            task.log_warning(f"未能核对 {card.product or '种子商品'} 的批量数量")
            return None
    frame = _wait_frame(task, lambda current: _shop_frame(task, current) and _page_staged(task, current))
    if frame is None:
        task.log_warning("种子列表的批量数量未能全部核对")
    return frame


def _scroll_seed_view(task, grid, before):
    for _ in range(2):
        task.scroll(*grid.center(), -3, after_sleep=0.45)
        after = _grid_view(task)
        if after is None:
            task.log_warning("翻页后无法确认完整的种子列表")
            return None, False
        if not _same_grid_view(task, before, after):
            return after, True
        before = after
    return before, False


def stage_seed_cart(task: "BaseGameTask") -> list[np.ndarray]:
    """Stage the open seed list without placing an order, for purchase preview."""
    frame = _open_batch_view(task)
    if frame is None:
        return []
    staged = []
    grid = _box(task, _GRID)
    for _ in range(_MAX_SHOP_PAGES):
        cards = _cards(task, frame)
        if not cards:
            task.log_warning("种子列表有无法识别的商品")
            return []
        frame = _stage_seed_page(task, frame, cards)
        if frame is None:
            return []
        staged.append(frame.copy())
        view, moved = _scroll_seed_view(task, grid, (staged[-1], _cards(task, frame)))
        if view is None:
            return []
        if not moved:
            return staged
        frame = view[0]
    task.log_warning("未能确认种子列表底部")
    return []


def _submit_seed_page(task, frame):
    buttons = _ocr(task, frame, _BATCH_PURCHASE, task.lang.home.seed_shop_buy_all)
    if len(buttons) != 1 or _batch_status(task, frame) is not True:
        task.log_warning("无法确认种子商店的全部购买按钮")
        return False
    if task.click(buttons[0]) is False:
        task.log_warning("未能点击种子商店的全部购买按钮")
        return False

    # This shop submits immediately. Only a recognized reward overlay acknowledges the order.
    received = False
    for current in task.loop(time_out=12, raise_if_time_out=False):
        if current is None:
            continue
        if task._ui_page_appear_in_frame(page_claim_popup, current):
            if not received:
                task.click(task.safe_box)
                received = True
        elif received and _shop_frame(task, current):
            return True
    task.log_warning("未能确认种子购买结果并返回商店")
    return False


def _stock_state(cards):
    return [(card.limit, card.sold_out) for card in cards]


def purchase_seed_cart(task: "BaseGameTask", *, reopen_shop: Callable[[], bool]) -> list[np.ndarray]:
    """Buy each visible batch and keep evidence from a complete sold-out scan."""
    frame = _open_batch_view(task)
    if frame is None:
        return []

    evidence = []
    grid = _box(task, _GRID)
    for _ in range(3 * _MAX_SHOP_PAGES):
        cards = _cards(task, frame)
        if not cards:
            task.log_warning("种子列表有无法识别的商品")
            return []
        if all(card.sold_out for card in cards):
            evidence.append(frame.copy())
            view, moved = _scroll_seed_view(task, grid, (evidence[-1], cards))
            if view is None:
                return []
            if not moved and all(card.sold_out for card in view[1]):
                return evidence
            if len(evidence) >= _MAX_SHOP_PAGES:
                break
            frame = view[0]
            continue

        before = frame.copy(), cards
        frame = _stage_seed_page(task, frame, cards)
        if frame is None or not _submit_seed_page(task, frame):
            return []

        # Stock updates sort depleted goods below the available rows. Reopen to refresh stock
        # and verify from the first page again, discarding evidence taken before the reorder.
        if not reopen_shop() or (refreshed := _open_batch_view(task)) is None:
            task.log_warning("购买后无法重新打开种子商店核对库存")
            return []
        refreshed_cards = _cards(task, refreshed)
        if _stock_state(cards) == _stock_state(refreshed_cards) and _same_grid_view(
            task, before, (refreshed, refreshed_cards)
        ):
            task.log_warning("购买后种子库存没有显示变化，已停止重复提交")
            return []
        evidence.clear()
        frame = refreshed
    task.log_warning("未能在扫描上限内确认所有种子售罄")
    return []
