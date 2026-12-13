"""Navigate directly from Building Management to a verified production recipe."""

import re
from dataclasses import dataclass

import cv2
from ok import WaitFailedException

from src.data.home_products import (
    BUILDINGS,
    HOME_PRODUCTS,
)
from src.data.page import page_home_building
from src.image.stability import hamming_distance, perceptual_hash
from src.tasks.home_orders.interface import (
    OrderInterface,
    OrderReadError,
    QueueSlot,
    clean,
    crop,
    is_workshop,
    item_name,
    ratio,
)

BUILDING_GRID = (0.088, 0.121, 0.800, 0.870)
BUILDING_TITLE = (0.044, 0.144, 0.221, 0.197)
RECIPE_TITLE = (0.653, 0.185, 0.797, 0.226)
QUEUE_WORDS = (0.149, 0.500, 0.237, 0.874)
QUEUE_SLOT_COUNT = 4
QUEUE_SLOT_CENTERS = tuple(0.540 + index * 0.092 for index in range(QUEUE_SLOT_COUNT))
MAX_BUILDING_SCROLLS = 10


@dataclass(frozen=True)
class ProductionStation:
    building: str
    number: int | None


@dataclass(frozen=True)
class ObservedQueue:
    slots: list[tuple[QueueSlot, int]]
    has_free_slot: bool


