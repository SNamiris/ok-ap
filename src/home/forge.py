"""Automation panel and target-equipment wave runner for the equipment forge (HomeBuilding.FORGE)."""

from collections import Counter
from collections.abc import Callable, Generator, Mapping
from dataclasses import dataclass
from enum import Enum
from itertools import chain

from cv2.typing import MatLike
from ok import WaitFailedException
from ok.feature.Box import Box

from src.core.base_game_task import BaseGameTask
from src.data.feature_list import FeatureList
from src.data.home_buildings import HomeBuilding
from src.data.home_forging import (
    EquipmentTarget,
    difficulty_slot_index,
    forge_ui_slots,
)
from src.data.home_recipes import ForgingRecipe
from src.data.page import PageNotFoundError, page_home
from src.home.buildings import BuildingNavigator
from src.home.harvest import claim_home
from src.home.inventory import HomeInventory
from src.home.production import (
    QUEUE_CAPACITY,
    BatchUnconfirmed,
    InsufficientMaterials,
    RecipeNotFoundError,
    apply_material_choice,
    open_material_picker,
    scroll_views,
    select_card,
)
from src.home.reading import HomeReadError, recognize
from src.image.home_buildings import matches_building_detail
from src.image.home_forge import (
    FORGE_CARD_GRID,
    FORGE_IDLE_SLOT_BOX,
    FORGE_INGREDIENT_PLACEMENTS,
    FORGE_QUANTITY_BOX,
    FORGE_QUEUE_CLAIM_BOX,
    active_difficulty_index,
    find_forge_set_cards,
    forge_quantity_controls_visible,
    forge_slot_has_red_count,
    forge_targeting_unset,
    has_forge_red_ingredient_count,
    matches_forge_recipe_detail,
    matches_forge_set_any_tier,
    picker_option_columns,
    picker_option_has_red_count,
    selected_forge_option,
)
from src.image.home_items import crop, reference_frame
from src.image.home_recipes import material_slot_selected

FORGE_SCROLL_POS: tuple[float, float] = (0.322, 0.500)
FORGE_SCROLL_TOP_TICKS = 200
FORGE_SCROLL_ROW_TICKS = -55
MAX_FORGE_SCROLLS = 8

FORGE_MIN_POS: tuple[float, float] = (0.5231, 0.9044)
FORGE_MINUS_POS: tuple[float, float] = (0.5446, 0.9044)
FORGE_PLUS_POS: tuple[float, float] = (0.6825, 0.9043)
FORGE_MAX_POS: tuple[float, float] = (0.7040, 0.9043)
FORGE_START_POS: tuple[float, float] = (0.8859, 0.9009)


class ForgeRecipeLockedError(HomeReadError):
    """The selected equipment set or difficulty tier is locked (Start button replaced by Go to Commission)."""


class ForgeStatus(Enum):
    IN_PROGRESS = "制作中"
    COMPLETED = "已完成"
    OUT_OF_MATERIALS = "原材料不足"
    RECIPE_LOCKED = "该套装或难度尚未解锁"
    RECIPE_NOT_FOUND = "未找到配方"
    BUILDING_NOT_FOUND = "未找到建筑"
    BUSY = "队列被占用"
    READ_FAILED = "无法读取锻造铺界面"
    UNCONFIRMED = "批次待核对"


@dataclass(slots=True)
class ForgeRunResult:
    equipment: EquipmentTarget
    target: int
    current_count: int = 0
    checked: bool = False
    baseline: int | None = None
    done: int = 0
    started: int = 0
    in_flight: int = 0
    claimed_batches: int = 0
    active_recipe_key: str | None = None
    active_recipe: ForgingRecipe | None = None
    status: ForgeStatus = ForgeStatus.IN_PROGRESS


