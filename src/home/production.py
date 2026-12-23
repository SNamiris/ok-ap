"""Recipe and queue controls for one building."""

import re
from collections.abc import Callable, Generator
from dataclasses import dataclass

import cv2
from cv2.typing import MatLike

from src.data.feature_list import FeatureList
from src.data.home_buildings import HomeBuilding
from src.data.home_orders import CRAFTS_BY_BUILDING
from src.data.home_recipes import HomeRecipe
from src.home.buildings import BuildingNavigator
from src.home.execution import POST_START_ERRORS, BatchStart
from src.home.reading import HomeReadError, clean, item_name, ratio, read_batch_duration
from src.image.home_items import crop, reference_frame
from src.image.home_recipes import (
    RECIPE_GRID,
    active_recipe_tab,
    active_recipe_tab_index,
    find_recipe_cards,
    has_red_ingredient_count,
    matches_recipe_detail,
    material_choice_info,
    material_slot_selected,
    recipe_tab_active_at,
    recipe_tab_pos,
    visible_recipe_tabs,
)
from src.image.numeric_ocr import decode_digit_pair, recognize_crops
from src.image.production_queue import has_queue_action, split_queue_count
from src.image.stability import RegionSettle, hamming_distance, perceptual_hash, stability_sample
from src.interaction.cloud_game import CloudInteraction, cloud_scroll_budget

QUEUE_CAPACITY = 4
IDLE_SLOT_BOX = (0.105, 0.510, 0.165, 0.866)
QUALITY_SWITCH = (0.636, 0.483, 0.827, 0.546)
UPGRADE_CHANCE = (0.758, 0.348, 0.877, 0.409)
QUANTITY_ROW_Y = 0.762
QUANTITY_MIN_X = 0.657
QUANTITY_MINUS_X = 0.678
QUANTITY_PLUS_X = 0.835
QUANTITY_MAX_X = 0.858
PICKER_USE_POS: tuple[float, float] = (0.729, 0.694)
PICKER_CLOSE_POS: tuple[float, float] = (0.822, 0.264)
QUEUE_CLAIM_BOX = (0.210, 0.490, 0.248, 0.883)
QUEUE_SLOT_CENTERS = tuple(0.540 + index * 0.092 for index in range(QUEUE_CAPACITY))
# The panel leans right. Keep the text crops clear of the badge on lower rows.
QUEUE_SLOT_SHIFTS = tuple(index * 0.0017 for index in range(QUEUE_CAPACITY))
MAX_RECIPE_SCROLLS = 18
SCROLL_AFTER_SLEEP = 0.0
SCROLL_SETTLE_POLL = 0.05
ALL_RECIPES_TAB = 201
RESONANCE_ALL_TAB = 7001
KILN_TAB_LABELS = (0.245, 0.185, 0.627, 0.224)
RECIPE_TAB_LABELS = {
    301: "production",
    303: "decoration",
    1008: "merchandise",
    1009: "adventure",
    7002: "starbond_cards",
    7003: "memories",
    ALL_RECIPES_TAB: "all_recipes",
}


class RecipeNotFoundError(HomeReadError):
    """The requested recipe could not be located in the building."""


class InsufficientMaterials(RuntimeError):
    """The preview showed red counts before clicking Start."""


class BatchUnconfirmed(RuntimeError):
    """Start may have succeeded. Never repeat the click for this batch."""


@dataclass(frozen=True, slots=True)
class StartedBatch:
    slot: int
    quantity: int
    started: float


def production_quantity(frame, read_text):
    """A narrow crop can turn a valid 17 into a confident 1 on the 1080p cooking screen."""
    if frame is None:
        return None
    region = (0.730, 0.735, 0.798, 0.789)
    value = read_text(frame, region)
    if not value and frame.shape[0] <= 900:
        digits = crop(frame, *region)
        value = read_text(cv2.resize(digits, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC), (0, 0, 1, 1))
    return int(value) if value.isdecimal() else None


def slot_digits(frame, index):
    y = QUEUE_SLOT_CENTERS[index]
    shift = QUEUE_SLOT_SHIFTS[index]
    return split_queue_count(crop(frame, 0.154 + shift, y - 0.017, 0.222 + shift, y + 0.018))


def count_idle_slots(task, frame: MatLike) -> int:
    """生产建筑和孵化桩共用左侧四格队列。"""
    return len(
        task.find_feature(
            FeatureList.home_production_idle,
            box=task.box_of_screen(*IDLE_SLOT_BOX),
            frame=frame,
            limit=QUEUE_CAPACITY,
        )
    )