class HomeBuildingNavigator(OrderInterface):
    _active_station: ProductionStation | None = None

    def _production_match(self, key, text, *, suffix=False):
        original = clean(text).casefold()
        name = item_name(text).casefold()
        spellings = (original, name) if original != name else (name,)
        for match in self.lang.home_production.matchers_for_all_locales(key):
            if isinstance(match, re.Pattern):
                if any(
                    match.fullmatch(spelling)
                    or (suffix and any(m.end() == len(spelling) for m in match.finditer(spelling)))
                    for spelling in spellings
                ):
                    return True
            else:
                expected = item_name(match).casefold()
                if name == expected or (suffix and name.endswith(expected)):
                    return True
        return False

    def _words(self, frame, region):
        words = super()._words(frame, region)
        if region != QUEUE_WORDS:
            return words

        recovered = []
        for y in QUEUE_SLOT_CENTERS:
            if any(abs(word_y - y) < 0.028 and ratio(word) for word, _, word_y in words):
                continue
            finished = any(
                abs(word_y - (y + 0.029)) < 0.019 and self._production_match("queue_finished", word)
                for word, _, word_y in words
            )
            if finished:
                number = self._text(frame, (0.154, y - 0.015, 0.207, y + 0.018))
            elif any(x < 0.196 and abs(word_y - y) < 0.014 and clean(word).isdecimal() for word, x, word_y in words):
                # The slash in a running count such as 0/9 can be read as a digit.
                count = crop(frame, 0.150, y - 0.016, 0.196, y + 0.018)
                enlarged = cv2.resize(count, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
                number = self._text(enlarged, (0, 0, 1, 1))
                if not ratio(number):
                    # In the kitchen, even enlarged 0/6 can look like 016.
                    # Widen the glyphs and require a real slash before crediting a batch.
                    wide = cv2.resize(count, None, fx=2, fy=1)
                    number = self._text(wide, (0, 0, 1, 1))
            else:
                continue
            amount = ratio(number)
            if not amount and finished and (repeated := re.fullmatch(r"([1-9]\d{0,4})1\1", number)):
                amount = repeated[1], int(repeated[1])
            if amount and amount[0].isdecimal() and int(amount[0]) <= amount[1]:
                recovered.append((f"{amount[0]}/{amount[1]}", 0.18, y))
        return words + recovered

    def _on_building(self, frame, building):
        if frame is None:
            return False
        if self._production_match(building, self._text(frame, BUILDING_TITLE)):
            return is_workshop(frame) or not self._ui_page_appear_in_frame(page_home_building, frame)
        # The book may obscure the building name, especially in the Japanese UI.
        feature = BUILDINGS[building][1]
        if feature is None or not is_workshop(frame):
            return False
        return (
            self.find_one(feature, box=self.box_of_screen(0.1224, 0.3454, 0.2010, 0.4389), threshold=0.65, frame=frame)
            is not None
        )

    def _on_product(self, frame, station, product):
        if self._active_station != station or not self._on_building(frame, station.building):
            return False
        quality = HOME_PRODUCTS[product].selectable_quality
        for region in (RECIPE_TITLE, (0.653, 0.185, 0.874, 0.226)):
            title = clean(self._text(frame, region))
            if self._production_match(product, title, suffix=quality):
                return True
            if (
                quality
                and title.endswith(")")
                and self._production_match(product, title.rsplit("(", 1)[0], suffix=True)
            ):
                return True
        return False

    def leave_building(self):
        frame = self._next_production_frame()
        if is_workshop(frame) or (self._active_station and self._on_building(frame, self._active_station.building)):
            self.send_key("esc", after_sleep=0.6)
        self._active_station = None
        if not self.ui_ensure(page_home_building):
            raise OrderReadError("Could not return to Building Management")

    def _building_scroll(self, *, down):
        self.scroll_relative(0.5, 0.5, -9 if down else 9, after_sleep=0.45)

    def _next_production_frame(self):
        frame = self.next_frame()
        if frame is None:
            raise OrderReadError("Screenshot timed out while reading home production")
        return frame

    def _scroll_views(self, region, scroll, limit):
        """Yield the initial view and each changed view, including the last page."""
        previous = None
        for index in range(limit + 1):
            frame = self._next_production_frame()
            fingerprint = perceptual_hash(crop(frame, *region))
            if previous is not None and hamming_distance(previous, fingerprint) <= 2:
                return
            yield frame
            previous = fingerprint
            if index < limit:
                scroll()

    def _building_icon_center(self, x, y):
        # A tile name sits to the left of its icon. Keep the central artwork,
        # above the status ribbon, to find this building after it gets busy.
        column = min(3, max(0, int((x - BUILDING_GRID[0]) / 0.181)))
        return 0.169 + column * 0.181, y + 0.077

    def _grid_tile_numbers(self, words):
        for label, _, y in words:
            if match := re.fullmatch(r"no\.?\s*([1-9]\d?)", label, re.IGNORECASE):
                yield int(match[1]), y + 0.108

    def _grid_tile_target(self, words, number):
        row, column = divmod(number - 1, 4)
        reference = min(self._grid_tile_numbers(words), key=lambda item: abs((item[0] - 1) // 4 - row), default=None)
        if reference is None:
            return None
        other, y = reference
        y += (row - (other - 1) // 4) * 0.284
        return (0.169 + column * 0.181, y) if 0.19 < y < 0.82 else None

    def _grid_tile_at(self, words, x, y):
        column = min(3, max(0, round((x - 0.169) / 0.181)))
        for number, center_y in self._grid_tile_numbers(words):
            if abs(center_y - y) < 0.047:
                return ((number - 1) // 4) * 4 + column + 1
        return None

    def _building_pages(self, *, try_current=False):
        try:
            self.leave_building()
        except WaitFailedException as exc:
            raise OrderReadError("Could not reach Building Management") from exc

        if try_current:
            yield self._next_production_frame()
        for _ in self._scroll_views(BUILDING_GRID, lambda: self._building_scroll(down=False), MAX_BUILDING_SCROLLS):
            pass
        yield from self._scroll_views(BUILDING_GRID, lambda: self._building_scroll(down=True), MAX_BUILDING_SCROLLS)

    def _building_targets(self, frame, words, building):
        _, feature = BUILDINGS[building]
        for name, x, y in words:
            if self._production_match(building, name):
                yield self._building_icon_center(x, y)
        if feature is None:
            return
        area = self.box_of_screen(*BUILDING_GRID)
        height, width = frame.shape[:2]
        for match in self.find_feature(feature, frame=frame, box=area, threshold=0.76):
            x, y = match.center()
            yield x / width, y / height

    def _discover_stations(self, buildings):
        numbers = {building: set() for building in buildings}
        for frame in self._building_pages():
            words = self._words(frame, BUILDING_GRID)
            for building in buildings:
                for x, y in self._building_targets(frame, words, building):
                    if 0.19 < y < 0.82:
                        numbers[building].add(self._grid_tile_at(words, x, y))
        return {
            building: [ProductionStation(building, number) for number in sorted(value for value in found if value)]
            or ([ProductionStation(building, None)] if found else [])
            for building, found in numbers.items()
        }

    def _open_station(self, station):
        frame = self._next_production_frame()
        if self._active_station == station and self._on_building(frame, station.building):
            return frame
        for frame in self._building_pages(try_current=True):
            words = self._words(frame, BUILDING_GRID)
            targets = self._building_targets(frame, words, station.building)
            if station.number is not None:
                fallback = self._grid_tile_target(words, station.number)
                targets = (target for target in targets if self._grid_tile_at(words, *target) == station.number)
                target = next((target for target in targets if 0.19 < target[1] < 0.82), fallback)
            else:
                target = next((target for target in targets if 0.19 < target[1] < 0.82), None)
            if target is not None:
                self.click(*target)
                selected = self._wait_view(
                    lambda current: self._on_building(current, station.building), station.building
                )
                self._active_station = station
                return selected
        raise OrderReadError(f"Building not found: {station.building} / {station.number}")
