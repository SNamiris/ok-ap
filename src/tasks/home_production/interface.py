"""Verified selection, quantity input and production queue observation."""

import cv2

from src.data.home_products import (
    COOKING_POT,
    COOKING_SHOP,
    ELEMENTAL_KILN,
    HOME_PRODUCTS,
    RESONANCE,
    WORKBENCH,
    WORKSHOP,
)
from src.image.production_queue import split_queue_count
from src.tasks.home_orders.interface import OrderReadError, QueueSlot, crop, item_name
from src.tasks.home_production.navigator import (
    MATCH_HEIGHT,
    QUEUE_SLOT_CENTERS,
    HomeBuildingNavigator,
    ObservedQueue,
)

RECIPE_GRID = (0.245, 0.155, 0.627, 0.861)
QUALITY_SWITCH = (0.636, 0.483, 0.827, 0.546)
INGREDIENT_COUNTS = ((0.676, 0.373), (0.703, 0.469), (0.777, 0.496), (0.840, 0.489))
QUANTITY_ROW_Y = 0.762
MAX_RECIPE_SCROLLS = 18
RECIPE_TABS = {
    COOKING_POT: ("all_recipes",),
    COOKING_SHOP: ("all_recipes",),
    WORKBENCH: ("merchandise", "exploration_tools", "other_recipes"),
    WORKSHOP: ("merchandise", "exploration_tools", "other_recipes"),
    ELEMENTAL_KILN: ("elemental_fusion", "elemental_conversion"),
    RESONANCE: ("starbond_cards", "memories"),
}