def scroll_views(
    panel,
    region,
    scroll: Callable[[], None],
    limit: int,
    *,
    ticks: int = 0,
) -> Generator[MatLike, None, None]:
    """只交付停稳后的新页面。触边回弹或连续三次无位移才判定边界。"""
    previous = None
    misses = pages = 0
    settle: RegionSettle | None = None
    timeout = 5 + limit * 2 + cloud_scroll_budget(panel.task, ticks, limit + 3)
    for frame in panel.task.loop(timeout, raise_if_time_out=False):
        if frame is None or not panel.on_building(frame):
            if settle is not None:
                settle.reset_baseline()
            continue
        view = crop(frame, *region)
        sample = stability_sample(view)
        if settle is not None and not settle.update(sample, panel.task.active_time()):
            panel.task.sleep(SCROLL_SETTLE_POLL)
            continue
        fingerprint = perceptual_hash(view)
        if previous is not None and hamming_distance(previous, fingerprint) <= 2:
            misses += 1
            if misses >= 3 or (settle is not None and settle.bounced(sample)):
                return
        else:
            yield frame
            if pages >= limit:
                return
            pages += 1
            misses = 0
            previous = fingerprint
        scroll()
        settle = RegionSettle(sample, panel.task.active_time())
    raise HomeReadError("Screenshot timed out while scrolling recipes")


def select_card(panel, frame, cards, selected):
    """同图标可能对应多个配方。按当前帧的置信度依次查找，每次点选后先核对详情。"""
    candidates = cards(frame)
    if not candidates:
        return None
    for index in range(len(candidates)):
        for current in panel.task.loop(2.5, raise_if_time_out=False):
            if current is None or not panel.on_building(current):
                continue
            if selected(current):
                return current
            options = cards(current)
            if index < len(options):
                panel.task.click_box(options[index], after_sleep=0.45)
    return None


def open_material_picker(panel, recipe, center):
    x, y = center
    for frame in panel.task.loop(5, raise_if_time_out=False):
        if frame is None:
            continue
        if material_choice_info(frame):
            return frame
        if panel.on_recipe(frame, recipe):
            panel.task.click(x / 1920, y / 1080, after_sleep=0.4)
    raise HomeReadError("Cannot open the material picker")


def apply_material_choice(panel, recipe, x=None, *, valid=None):
    """弹窗里只操作本帧核实的选项。x 为空时仅关闭，选中后才可点使用。"""
    closing = False
    for frame in panel.task.loop(6, raise_if_time_out=False):
        if frame is None:
            continue
        if material_choice_info(frame):
            if x is not None:
                if valid is not None and not valid(frame, x):
                    continue
                if not material_slot_selected(reference_frame(frame), x):
                    panel.task.click(x / 1920, 420 / 1080, after_sleep=0.35)
                    continue
            panel.task.click(*(PICKER_CLOSE_POS if x is None else PICKER_USE_POS), after_sleep=0.4)
            closing = True
        elif closing and panel.on_recipe(frame, recipe):
            return frame
    raise HomeReadError(f"Could not confirm material choice for {recipe.name}")


