"""Navigate directly from Building Management to a verified production recipe."""

import re
from dataclasses import dataclass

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
)

BUILDING_GRID = (0.088, 0.121, 0.800, 0.870)
BUILDING_NUMBERS = (0.090, 0.121, 0.165, 0.870)
TILE_NUMBER = re.compile(r"no\.?\s*([1-9]\d?)", re.IGNORECASE)
BUILDING_TITLE = (0.044, 0.144, 0.221, 0.197)
# The full icon must fit before ok-script scales the search and template together.
BUILDING_ICON = (0.110, 0.310, 0.212, 0.458)
MATCH_HEIGHT = 1080
RECIPE_TITLE = (0.653, 0.185, 0.797, 0.226)
QUEUE_SLOT_COUNT = 4
QUEUE_SLOT_CENTERS = tuple(0.540 + index * 0.092 for index in range(QUEUE_SLOT_COUNT))
MAX_BUILDING_SCROLLS = 10


@dataclass(frozen=True)
class ProductionStation:
    building: str
    number: int | None


@dataclass(frozen=True)
class ObservedQueue:
    slots: list[QueueSlot]
    free_slot: int | None

    @property
    def collectible(self) -> QueueSlot | None:
        """Clicking any ready item collects all finished products."""
        return next((row for row in self.slots if row.done > 0), None)


class HomeBuildingNavigator(OrderInterface):
    _active_station: ProductionStation | None = None
    _grid_anchors = None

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
            self.find_one(
                feature, box=self.box_of_screen(*BUILDING_ICON), threshold=0.65, frame=frame, target_height=MATCH_HEIGHT
            )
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

    def _building_views(self, *, down, after=None):
        return self._scroll_views(
            BUILDING_GRID, lambda: self._building_scroll(down=down), MAX_BUILDING_SCROLLS, after=after
        )

    def _next_production_frame(self):
        frame = self.next_frame()
        if frame is None:
            raise OrderReadError("Screenshot timed out while reading home production")
        return frame

    def _scroll_views(self, region, scroll, limit, *, after=None):
        """Yield the initial view unless already checked, then each changed view."""
        if after is None:
            after = self._next_production_frame()
            yield after
        previous = perceptual_hash(crop(after, *region))
        for _ in range(limit):
            scroll()
            frame = self._next_production_frame()
            fingerprint = perceptual_hash(crop(frame, *region))
            if hamming_distance(previous, fingerprint) <= 2:
                return
            yield frame
            previous = fingerprint

    def _building_icon_center(self, x, y):
        # A tile name sits to the left of its icon. Keep the central artwork,
        # above the status ribbon, to find this building after it gets busy.
        column = min(3, max(0, int((x - BUILDING_GRID[0]) / 0.181)))
        return 0.169 + column * 0.181, y + 0.077

    def _grid_tile_numbers(self, words):
        for label, _, y in words:
            if match := TILE_NUMBER.fullmatch(label):
                yield int(match[1]), y + 0.108

    @staticmethod
    def _number_pixels(frame, x, y):
        # A small static label survives changes to the timer and product artwork.
        return crop(frame, x - 0.028, y - 0.012, x + 0.028, y + 0.012).tobytes()

    def _station_words(self, frame, station):
        if station.number is not None and self._grid_anchors is not None:
            for word, pixels in self._grid_anchors.items():
                if pixels == self._number_pixels(frame, *word[1:]):
                    return [word]
            # Any reliable numbered row locates the columns of a known station.
            words = self._words(frame, BUILDING_NUMBERS)
            if any(self._grid_tile_numbers(words)):
                return words
        return self._words(frame, BUILDING_GRID)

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

    def _building_pages(self, station=None):
        try:
            self.leave_building()
        except WaitFailedException as exc:
            raise OrderReadError("Could not reach Building Management") from exc

        if station is None:
            # Discovery must enumerate all instances, even those with identical icons.
            for _ in self._building_views(down=False):
                pass
            for frame in self._building_views(down=True):
                yield frame, self._words(frame, BUILDING_GRID)
            return

        frame = self._next_production_frame()
        words = self._station_words(frame, station)
        yield frame, words
        # A numbered tile tells us which way to scroll. If OCR misses it, search
        # on the way up as well as down instead of blindly resetting the list.
        visible = next((number for number, y in self._grid_tile_numbers(words) if 0.19 < y < 0.82), None)
        down_first = station.number is not None and visible is not None and station.number > visible
        for down in (down_first, not down_first):
            views = self._building_views(down=down, after=frame)
            for frame in views:
                yield frame, self._station_words(frame, station)

    def _building_targets(self, frame, words, building):
        _, feature = BUILDINGS[building]
        for name, x, y in words:
            if self._production_match(building, name):
                yield self._building_icon_center(x, y)
        if feature is None:
            return
        area = self.box_of_screen(*BUILDING_GRID)
        height, width = frame.shape[:2]
        for match in self.find_feature(feature, frame=frame, box=area, threshold=0.76, target_height=MATCH_HEIGHT):
            x, y = match.center()
            yield x / width, y / height

    def _discover_stations(self, buildings):
        self._grid_anchors = {}
        numbers = {building: set() for building in buildings}
        for frame, words in self._building_pages():
            for word in words:
                label, x, y = word
                if TILE_NUMBER.fullmatch(label) and 0.14 < y < 0.81:
                    self._grid_anchors[word] = self._number_pixels(frame, x, y)
                    break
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
        for frame, words in self._building_pages(station):
            if station.number is not None:
                target = self._grid_tile_target(words, station.number)
            else:
                targets = self._building_targets(frame, words, station.building)
                target = next((target for target in targets if 0.19 < target[1] < 0.82), None)
            if target is not None:
                self.click(*target, after_sleep=1)
                selected = self._wait_view(
                    lambda current: self._on_building(current, station.building), station.building
                )
                self._active_station = station
                return selected
        raise OrderReadError(f"Building not found: {station.building} / {station.number}")