class ProductionInterface(HomeBuildingNavigator):
    def _recipe_cards(self, frame, product, *, tabbed=False, compact=False):
        names = [
            item_name(label).casefold()
            for label in self.lang.home_production.matchers_for_all_locales(product)
            if isinstance(label, str)
        ]
        top = 0.242 if tabbed else RECIPE_GRID[1]
        # The workbench can put a card directly over the split. Scan the seam after the two halves.
        seam = (0.398, 0.474)
        columns = (
            ((RECIPE_GRID[0], RECIPE_GRID[2]),) if compact else ((RECIPE_GRID[0], 0.436), (0.436, RECIPE_GRID[2]), seam)
        )
        found = False
        for left, right in columns:
            if (left, right) == seam and found:
                break
            for label, x, y in self._words(frame, (left, top, right, RECIPE_GRID[3])):
                name = item_name(label).casefold().rstrip(".。…")
                if self._production_match(product, name) or (
                    len(name) >= 3 and any(value.startswith(name) for value in names)
                ):
                    found = True
                    yield x, y
                elif compact and any(value in name for value in names):
                    yield from self._split_cooking_card_label(frame, product, x, y, top)

    def _split_cooking_card_label(self, frame, product, x, y, top):
        # A broad OCR pass can combine adjacent food names on the same row.
        column_width = 0.067
        centers = (0.306 + column * column_width for column in range(5))
        for center in sorted(centers, key=lambda center: abs(center - x))[:2]:
            region = (center - column_width / 2, max(top, y - 0.017), center + column_width / 2, y + 0.017)
            for label, card_x, card_y in self._words(frame, region):
                if self._production_match(product, label):
                    yield card_x, card_y

    def _recipe_tab_positions(self, frame, building):
        tabs = RECIPE_TABS.get(building)
        if not tabs:
            return {}
        positions = {}
        for label, x, y in self._words(frame, (0.245, 0.185, 0.627, 0.224)):
            for tab in tabs:
                if self._production_match(tab, label):
                    positions[tab] = (x, y - 0.033)
                    break
        return positions

    def _select_visible_recipe(self, frame, station, product, *, tabbed):
        feature = HOME_PRODUCTS[product].feature
        if feature is not None:
            threshold = 0.87 if product in ("softwood_board", "hardwood_board") else 0.78
            grid = self.box_of_screen(0.248, 0.224, 0.633, 0.865)
            card = self.find_one(feature, frame=frame, box=grid, threshold=threshold, target_height=MATCH_HEIGHT)
            if card is not None:
                self.click(*card.center())
                try:
                    return self._wait_view(lambda current: self._on_product(current, station, product), product, 1.5)
                except OrderReadError:
                    frame = self._next_production_frame()
        offsets = ((0, -0.055), (0, 0), (0.075, 0)) if tabbed else ((0, 0), (0, -0.055), (0.075, 0))
        compact = station.building in (COOKING_POT, COOKING_SHOP)
        for x, y in self._recipe_cards(frame, product, tabbed=tabbed, compact=compact):
            for dx, dy in offsets:
                self.click(min(x + dx, RECIPE_GRID[2] - 0.012), y + dy)
                try:
                    return self._wait_view(lambda current: self._on_product(current, station, product), product, 1.5)
                except OrderReadError:
                    continue
        return None

    def _search_recipe_panel(self, frame, station, product, *, tabbed, title_checked=False):
        if not title_checked and self._on_product(frame, station, product):
            return frame
        if (selected := self._select_visible_recipe(frame, station, product, tabbed=tabbed)) is not None:
            return selected
        self.scroll_relative(0.46, 0.49, 90, after_sleep=0.35)
        views = self._scroll_views(
            RECIPE_GRID,
            lambda: self.scroll_relative(0.46, 0.49, -5, after_sleep=0.30),
            MAX_RECIPE_SCROLLS,
        )
        for current in views:
            if self._on_product(current, station, product):
                return current
            if (selected := self._select_visible_recipe(current, station, product, tabbed=tabbed)) is not None:
                return selected
        return None

    def _open_product(self, station, product, *, frame=None):
        if frame is None:
            frame = self._open_station(station)
        if self._on_product(frame, station, product):
            return frame
        cooking = station.building in (COOKING_POT, COOKING_SHOP)
        if cooking:
            # Recent dishes can be selected without reading or changing tabs.
            selected = self._select_visible_recipe(frame, station, product, tabbed=True)
            if selected is not None:
                return selected
        tabs = self._recipe_tab_positions(frame, station.building)
        preferred_tab = "all_recipes" if cooking else HOME_PRODUCTS[product].preferred_tab
        preferred = tabs.pop(preferred_tab, None)
        if preferred is None and station.building == WORKSHOP and preferred_tab == "merchandise":
            preferred = (0.477, 0.168)
        if cooking and preferred is None:
            raise OrderReadError("The All recipes tab could not be found")
        tabbed = preferred is not None or bool(tabs)
        if preferred is not None:
            self.click(*preferred, after_sleep=0.45)
            frame = self._next_production_frame()
        if (
            selected := self._search_recipe_panel(
                frame, station, product, tabbed=tabbed, title_checked=preferred is None
            )
        ) is not None:
            return selected
        for point in tabs.values():
            self.click(*point, after_sleep=0.45)
            if (
                selected := self._search_recipe_panel(self._next_production_frame(), station, product, tabbed=True)
            ) is not None:
                return selected
        raise OrderReadError(f"Recipe details could not be verified: {product}")

    def _quality_control(self, frame):
        for label, x, y in self._words(frame, QUALITY_SWITCH):
            if self._production_match("prefer_high_quality", label):
                return "high", x, y
            if self._production_match("prefer_low_quality", label):
                return "low", x, y
        return None

    def _quantity(self, frame):
        quantity = super()._quantity(frame)
        if quantity is not None:
            return quantity
        # A slim digit can touch the standard crop's top edge on cooking panels.
        value = self._text(frame, (0.730, 0.735, 0.798, 0.789))
        if not value and frame.shape[0] <= 900:
            digits = crop(frame, 0.730, 0.735, 0.798, 0.789)
            value = self._text(cv2.resize(digits, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC), (0, 0, 1, 1))
        return int(value) if value.isdecimal() else None

    def _refresh_quality(self, station, product, target, frame, control=None):
        def at_priority(frame, priority=None):
            nonlocal control
            if not self._on_product(frame, station, product):
                return False
            found = self._quality_control(frame)
            if found is None or (priority is not None and found[0] != priority):
                return False
            control = found
            return True

        control = control or self._quality_control(frame)
        if control is None:
            frame = self._wait_view(at_priority, "ingredient quality control")
        assert control is not None
        # Only force a material refresh if the current preference shows a shortage.
        if control[0] == target and not self._has_red_ingredient_count(frame):
            return frame
        opposite = "low" if target == "high" else "high"
        priorities = (opposite, target) if control[0] == target else (target,)
        for priority in priorities:
            self.click(*control[1:], after_sleep=0.30)
            frame = self._wait_view(
                lambda frame, expected=priority: at_priority(frame, expected), f"{priority} ingredient quality priority"
            )
        return frame

    @staticmethod
    def _has_red_ingredient_count(frame):
        height, width = frame.shape[:2]
        for x, y in INGREDIENT_COUNTS:
            number = crop(frame, x - 0.035, y - 0.012, x + 0.035, y + 0.012)
            hue, saturation, brightness = cv2.split(cv2.cvtColor(number, cv2.COLOR_BGR2HSV))
            red = ((hue <= 9) | (hue >= 173)) & (saturation >= 108) & (brightness >= 175)
            _, _, glyphs, _ = cv2.connectedComponentsWithStats(red.astype("uint8"))
            # Only count red marks with the size of a digit. Nearby ingredient artwork can also be red.
            if any(
                top > 0
                and top + h < number.shape[0]
                and width * 0.001 <= w <= width * 0.013
                and height * 0.007 <= h <= height * 0.021
                and area >= 0.16 * w * h
                for _, top, w, h, area in glyphs[1:]
            ):
                return True
        return False

    def _wait_quantity_preview(self, verify, limit=None):
        previous = None

        def settled(frame):
            nonlocal previous
            number = None
            if verify(frame):
                number = 0 if self._has_red_ingredient_count(frame) else (self._quantity(frame) or None)
            if number is not None and limit is not None and number > limit:
                number = None
            unchanged = number is not None and number == previous
            previous = number
            return unchanged

        frame = self._wait_view(settled, "production quantity preview")
        assert previous is not None
        return frame, previous

    def _enqueue_batch(self, remaining, *, verify, before_start, after_start):
        self.click(0.865, QUANTITY_ROW_Y, after_sleep=0.4)
        frame, actual = self._wait_quantity_preview(verify)
        if remaining is not None and actual > remaining:
            self.click(0.765, QUANTITY_ROW_Y)
            for digit in str(remaining):
                self.send_key(digit)
            self.send_key("enter", after_sleep=0.4)
            frame, actual = self._wait_quantity_preview(verify, limit=remaining)
        if actual == 0:
            return 0
        try:
            index = self._free_slot(frame)
        except OrderReadError:
            # Retry a transient queue read only while the same batch is still ready.
            frame = self._wait_view(
                lambda current: (
                    verify(current)
                    and self._quantity(current) == actual
                    and not self._has_red_ingredient_count(current)
                ),
                "the same production quantity",
            )
            index = self._free_slot(frame)
        if index is None:
            return None
        before_start(actual)
        self.click(0.820, 0.839)
        after_start(actual, index)
        return actual

    def _read_queue(self, frame, indices, *, read_counts=True):
        # The position of an idle label is authoritative even when an older
        # batch's progress is obscured. Keep its screen index, not a row count.
        fields = []
        images = []
        for index in indices:
            y = QUEUE_SLOT_CENTERS[index]
            pair = split_queue_count(crop(frame, 0.154, y - 0.017, 0.222, y + 0.018))
            if pair is None:
                images.append(crop(frame, 0.150, y - 0.008, 0.222, y + 0.031))
            elif read_counts:
                images.extend(image for image, _ in pair)
            else:
                continue
            fields.append((index, pair))
        if not images:
            return ObservedQueue([], None)

        reader = self.executor.ocr_lib()
        results = reader.ocr(images, det=False, cls=False) if reader is not None else None
        if not results or not results[0] or len(results[0]) != len(images):
            raise OrderReadError("Could not read the building queue")
        readings = iter(results[0])
        slots = []
        free_slot = None
        for index, pair in fields:
            if pair is None:
                label, confidence = next(readings)
                if free_slot is None and confidence >= 0.55 and self._matches("queue_idle", label):
                    free_slot = index
                continue
            values = []
            for _, digits in pair:
                text, confidence = next(readings)
                if confidence >= 0.85 and len(text) == digits and text.isascii() and text.isdecimal():
                    values.append(int(text))
            if len(values) == 2 and 0 <= values[0] <= values[1] and values[1] > 0:
                slots.append(QueueSlot(QUEUE_SLOT_CENTERS[index], *values))
        # A confirmed idle row is sufficient even when another batch is unreadable.
        # Otherwise only visible progress in every row can establish a full queue.
        if len(indices) > 1 and free_slot is None and len(slots) != len(indices):
            raise OrderReadError("Could not read the building queue")
        return ObservedQueue(slots, free_slot)

    def _observed_slot(self, frame, index):
        queue = self._read_queue(frame, (index,))
        return queue.slots[0] if queue.slots else None

    def _observed_queue(self, frame):
        return self._read_queue(frame, range(len(QUEUE_SLOT_CENTERS)))

    def _free_slot(self, frame):
        return self._read_queue(frame, range(len(QUEUE_SLOT_CENTERS)), read_counts=False).free_slot