class ProductionPanel:
    def __init__(self, nav: BuildingNavigator, building: HomeBuilding):
        if building not in CRAFTS_BY_BUILDING:
            raise ValueError(f"Unsupported production building: {building}")
        self.nav = nav
        self.task = nav.task
        self.building = building

    def on_building(self, frame) -> bool:
        return self.nav.on_building(frame, self.building)

    def count_idle_slots(self, frame: MatLike | None) -> int | None:
        """空位连续排在队尾。模板漏检或转场不能当作满位或开工证据。"""
        if frame is None:
            return None
        free = count_idle_slots(self.task, frame)
        for index in range(QUEUE_CAPACITY - free):
            y, shift = QUEUE_SLOT_CENTERS[index], QUEUE_SLOT_SHIFTS[index]
            action = crop(frame, 0.2175 + shift, y - 0.032, 0.2375 + shift, y + 0.005)
            if not has_queue_action(action) and not slot_digits(frame, index):
                return None
        return free

    def _require_building(self, frame):
        if not self.on_building(frame):
            raise HomeReadError("The production building changed")

    def read_queue(self, label):
        previous = None
        for frame in self.task.loop(5, raise_if_time_out=False):
            if frame is None or not self.on_building(frame):
                previous = None
                continue
            free = self.count_idle_slots(frame)
            if free is not None and free == previous:
                return frame, free
            previous = free
            self.task.sleep(0.1)
        raise HomeReadError(f"Could not verify {label}")

    def _words(self, frame, region):
        h, w = frame.shape[:2]
        return [
            (b.name, b.center()[0] / w, b.center()[1] / h) for b in self.task.ocr(*region, frame=frame, threshold=0.55)
        ]

    def _text(self, frame, region):
        words = sorted(self._words(frame, region), key=lambda word: word[1])
        return clean("".join(word for word, _, _ in words))

    def _production_match(self, key, text):
        original = clean(text).casefold()
        name = item_name(text).casefold()
        spellings = (original, name) if original != name else (name,)
        for match in self.task.lang.home_production.matchers_for_all_locales(key):
            if isinstance(match, re.Pattern):
                if any(match.fullmatch(spelling) for spelling in spellings):
                    return True
            elif name == item_name(match).casefold():
                return True
        return False

    def on_recipe(self, frame, recipe: HomeRecipe):
        return self.on_building(frame) and matches_recipe_detail(frame, recipe, self.building)

    def next_frame(self):
        frame = self.task.next_frame()
        if frame is None:
            raise HomeReadError("Screenshot timed out while reading home production")
        return frame

    def _scroll_views(self, region, scroll, limit, *, ticks: int = 0):
        """Yield the initial view and each changed view, including the last page."""
        return scroll_views(self, region, scroll, limit, ticks=ticks)

    def _select_visible_recipe(self, frame, recipe: HomeRecipe):
        return select_card(
            self,
            frame,
            lambda current: find_recipe_cards(current, recipe, self.building),
            lambda current: self.on_recipe(current, recipe),
        )

    def _search_recipe_panel(self, frame, recipe: HomeRecipe, *, selection_checked=False):
        if not selection_checked and self.on_recipe(frame, recipe):
            return frame
        if (selected := self._select_visible_recipe(frame, recipe)) is not None:
            return selected
        # Round the calibrated wheel steps down to keep the next row clear of the viewport edge.
        if self.building.compact_cards:
            page_scroll = -18  # Four rows of square cards.
        elif self.building.tabs:
            page_scroll = -16  # Four rows of wide cards below a tab bar.
        else:
            page_scroll = -21  # Five rows of wide cards.
        for _ in self._scroll_views(
            RECIPE_GRID,
            lambda: self.task.scroll_relative(0.46, 0.49, 90, after_sleep=SCROLL_AFTER_SLEEP),
            MAX_RECIPE_SCROLLS,
            ticks=90,
        ):
            pass
        views = self._scroll_views(
            RECIPE_GRID,
            lambda: self.task.scroll_relative(0.46, 0.49, page_scroll, after_sleep=SCROLL_AFTER_SLEEP),
            MAX_RECIPE_SCROLLS,
            ticks=page_scroll,
        )
        for current in views:
            if self.on_recipe(current, recipe):
                return current
            if (selected := self._select_visible_recipe(current, recipe)) is not None:
                return selected
        return None

    def _required_recipe_tab(self, recipe: HomeRecipe) -> int | None:
        grouped = (HomeBuilding.WORKBENCH, HomeBuilding.WORKSHOP, HomeBuilding.RESONANCE)
        if self.building in grouped and recipe.tab_id in self.building.tabs:
            return recipe.tab_id
        return None

    def _kiln_tabs(self, frame):
        # The compact kiln can also show a single, ungrouped grid. Its recipe
        # tab_id (0 or 1008) does not describe the fusion / conversion header.
        tabs = {}
        for label, x, y in self._words(frame, KILN_TAB_LABELS):
            for key in ("elemental_fusion", "elemental_conversion"):
                if self._production_match(key, label):
                    tabs[key] = (x, y - 0.033)
                    break
        return tabs

    def _open_fusion(self, recipe):
        for frame in self.task.loop(6, raise_if_time_out=False):
            if frame is None or not self.on_building(frame):
                continue
            if self.on_recipe(frame, recipe):
                return frame
            target = self._kiln_tabs(frame).get("elemental_fusion")
            if target is None:
                continue
            active = recipe_tab_active_at(frame, target[0])
            if active:
                return frame
            if active is False:
                self.task.click(*target, after_sleep=0.45)
        raise RecipeNotFoundError("The required recipe tab could not be read: elemental_fusion")

    def open_recipe(self, frame, recipe: HomeRecipe):
        if self.on_recipe(frame, recipe):
            return frame

        if self.building is HomeBuilding.ELEMENTAL_KILN and self._kiln_tabs(frame):
            frame = self._open_fusion(recipe)
            if self.on_recipe(frame, recipe):
                return frame

        required_tab = self._required_recipe_tab(recipe)
        if self.building is HomeBuilding.RESONANCE:
            # Keep the already open all-recipes page when the card is visible.
            active = active_recipe_tab(frame, self.building)
            if active is None:
                required_tab = None
            elif active == RESONANCE_ALL_TAB and (selected := self._select_visible_recipe(frame, recipe)) is not None:
                return selected
        if required_tab is None:
            selected = self._search_recipe_panel(frame, recipe, selection_checked=True)
            if selected is not None:
                return selected
            if (
                self.building in (HomeBuilding.COOKING_POT, HomeBuilding.COOKING_SHOP)
                and active_recipe_tab(frame, self.building) != ALL_RECIPES_TAB
            ):
                required_tab = ALL_RECIPES_TAB

        if required_tab is not None:
            for current in self.task.loop(6, raise_if_time_out=False):
                if current is None or not self.on_building(current):
                    continue
                tabs = visible_recipe_tabs(current, self.building)
                if tabs is None or required_tab not in tabs:
                    continue
                target = tabs.index(required_tab)
                active = active_recipe_tab_index(current, len(tabs))
                if active is None:
                    continue
                if active == target:
                    if (selected := self._search_recipe_panel(current, recipe)) is not None:
                        return selected
                    break
                self.task.click(*recipe_tab_pos(len(tabs), target), after_sleep=0.45)
            else:
                label = RECIPE_TAB_LABELS.get(required_tab, str(required_tab))
                raise RecipeNotFoundError(f"The required recipe tab could not be read: {label}")

        raise RecipeNotFoundError(f"Recipe details could not be verified: {recipe.name}")

    def _quality_control(self, frame):
        for label, x, y in self._words(frame, QUALITY_SWITCH):
            if self._production_match("prefer_high_quality", label):
                return "high", x, y
            if self._production_match("prefer_low_quality", label):
                return "low", x, y
        return None

    def _quantity(self, frame):
        return production_quantity(frame, self._text)

    def no_upgrade_chance(self, frame):
        return self._production_match("no_upgrade_chance", self._text(frame, UPGRADE_CHANCE))

    def refresh_quality(self, recipe: HomeRecipe, target, *, force=False):
        # 手动改过原料时标签不会变化。需要刷新时先确认反向选项，再切回目标。
        priority = None
        for frame in self.task.loop(10, raise_if_time_out=False):
            if frame is None or not self.on_recipe(frame, recipe) or not (control := self._quality_control(frame)):
                continue
            if priority is None:
                priority = target
                if control[0] == target and (force or target == "high"):
                    priority = "low" if target == "high" else "high"
            if control[0] == priority:
                if priority == target:
                    return frame
                priority = target
            self.task.click(*control[1:], after_sleep=0.30)
        raise HomeReadError(f"Cannot verify {target} ingredient priority")

    has_red_ingredient_count = staticmethod(has_red_ingredient_count)

    def _cloud_quantity_frames(self):
        """A frozen WebRTC image can be returned repeatedly in different arrays."""
        capture = getattr(self.task.executor, "method", None)
        last = None
        for frame in self.task.loop(30, raise_if_time_out=False):
            if getattr(self.task.executor, "method", None) is not capture:
                raise HomeReadError("Cloud capture changed while setting production quantity")
            stamp = getattr(capture, "stream_frame_id", None)
            if isinstance(stamp, tuple) and len(stamp) == 2 and stamp[1] is not None:
                if last is not None and last[0] != stamp[0]:
                    raise HomeReadError("Cloud stream changed while setting production quantity")
                if stamp == last:
                    self.task.sleep(0.05)
                    continue
                last = stamp
            elif last is not None:
                frame = None
            yield frame

    def _cloud_quantity(self, verify, limit: int):
        """Use only in-game buttons so the cloud IME never receives focus."""
        previous = max_from = plus_from = sent_from = None
        stable_at = retry_at = settle_at = first_sent = 0.0
        retry_delay = 1.0
        stable_for = 0.1
        try_max = limit > 8
        held_plus = False
        for frame in self._cloud_quantity_frames():
            now = self.task.active_time()
            if frame is None or not verify(frame):
                previous = max_from = plus_from = None
                continue
            number = 0 if self.has_red_ingredient_count(frame) else self._quantity(frame)
            if number is None:
                previous = None
                continue
            if number != previous:
                if previous is not None and number < previous:
                    max_from = None
                previous = number
                stable_at = now + (0.1 if number == sent_from else stable_for)
                if sent_from is not None and number != sent_from:
                    # A slow reply must also slow retries of a later correction in the opposite direction.
                    retry_delay = max(retry_delay, now - first_sent + 0.2)
            if now < max(stable_at, settle_at) or (number == sent_from and now < retry_at):
                self.task.sleep(0.12)
                continue
            if number in (0, limit):
                return frame, number
            # Only a visible increase after MAX can establish a lower cap.
            # A stalled button or a series of successful + clicks cannot.
            if max_from is not None and max_from < number < limit:
                return frame, number

            hold = 0.02
            if number > limit:
                try_max = False
                # After a long press overshoots, step back instead of cycling through MIN again.
                reset = not held_plus and number - limit >= min(limit, 16)
                x = QUANTITY_MIN_X if reset else QUANTITY_MINUS_X
            elif try_max or (number == plus_from and 1 < number < limit <= 8):
                # A stalled small batch may already be at its cap. Reset and ask MAX to prove it.
                try_max = True
                x = QUANTITY_MIN_X if number in (max_from, plus_from) and number > 1 else QUANTITY_MAX_X
            else:
                x = QUANTITY_PLUS_X
                if limit - number > 12:
                    hold = 0.85
                    held_plus = True

            accepted = self.task.click(x, QUANTITY_ROW_Y, down_time=hold, after_sleep=0)
            sent = self.task.active_time()
            if number != sent_from:
                first_sent = sent
            sent_from = number
            retry_at = sent + retry_delay
            # A single tap has exactly one step of feedback. MAX/MIN and a long press can
            # show intermediate values. After a retry, replies to the first and last click
            # can arrive the whole retry span apart. Allow another reply window for jitter.
            multi = hold > 0.02 or x in (QUANTITY_MIN_X, QUANTITY_MAX_X)
            settle_at = retry_at if multi else sent
            stable_for = 0.35 if multi else 0.1
            if sent > first_sent:
                stable_for = sent - first_sent + retry_delay
            max_from = number if x == QUANTITY_MAX_X and accepted is not False else None
            plus_from = number if x == QUANTITY_PLUS_X and accepted is not False else None
            previous = None
        raise HomeReadError("Could not verify cloud production quantity")

    def _quantity_preview(self, verify, limit=None):
        """少输一位、失焦或吞回车都会留下旧值。每次重新聚焦并输入整个数量。"""
        if limit is not None and isinstance(self.task.executor.interaction, CloudInteraction):
            return self._cloud_quantity(verify, limit)
        previous = entered_from = None
        retry_at = 0.0
        for frame in self.task.loop(8, raise_if_time_out=False):
            if frame is None or not verify(frame):
                previous = entered_from = None
                continue
            number = 0 if self.has_red_ingredient_count(frame) else self._quantity(frame)
            if number is None:
                previous = None
                continue
            if number == previous:
                if not number or limit is None or number == limit:
                    return frame, number
                # Only accept a game-imposed cap after a visible change. A
                # subsequence of the requested digits can also be a lost key.
                if entered_from is not None and number != entered_from and number < limit:
                    digits = iter(str(limit))
                    if not all(digit in digits for digit in str(number)):
                        return frame, number
            if limit is not None and number and number != limit and self.task.active_time() >= retry_at:
                entered_from = None
                # 等输入框聚焦并选中旧值，回车后避开点击涟漪，再由新帧确认实际数量。
                if self.task.click(0.765, QUANTITY_ROW_Y, after_sleep=0.15) is not False:
                    typed = all(self.task.send_key(digit, after_sleep=0.05) is not False for digit in str(limit))
                    accepted = self.task.send_key("enter", after_sleep=0.5)
                    if typed and accepted is not False:
                        entered_from = number
                retry_at = self.task.active_time() + 0.8
                previous = None
            else:
                previous = number
                self.task.sleep(0.1)
        raise HomeReadError("Could not verify production quantity preview")

    def start_batch(
        self,
        recipe: HomeRecipe,
        requested: int,
        *,
        selection_ok: Callable[[MatLike], bool] | None = None,
        expected_free: int | None = None,
        before_start: Callable[[int, int], None] | None = None,
    ) -> StartedBatch:
        """先记一笔待核对，只有原预览和空位持续不变才允许重发。"""
        if type(requested) is not int or requested <= 0:
            raise ValueError("Batch size must be positive")
        limit = min(requested, recipe.batch_limit) if recipe.batch_limit is not None else requested

        def verify(current):
            return self.on_recipe(current, recipe) and (selection_ok is None or selection_ok(current))

        frame, actual = self._quantity_preview(verify, limit=limit)
        if type(actual) is not int or not 0 <= actual <= limit:
            raise HomeReadError(f"Unsafe production quantity preview for {recipe.name}: {actual!r}")
        if actual == 0:
            raise InsufficientMaterials(f"Insufficient ingredients for {recipe.name}")

        def same_preview(current):
            return verify(current) and not self.has_red_ingredient_count(current) and self._quantity(current) == actual

        duration = None

        def first_free(current):
            nonlocal duration
            self._require_building(current)
            free = self.count_idle_slots(current)
            if free is None:
                raise HomeReadError("Unknown production queue")
            if free <= 0 or (expected_free is not None and free != expected_free):
                return None
            duration = read_batch_duration(self.task, current)
            if duration is None:
                raise HomeReadError(f"Cannot read production duration for {recipe.name} × {actual}")
            return QUEUE_CAPACITY - free

        def reserve(count):
            if duration is None:
                raise HomeReadError("Missing production duration")
            if before_start is not None:
                before_start(count, duration)

        attempt = BatchStart(self.task)
        try:
            slot = attempt.submit(frame, actual, first_free=first_free, same_preview=same_preview, before_start=reserve)
            if slot is None:
                raise HomeReadError("Production queue changed before confirming the batch")
            previous = None
            free_before = QUEUE_CAPACITY - slot
            for current in attempt.frames:
                if current is None:
                    previous = None
                    attempt.reset_observation()
                    continue
                try:
                    self._require_building(current)
                    free = self.count_idle_slots(current)
                except HomeReadError:
                    attempt.stop_retry()
                    previous = None
                    continue
                if free is None:
                    # A missing count can mask an occupied slot or a changed
                    # preview. Continue observing but never send another click.
                    attempt.stop_retry()
                    previous = None
                    continue
                occupied = free != free_before
                total = self.slot_quantity(current, slot) if free == previous == free_before - 1 else None
                previous = free
                if attempt.confirm(current, actual, occupied=occupied, total=total):
                    return StartedBatch(slot, actual, self.task.active_time())
                self.task.sleep(0.1)
            raise BatchUnconfirmed(f"Could not confirm {recipe.name} in slot {slot + 1}")
        except POST_START_ERRORS as exc:
            if not attempt.sent or attempt.slot is None:
                raise
            raise BatchUnconfirmed(f"Could not confirm {recipe.name} in slot {attempt.slot + 1}") from exc

    def has_collection_basket(self, frame, index: int) -> bool:
        # The swinging basket changes angle and background colour across frames.
        y = QUEUE_SLOT_CENTERS[index]
        return bool(
            self.task.find_one(
                FeatureList.home_hatch_collect,
                box=self.task.box_of_screen(QUEUE_CLAIM_BOX[0], y - 0.05, QUEUE_CLAIM_BOX[2], y + 0.04),
                frame=frame,
                use_gray_scale=True,
                threshold=0.70,
            )
        )

    def slot_progress(self, frame, index: int):
        y = QUEUE_SLOT_CENTERS[index]
        # The slash can disappear in general OCR at 720p. Preserve digit count,
        # including a genuine zero completed quantity on a newly started row.
        if pair := slot_digits(frame, index):
            readings = recognize_crops(self.task.executor.ocr_lib(), [image for image, _ in pair])
            counts = decode_digit_pair(pair, readings) if readings is not None else None
            if counts is not None and counts[0] <= counts[1]:
                return str(counts[0]), counts[1]
        region = (0.150, y - 0.016, 0.208, y + 0.018)
        number = ratio(self._text(frame, region))
        if number is None:
            count = crop(frame, region[0], region[1], 0.196, region[3])
            count = cv2.resize(count, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
            text = self._text(count, (0, 0, 1, 1))
            number = ratio(text)
            # A completed batch can display the same number on both sides of the slash.
            if (
                number is None
                and (repeated := re.fullmatch(r"([1-9]\d{0,4})1\1", text))
                and self.has_collection_basket(frame, index)
            ):
                number = repeated[1], int(repeated[1])
        if number is not None and number[0].isdecimal() and int(number[0]) <= number[1]:
            return number
        return None

    def slot_quantity(self, frame, index):
        progress = self.slot_progress(frame, index)
        return progress[1] if progress else None