class ForgePanel:
    """Single-building controls for the equipment forge."""

    SETTLE_FRAMES = 3
    SETTLE_INTERVAL = 0.14

    def __init__(self, nav: BuildingNavigator, *, before_start: Callable[[int], None] | None = None) -> None:
        self.nav = nav
        self.task = nav.task
        self.building = HomeBuilding.FORGE
        self.before_start = before_start
        # Only stacks shared with a board reservation need a fresh, per-wave limit.
        self.surplus: dict[int, int] = {}

    def on_building(self, frame: MatLike | None) -> bool:
        return frame is not None and self.nav.on_building(frame, self.building)

    def on_set(self, frame: MatLike | None, recipe: ForgingRecipe) -> bool:
        return self.on_building(frame) and matches_forge_set_any_tier(frame, recipe)

    def on_recipe(self, frame: MatLike | None, recipe: ForgingRecipe) -> bool:
        return self.on_building(frame) and matches_forge_recipe_detail(frame, recipe)

    def next_frame(self) -> MatLike:
        frame = self.task.next_frame()
        if frame is None:
            raise HomeReadError("Screenshot timed out while reading the forge")
        return frame

    def count_idle_slots(self, frame: MatLike | None) -> int | None:
        if frame is None:
            return None
        return len(
            self.task.find_feature(
                FeatureList.home_production_idle,
                box=self.task.box_of_screen(*FORGE_IDLE_SLOT_BOX),
                threshold=0.80,
                frame=frame,
                limit=QUEUE_CAPACITY,
            )
        )

    def find_claim_baskets(self, frame: MatLike | None) -> list[Box]:
        """Observe ready baskets in the tilted queue without clicking them."""
        if frame is None:
            return []
        hits = self.task.find_feature(
            FeatureList.home_hatch_collect,
            box=self.task.box_of_screen(*FORGE_QUEUE_CLAIM_BOX),
            use_gray_scale=True,
            threshold=0.72,
            frame=frame,
            limit=QUEUE_CAPACITY,
        )
        ordered = sorted(hits, key=lambda box: box.y)
        deduped: list[Box] = []
        for box in ordered:
            if not deduped or abs(box.y - deduped[-1].y) > max(16, box.height // 2):
                deduped.append(box)
        return deduped[:QUEUE_CAPACITY]

    def count_claim_baskets(self, frame: MatLike | None) -> int | None:
        """Count ready baskets in the tilted queue (observe only, never collected in-panel)."""
        if frame is None:
            return None
        return len(self.find_claim_baskets(frame))

    def read_queue(
        self,
        label: str = "forge queue",
        *,
        accept: Callable[[MatLike, int, int], bool] | None = None,
        timeout: float = 6.0,
        stable_frames: int | None = None,
    ) -> tuple[MatLike, int, int]:
        """Confirm ``(idle_slots, claim_baskets)`` remain identical across consecutive frames (observe only)."""
        required = self.SETTLE_FRAMES if stable_frames is None else max(2, stable_frames)
        previous: tuple[int, int] | None = None
        streak = 0
        for frame in self.task.loop(timeout, raise_if_time_out=False):
            if frame is None or not self.on_building(frame):
                previous = None
                streak = 0
                self.task.sleep(0.10)
                continue
            idle = self.count_idle_slots(frame)
            baskets = self.count_claim_baskets(frame)
            if idle is None or baskets is None or idle + baskets > QUEUE_CAPACITY:
                previous = None
                streak = 0
                self.task.sleep(0.10)
                continue
            current = (idle, baskets)
            if current == previous:
                streak += 1
            else:
                previous = current
                streak = 1
            if streak >= required and (accept is None or accept(frame, idle, baskets)):
                return frame, idle, baskets
            self.task.sleep(self.SETTLE_INTERVAL)
        raise HomeReadError(f"Timed out waiting for {label}")

    def _scroll_views(
        self,
        scroll: Callable[[], None],
        limit: int,
    ) -> Generator[MatLike, None, None]:
        return scroll_views(self, FORGE_CARD_GRID, scroll, limit)

    def _select_visible_set(self, frame: MatLike, recipe: ForgingRecipe) -> MatLike | None:
        def cards(current):
            return find_forge_set_cards(current, recipe, include_locked=False) or find_forge_set_cards(
                current, recipe, include_locked=True
            )

        return select_card(self, frame, cards, lambda current: self.on_set(current, recipe))

    def _ensure_set_selected(self, frame: MatLike, recipe: ForgingRecipe) -> MatLike:
        if self.on_set(frame, recipe):
            return frame
        if (selected := self._select_visible_set(frame, recipe)) is not None:
            return selected

        for _ in self._scroll_views(
            lambda: self.task.scroll_relative(*FORGE_SCROLL_POS, FORGE_SCROLL_TOP_TICKS, after_sleep=0.30),
            4,
        ):
            pass

        for current in self._scroll_views(
            lambda: self.task.scroll_relative(*FORGE_SCROLL_POS, FORGE_SCROLL_ROW_TICKS, after_sleep=0.28),
            MAX_FORGE_SCROLLS,
        ):
            if self.on_set(current, recipe):
                return current
            if (selected := self._select_visible_set(current, recipe)) is not None:
                return selected

        raise RecipeNotFoundError(f"Forge equipment set could not be located: {recipe.name}")

    def open_recipe(self, frame: MatLike, recipe: ForgingRecipe) -> MatLike:
        """Select ``recipe``'s set card and left-aligned difficulty slot, blocking locked ``前往委托``."""
        if not self.on_recipe(frame, recipe):
            self._ensure_set_selected(frame, recipe)
            expected_k, tier_count = difficulty_slot_index(recipe)
            for current in self.task.loop(5, raise_if_time_out=False):
                if current is None or not self.on_set(current, recipe):
                    continue
                frame = current
                if self.on_recipe(frame, recipe):
                    break
                if active_difficulty_index(frame, tier_count) != expected_k:
                    self.task.click((1032 + 96 * expected_k) / 1920, 308 / 1080, after_sleep=0.4)
                elif not forge_quantity_controls_visible(frame):
                    raise ForgeRecipeLockedError(f"Forge recipe is locked: {recipe.name}")
            else:
                raise HomeReadError(f"Cannot verify {recipe.name} tier {recipe.difficulty}")

        if not forge_quantity_controls_visible(frame):
            raise ForgeRecipeLockedError(f"Forge recipe is locked: {recipe.name} (difficulty {recipe.difficulty})")
        return frame

    def read_quantity(self, frame: MatLike) -> int | None:
        """Read the integer batch count ``1..4`` from ``FORGE_QUANTITY_BOX``."""
        texts = recognize(self.task, [crop(frame, *FORGE_QUANTITY_BOX)])
        text = texts[0] if texts else ""
        if text.isdecimal():
            value = int(text)
            if 1 <= value <= QUEUE_CAPACITY:
                return value
        return None

    def _reset_to_min_quantity(self, recipe: ForgingRecipe) -> MatLike:
        for frame in self.task.loop(4, raise_if_time_out=False):
            if frame is None or not self.on_recipe(frame, recipe) or not forge_quantity_controls_visible(frame):
                continue
            if self.read_quantity(frame) == 1:
                return frame
            self.task.click(*FORGE_MIN_POS, after_sleep=0.35)
        raise HomeReadError("Cannot verify minimum forge quantity")

    def _switch_slot_material(
        self,
        recipe: ForgingRecipe,
        slot_index: int,
        option_count: int,
    ) -> MatLike:
        cx, cy, _ = FORGE_INGREDIENT_PLACEMENTS[slot_index]
        picker = open_material_picker(self, recipe, (cx, cy))
        ref = reference_frame(picker)
        columns = picker_option_columns(option_count)

        unselected_ok: list[int] = []
        selected_ok: list[int] = []
        for x in columns:
            if picker_option_has_red_count(picker, x):
                continue
            if material_slot_selected(ref, x):
                selected_ok.append(x)
            else:
                unselected_ok.append(x)

        candidates = unselected_ok or selected_ok
        if not candidates:
            apply_material_choice(self, recipe)
            raise InsufficientMaterials(
                f"All material alternatives exhausted in slot {slot_index + 1} for {recipe.name}"
            )

        return apply_material_choice(
            self, recipe, candidates[0], valid=lambda frame, x: not picker_option_has_red_count(frame, x)
        )

    def ensure_materials(self, frame: MatLike, recipe: ForgingRecipe) -> MatLike:
        """Substitute depleted multi-choice materials via the picker; raise ``InsufficientMaterials`` if exhausted."""
        if not forge_quantity_controls_visible(frame):
            raise ForgeRecipeLockedError(f"Forge recipe is locked: {recipe.name} (difficulty {recipe.difficulty})")
        if not has_forge_red_ingredient_count(frame):
            return frame

        # Ensure red-count inspection reflects single-item affordability rather than a leftover >1 preview.
        if self.read_quantity(frame) not in (None, 1):
            frame = self._reset_to_min_quantity(recipe)
            if not has_forge_red_ingredient_count(frame):
                return frame

        ui_slots = forge_ui_slots(recipe)
        for index, slot in enumerate(ui_slots):
            if len(slot.options) == 1 and forge_slot_has_red_count(frame, index):
                raise InsufficientMaterials(f"Insufficient fixed material in slot {index + 1} for {recipe.name}")

        for index, slot in enumerate(ui_slots):
            if len(slot.options) > 1 and forge_slot_has_red_count(frame, index):
                frame = self._switch_slot_material(recipe, index, len(slot.options))

        if has_forge_red_ingredient_count(frame):
            raise InsufficientMaterials(f"Insufficient ingredients for {recipe.name}")
        return frame

    def material_limit(self, frame: MatLike, recipe: ForgingRecipe, limit: int) -> int:
        """Apply reservations to the material actually displayed, including substitutions."""
        costs: Counter[int] = Counter()
        if self.surplus:
            for index, slot in enumerate(forge_ui_slots(recipe)):
                if not any(opt.item.item_type == 3 and opt.item.item_id in self.surplus for opt in slot.options):
                    continue
                selected = selected_forge_option(frame, index, slot)
                if selected is None:
                    raise InsufficientMaterials(f"Cannot verify reserved ingredient for {recipe.name}")
                option = slot.options[selected]
                if option.item.item_type == 3 and option.item.item_id in self.surplus:
                    costs[option.item.item_id] += option.count
        for key, count in costs.items():
            limit = min(limit, self.surplus[key] // count)
        return limit

    def protect_reservations(self, frame: MatLike, recipe: ForgingRecipe, limit: int) -> tuple[MatLike, int]:
        if not self.surplus:
            return frame, limit
        for index, slot in enumerate(forge_ui_slots(recipe)):
            if len(slot.options) < 2 or not any(opt.item.item_id in self.surplus for opt in slot.options):
                continue
            selected = selected_forge_option(frame, index, slot)
            if selected is None:
                raise InsufficientMaterials(f"Cannot identify material in slot {index + 1}")
            option = slot.options[selected]
            if self.surplus.get(option.item.item_id, option.count) < option.count:
                self._reset_to_min_quantity(recipe)
                frame = self._switch_slot_material(recipe, index, len(slot.options))
        allowed = self.material_limit(frame, recipe, limit)
        if not allowed:
            raise InsufficientMaterials(f"Ingredients reserved for delivery: {recipe.name}")
        return frame, allowed

    def _quantity_preview(self, recipe: ForgingRecipe, *, limit: int, free_slots: int) -> tuple[MatLike, int]:
        previous = None
        retry_at = 0.0
        for frame in self.task.loop(8, raise_if_time_out=False):
            if frame is None or not self.on_recipe(frame, recipe):
                previous = None
                continue
            if not forge_quantity_controls_visible(frame):
                raise ForgeRecipeLockedError(f"Forge recipe is locked: {recipe.name}")
            if not forge_targeting_unset(frame):
                raise HomeReadError("Forge targeting blueprint slot is not empty")
            number = 0 if has_forge_red_ingredient_count(frame) else self.read_quantity(frame)
            if number is None:
                previous = None
                continue
            if number == previous and number in (0, limit):
                return frame, number
            if number and number != limit and self.task.active_time() >= retry_at:
                # 一帧只修正一次。漏掉 + 时重试，已超过目标则反向修正。
                if limit == free_slots:
                    pos = FORGE_MAX_POS
                elif limit == 1:
                    pos = FORGE_MIN_POS
                elif number > limit:
                    pos = FORGE_MINUS_POS
                else:
                    pos = FORGE_PLUS_POS
                self.task.click(*pos, after_sleep=0.25)
                retry_at = self.task.active_time() + 0.35
                previous = None
            else:
                previous = number
                self.task.sleep(0.1)
        raise HomeReadError("Could not verify forge quantity")

    def start_batch(
        self,
        frame: MatLike,
        recipe: ForgingRecipe,
        requested: int,
        free_slots: int,
    ) -> int:
        """Configure batch size (``MAX`` or ``MIN`` + ``+``), then verify the exact queue decrement."""
        if requested <= 0:
            raise ValueError("Requested forge batch size must be positive")
        if not 1 <= free_slots <= QUEUE_CAPACITY:
            raise ValueError(f"Invalid free_slots count: {free_slots}")
        if not forge_quantity_controls_visible(frame):
            raise ForgeRecipeLockedError(f"Forge recipe is locked: {recipe.name} (difficulty {recipe.difficulty})")
        if not forge_targeting_unset(frame):
            raise HomeReadError("Forge targeting blueprint slot is not empty")

        desired = min(requested, free_slots)
        ready_frame, actual = self._quantity_preview(recipe, limit=desired, free_slots=free_slots)
        if actual == 0:
            raise InsufficientMaterials(f"Insufficient ingredients for {recipe.name}")

        if self.material_limit(ready_frame, recipe, actual) < actual:
            raise InsufficientMaterials(f"Ingredients reserved for delivery: {recipe.name}")
        if self.count_idle_slots(ready_frame) != free_slots:
            raise HomeReadError("Forge queue changed before Start")

        expected_idle = free_slots - actual
        if self.before_start is not None:
            self.before_start(actual)
        try:
            retry_at = None
            changed = False
            previous = None
            streak = 0
            for current in chain((ready_frame,), self.task.loop(8, raise_if_time_out=False)):
                if retry_at is not None:
                    if current is None:
                        previous = None
                        continue
                    if not self.on_building(current):
                        changed = True
                        previous = None
                        continue
                    idle = self.count_idle_slots(current)
                    baskets = self.count_claim_baskets(current)
                    if idle is None or baskets is None or idle + baskets > QUEUE_CAPACITY:
                        previous = None
                        continue
                    state = idle, baskets
                    streak = streak + 1 if previous == state else 1
                    previous = state
                    changed |= idle != free_slots
                    if streak >= self.SETTLE_FRAMES and idle == expected_idle:
                        return actual
                    if changed or streak < self.SETTLE_FRAMES or self.task.active_time() < retry_at:
                        self.task.sleep(self.SETTLE_INTERVAL)
                        continue
                    if not (
                        self.on_recipe(current, recipe)
                        and forge_quantity_controls_visible(current)
                        and forge_targeting_unset(current)
                        and not has_forge_red_ingredient_count(current)
                        and self.read_quantity(current) == actual
                        and self.material_limit(current, recipe, actual) == actual
                    ):
                        changed = True
                        continue
                self.task.click(*FORGE_START_POS, after_sleep=0)
                retry_at = self.task.active_time() + 2
                previous = None
                self.task.sleep(self.SETTLE_INTERVAL)
        except (HomeReadError, PageNotFoundError, WaitFailedException, TimeoutError) as exc:
            raise BatchUnconfirmed(f"Could not confirm forge batch of {actual} for {recipe.name}") from exc
        raise BatchUnconfirmed(f"Could not confirm forge batch of {actual} for {recipe.name}")


class ForgeRunner:
    """Claim ready home production, count target equipment in backpack, and forge waves until ``target_count``."""

    WAIT_POLL_INTERVAL = 0.50

    def __init__(self, task: BaseGameTask, *, reserved: Mapping[int, int] | None = None) -> None:
        self.task = task
        self.nav = BuildingNavigator(task)
        self.reserved = reserved or {}

    def _notify_queue_progress(self) -> None:
        ctx = vars(self.task).get("queue_context")
        if ctx is not None and callable(progress := getattr(ctx, "progress", None)):
            progress()

    def _enter_forge(self, panel: ForgePanel) -> bool:
        current = self.task.next_frame()
        if panel.on_building(current):
            return True
        reused_list = current is not None and (
            self.nav.list_visible(current)
            or self.nav.queue_visible(current)
            or matches_building_detail(current, HomeBuilding.FORGE)
        )
        self.nav.ensure_list()
        for attempt in range(2 if reused_list else 1):
            if attempt:
                for _ in range(self.nav.MAX_SCROLLS):
                    if self.nav.scroll(down=False):
                        break
            for page in range(self.nav.MAX_SCROLLS):
                if page and self.nav.scroll(down=True):
                    break
                tiles = self.nav.cards(HomeBuilding.FORGE)
                for cell in sorted(tiles, reverse=True):
                    self.nav.open(HomeBuilding.FORGE, tiles[cell])
                    return True
        return False

    def _leave_forge(self, panel: ForgePanel) -> None:
        frame = self.task.next_frame()
        if panel.on_building(frame) or (frame is not None and matches_building_detail(frame, HomeBuilding.FORGE)):
            self.nav.close()
            self.nav.leave_list()
        elif self.nav.list_visible(frame):
            self.nav.leave_list()
        if not self.task.ui_ensure(page_home):
            raise HomeReadError("Could not leave forge")

    def _observe_wave_on_forge(
        self,
        panel: ForgePanel,
        *,
        started_at: float,
        active_slots: int,
        recipe_seconds: int,
        drain_all: bool,
    ) -> tuple[MatLike, int, int]:
        """Sleep half the estimated duration, then observe slots read-only until ready (never clicking baskets)."""
        slots = max(1, min(QUEUE_CAPACITY, active_slots))
        half_due = started_at + max(1.0, slots * recipe_seconds * 0.5)
        initial_delay = max(0.0, half_due - self.task.active_time())
        if initial_delay > 0:
            for _ in self.task.loop(initial_delay, yield_frame=False, raise_if_time_out=False):
                left = half_due - self.task.active_time()
                if left <= 0:
                    break
                self.task.sleep(min(left, self.WAIT_POLL_INTERVAL))

        timeout = float(slots * max(recipe_seconds, 60) + 90)
        off_building_since: float | None = None
        for frame in self.task.loop(timeout, raise_if_time_out=False):
            if frame is None:
                continue
            if not panel.on_building(frame):
                now = self.task.active_time()
                if off_building_since is None:
                    off_building_since = now
                elif now - off_building_since > 6.0:
                    raise HomeReadError("Left the forge screen while observing batch completion")
                self.task.sleep(0.20)
                continue
            off_building_since = None

            idle = panel.count_idle_slots(frame)
            baskets = panel.count_claim_baskets(frame)
            if idle is None or baskets is None or idle + baskets > QUEUE_CAPACITY:
                self.task.sleep(0.15)
                continue

            ready = (baskets >= 1 and idle + baskets >= QUEUE_CAPACITY) if drain_all else (baskets >= 1)
            if ready:
                return panel.read_queue(
                    "completed forge baskets",
                    accept=(
                        (lambda _f, i, b: b >= 1 and i + b >= QUEUE_CAPACITY)
                        if drain_all
                        else (lambda _f, _i, b: b >= 1)
                    ),
                )
            self.task.sleep(self.WAIT_POLL_INTERVAL)

        raise HomeReadError("Timed out waiting for forged equipment to finish")

    def _select_and_start_wave(
        self,
        panel: ForgePanel,
        frame: MatLike,
        target_equip: EquipmentTarget,
        free_slots: int,
        result: ForgeRunResult,
    ) -> tuple[int, ForgeStatus | None]:
        saw_insufficient = False
        saw_locked = False
        for index, candidate in enumerate(target_equip.candidates):
            if index > 0:
                frame = panel.next_frame()
            recipe = candidate.recipe
            try:
                frame = panel.open_recipe(frame, recipe)
                frame = panel.ensure_materials(frame, recipe)
                frame, allowed = panel.protect_reservations(frame, recipe, free_slots)
                result.active_recipe_key = candidate.recipe_key
                result.active_recipe = recipe
                actual = panel.start_batch(frame, recipe, allowed, free_slots)
            except InsufficientMaterials as exc:
                self.task.log_info(f"{HomeBuilding.FORGE} [{candidate.recipe_key}]: {exc}")
                saw_insufficient = True
                continue
            except ForgeRecipeLockedError as exc:
                self.task.log_info(f"{HomeBuilding.FORGE} [{candidate.recipe_key}]: {exc}")
                saw_locked = True
                continue
            except RecipeNotFoundError as exc:
                self.task.log_warning(f"{HomeBuilding.FORGE} [{candidate.recipe_key}]: {exc}")
                continue
            return actual, None

        if saw_insufficient:
            return 0, ForgeStatus.OUT_OF_MATERIALS
        if saw_locked:
            return 0, ForgeStatus.RECIPE_LOCKED
        return 0, ForgeStatus.RECIPE_NOT_FOUND

    def run(
        self,
        target_equip: EquipmentTarget,
        target_count: int = 0,
        *,
        additional: int | None = None,
        baseline: int | None = None,
        done: int = 0,
        previous_count: int | None = None,
        on_progress: Callable[[ForgeRunResult], None] | None = None,
        single_wave: bool = False,
    ) -> ForgeRunResult:
        """Forge to the requested count, optionally yielding after one collected and recounted wave."""
        if additional is not None:
            if additional <= 0:
                raise ValueError("Forge additional quantity must be positive")
            if baseline is not None and baseline < 0:
                raise ValueError("Forge baseline cannot be negative")
            if done < 0 or done > additional:
                raise ValueError("Invalid forge done count")
            cur_baseline: int | None = baseline
            cur_done = done
            initial_target = (cur_baseline + additional) if cur_baseline is not None else additional
        else:
            if target_count <= 0:
                raise ValueError("Forge target quantity must be positive")
            cur_baseline = None
            cur_done = 0
            initial_target = target_count

        if not target_equip.candidates:
            raise ValueError(f"Equipment target has no forging candidates: {target_equip.key}")

        primary = target_equip.candidates[0]
        result = ForgeRunResult(
            equipment=target_equip,
            target=initial_target,
            baseline=cur_baseline,
            done=cur_done,
            active_recipe_key=primary.recipe_key,
            active_recipe=primary.recipe,
        )
        if on_progress is not None:
            on_progress(result)

        def reconcile_count(observed: int) -> bool:
            nonlocal cur_baseline, cur_done, previous_count
            result.current_count = observed
            result.checked = True
            if additional is None:
                return observed >= result.target
            if cur_baseline is None:
                cur_baseline = observed
                cur_done = 0
            else:
                # Smelting can leave fewer pieces than were already credited. The last
                # observation, not a non-negative baseline, is the next delta's origin.
                prior = previous_count if previous_count is not None else cur_baseline + cur_done
                cur_done = min(additional, cur_done + max(0, observed - prior))
                cur_baseline = min(cur_baseline, max(0, observed - cur_done))
            previous_count = observed
            result.baseline = cur_baseline
            result.done = cur_done
            result.target = observed + additional - cur_done
            return cur_done >= additional

        def before_start(quantity: int) -> None:
            result.in_flight = quantity
            result.status = ForgeStatus.UNCONFIRMED
            if on_progress is not None:
                on_progress(result)

        inventory = HomeInventory(self.task)
        panel = ForgePanel(self.nav, before_start=before_start)
        protected = {
            opt.item.item_id
            for candidate in target_equip.candidates
            for slot in candidate.recipe.ingredients
            for opt in slot.options
            if opt.item.item_type == 3 and self.reserved.get(opt.item.item_id, 0) > 0
        }
        resuming = cur_baseline is not None

        try:
            claim_home(self.task)
            have = inventory.count_equipment(target_equip)
            goal_met = reconcile_count(have)
            self._notify_queue_progress()
            if goal_met:
                result.status = ForgeStatus.COMPLETED
                if on_progress is not None:
                    on_progress(result)
                return result
            if on_progress is not None:
                on_progress(result)

            busy_waits = 0
            for _ in self.task.loop(float("inf"), yield_frame=False):
                if goal_met:
                    break

                if protected:
                    counts = inventory.read_counts(protected)
                    if not protected.issubset(counts):
                        raise HomeReadError("Incomplete reserved ingredient counts")
                    panel.surplus = {key: max(0, counts[key] - self.reserved[key]) for key in protected}
                if not self._enter_forge(panel):
                    result.status = ForgeStatus.BUILDING_NOT_FOUND
                    if on_progress is not None:
                        on_progress(result)
                    return result

                frame, free_slots, baskets = panel.read_queue("forge queue")
                prior_busy = max(0, QUEUE_CAPACITY - free_slots - baskets)

                if free_slots <= 0 or (resuming and free_slots < QUEUE_CAPACITY):
                    if busy_waits >= QUEUE_CAPACITY:
                        result.status = ForgeStatus.BUSY
                        if on_progress is not None:
                            on_progress(result)
                        return result
                    busy_waits += 1
                    observed_wave = prior_busy > 0 and (resuming or baskets <= 0)
                    if observed_wave:
                        self._observe_wave_on_forge(
                            panel,
                            started_at=self.task.active_time(),
                            active_slots=prior_busy if resuming else 1,
                            recipe_seconds=primary.recipe.seconds,
                            drain_all=resuming,
                        )
                    self._leave_forge(panel)
                    claim_home(self.task)
                    previous_have = have
                    have = inventory.count_equipment(target_equip)
                    goal_met = reconcile_count(have)
                    self._notify_queue_progress()
                    if goal_met:
                        break
                    if on_progress is not None:
                        on_progress(result)
                    # A stale basket alone cannot reset the bounded busy-queue retry loop.
                    if single_wave and (observed_wave or have > previous_have):
                        return result
                    continue

                busy_waits = 0
                resuming = False
                actual, terminal = self._select_and_start_wave(panel, frame, target_equip, free_slots, result)
                if terminal is not None:
                    self._leave_forge(panel)
                    result.status = terminal
                    if on_progress is not None:
                        on_progress(result)
                    return result

                wave_started = self.task.active_time()
                result.status = ForgeStatus.IN_PROGRESS
                result.started += actual
                result.in_flight = actual
                if on_progress is not None:
                    on_progress(result)
                self._notify_queue_progress()
                assert result.active_recipe is not None
                recipe_seconds = result.active_recipe.seconds
                self.task.log_info(
                    f"Queued {HomeBuilding.FORGE}: {result.active_recipe.name} "
                    f"(tier {result.active_recipe.difficulty}) x{actual} "
                    f"for {target_equip.item.name} (have {result.current_count}/{result.target}, "
                    f"started {result.started})"
                )
                self._observe_wave_on_forge(
                    panel,
                    started_at=wave_started,
                    active_slots=prior_busy + actual,
                    recipe_seconds=recipe_seconds,
                    drain_all=True,
                )
                self._leave_forge(panel)
                claim_home(self.task)
                result.in_flight = 0
                result.claimed_batches += 1
                self._notify_queue_progress()

                have = inventory.count_equipment(target_equip)
                goal_met = reconcile_count(have)
                self._notify_queue_progress()
                if goal_met:
                    break
                if on_progress is not None:
                    on_progress(result)
                if single_wave:
                    return result

        except BatchUnconfirmed as exc:
            self.task.log_warning(f"{HomeBuilding.FORGE}: {exc}")
            result.status = ForgeStatus.UNCONFIRMED
            if on_progress is not None:
                on_progress(result)
            return result
        except (HomeReadError, PageNotFoundError, WaitFailedException, TimeoutError) as exc:
            self.task.log_warning(f"{HomeBuilding.FORGE}: {exc}")
            result.status = ForgeStatus.READ_FAILED
            if on_progress is not None:
                on_progress(result)
            return result

        result.status = ForgeStatus.COMPLETED
        if on_progress is not None:
            on_progress(result)
        return result
