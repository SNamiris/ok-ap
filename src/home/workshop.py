"""Select ingredients and submit production batches without visiting earlier jobs."""

from dataclasses import dataclass, replace

from src.data.home_buildings import HomeBuilding
from src.data.home_orders import BACKPACK_ITEMS, FOOD_PRIORITIES
from src.home.planner import PARTICLES, Batch
from src.home.production import (
    PICKER_CLOSE_POS,
    QUEUE_CAPACITY,
    InsufficientMaterials,
    ProductionPanel,
    apply_material_choice,
    open_material_picker,
)
from src.home.reading import HomeReadError, ratio, recognize
from src.image.home_items import detail_area, item_score, reference_frame
from src.image.home_materials import material_detail_open
from src.image.home_recipes import ingredient_grade, material_choice_info, material_slot_selected, product_grade
from src.image.stability import hamming_distance, perceptual_hash

MATERIAL_CENTERS = ((1298, 361), (1349, 466), (1492, 495), (1612, 484))


@dataclass(frozen=True, slots=True)
class Running:
    batch: Batch
    slot: int
    started: float


class Workshop:
    def __init__(self, panel: ProductionPanel):
        self.panel = panel
        self.task = panel.task
        self.building = panel.building
        self.idle_slot: int | None = None

    def free_slots(self) -> int:
        return self.panel.read_queue("free production slots")[1]

    def _picker(self, recipe, index=0):
        return open_material_picker(self.panel, recipe, MATERIAL_CENTERS[index])

    def _select(self, x, recipe, icon=None):
        def valid(frame, column):
            return icon is None or item_score(detail_area(frame, (column, 420, 102)), icon) >= 0.62

        return apply_material_choice(self.panel, recipe, x, valid=valid)

    @staticmethod
    def _wood_matches(frame, item):
        return item_score(detail_area(frame, (1298, 361, 66)), BACKPACK_ITEMS[item].icon) > 0.65

    def _choose_wood(self, frame, job):
        item = job.inputs[0][0]
        if self._wood_matches(frame, item):
            return
        picker = self._picker(job.recipe)
        for x in (879, 1027):
            if item_score(detail_area(picker, (x, 420, 102)), BACKPACK_ITEMS[item].icon) >= 0.7:
                self._select(x, job.recipe, BACKPACK_ITEMS[item].icon)
                return
        raise HomeReadError(f"Wood option not found: {item}")

    def _particle_page(self, frame, columns):
        image = reference_frame(frame)
        amounts = recognize(self.task, [image[477:502, x - 51 : x + 51] for x in columns])
        result = []
        for x, text in zip(columns, amounts, strict=True):
            pair = ratio(text)
            if not pair or not pair[0].isdecimal() or pair[1] != 1:
                raise HomeReadError(f"Unreadable particle count: {text!r}")
            result.append((int(pair[0]), x))
        return result

    def _particle_options(self, recipe, required):
        frame = self._picker(recipe)
        first = self._particle_page(frame, (625, 772, 920, 1068, 1215))
        if required is not None and max(first)[0] >= required:
            return first, []
        # Wheel events don't move this horizontal list. One column overlaps.
        last = self._particle_page(self._scroll_options(frame), (692, 840, 987, 1134, 1282))
        if first[-1][0] != last[0][0]:
            raise HomeReadError("Particle list did not reach its end")
        return first, last[1:]

    def _scroll_options(self, first):
        def icons(frame):
            return perceptual_hash(reference_frame(frame)[380:462, 560:1330])

        baseline = icons(first)
        for frame in self.task.loop(5, raise_if_time_out=False):
            if frame is None or not material_choice_info(frame):
                continue
            if hamming_distance(baseline, icons(frame)) > 3:
                return frame
            self.task.swipe(
                round(0.626 * self.task.width),
                round(0.407 * self.task.height),
                round(0.274 * self.task.width),
                round(0.407 * self.task.height),
                450,
            )
            self.task.sleep(0.4)
        raise HomeReadError("Material list did not move")

    def particle_stock(self, recipe, required) -> tuple[int, ...]:
        """Read both pages once, even if the first page covers the initial request."""
        self.panel.open_recipe(self.panel.next_frame(), recipe)
        first, last = self._particle_options(recipe, None)
        apply_material_choice(self.panel, recipe)
        return tuple(q for q, _ in first + last)

    def _choose_particles(self, job):
        cost = next(n for key, n in job.inputs if key == PARTICLES)
        first, last = self._particle_options(job.recipe, job.quantity * cost)
        quantity, x = max(first + last)
        if last and (quantity, x) in first:
            apply_material_choice(self.panel, job.recipe)
            self._picker(job.recipe)
        if quantity < cost:
            raise HomeReadError("No elemental particles left")
        self._select(x, job.recipe)
        return min(job.quantity, quantity // cost)

    def _choose_grade(self, job, grade, priority, ingredients):
        # The game's prefill can skip stacks with exactly one serving left.
        frame = self.panel.refresh_quality(job.recipe, priority or ("low" if grade <= 2 else "high"))
        for index, expected in ingredients:
            if ingredient_grade(frame, index) == expected:
                continue
            picker = self._picker(job.recipe, index)
            x = 953 + (expected - 3) * 148
            icon = BACKPACK_ITEMS[job.inputs[index][0]].icon
            if item_score(detail_area(picker, (x, 420, 102)), icon) < 0.62:
                raise HomeReadError("Cannot identify the requested food ingredient")
            frame = self._select(x, job.recipe, icon)
            if ingredient_grade(frame, index) != expected:
                raise HomeReadError("Could not verify selected ingredient grade")

    def _dismiss_picker(self, recipe):
        """Recover from a failed choice without applying the highlighted default."""
        for frame in self.task.loop(4, raise_if_time_out=False):
            if frame is None:
                continue
            if material_choice_info(frame):
                self.task.click(*PICKER_CLOSE_POS, after_sleep=0.4)
            elif material_detail_open(frame):
                self.task.send_key("esc", after_sleep=0.4)
            elif self.panel.on_recipe(frame, recipe):
                return
        raise HomeReadError(f"Cannot return to the recipe for {recipe.name}")

    def _choose_mill(self, job, expected):
        key, cost = job.inputs[0]
        if not any(
            option.item.item_id == key and option.grade == expected and option.count == cost
            for option in job.recipe.ingredients[0].options
        ):
            raise HomeReadError("The planned mill ingredient does not match the recipe")
        # A retained large preview can disable Use even for an available stack.
        for frame in self.task.loop(4, raise_if_time_out=False):
            if frame is None or not self.panel.on_recipe(frame, job.recipe):
                continue
            if ingredient_grade(frame, 0) == expected and not self.panel.has_red_ingredient_count(frame):
                return job.quantity
            quantity = self.panel._quantity(frame)
            if quantity == 1:
                break
            if quantity and quantity > 1:
                self.task.click(0.665, 0.770, after_sleep=0.35)
        else:
            raise HomeReadError("Cannot verify the minimum mill quantity")

        if ingredient_grade(frame, 0) == expected:
            return job.quantity
        icon = BACKPACK_ITEMS[key].icon
        x = 953 + (expected - 3) * 148
        try:
            picker = self._picker(job.recipe)
            if item_score(detail_area(picker, (x, 420, 102)), icon) < 0.62:
                raise HomeReadError("Cannot identify the planned mill ingredient")
            image = reference_frame(picker)
            (stock,) = recognize(self.task, [image[477:502, x - 51 : x + 51]])
            # Never substitute another star level. Other stacks may be reserved.
            if not stock:
                raise HomeReadError("Cannot read the planned mill ingredient stock")
            limit = job.quantity
            if stock.isdecimal():
                limit = min(limit, int(stock) // cost)
                if not limit:
                    raise InsufficientMaterials(f"Insufficient mill ingredient: {key}")
            # A compact stock label is not an exact count. In every case the
            # game still has to confirm the planned quantity or a lower cap.
            if material_slot_selected(image, x):
                frame = apply_material_choice(self.panel, job.recipe)
            else:
                frame = self._select(x, job.recipe, icon)
        except (HomeReadError, InsufficientMaterials):
            self._dismiss_picker(job.recipe)
            raise
        if ingredient_grade(frame, 0) != expected:
            raise HomeReadError("Could not verify the planned mill ingredient grade")
        return limit

    @staticmethod
    def _material_matches(frame, index, key):
        return item_score(detail_area(frame, (*MATERIAL_CENTERS[index], 66)), BACKPACK_ITEMS[key].icon) > 0.65

    def _herb_sockets(self, frame, job):
        # The recipe lists juice stone first, but the droplet panel displays
        # the interchangeable herb first. Locate the fixed icon before clicking.
        herbs, fixed = [], []
        for slot, (key, _) in zip(job.recipe.ingredients, job.inputs, strict=True):
            if slot.material_group and key != PARTICLES and len(slot.options) > 2:
                herbs.append(key)
            else:
                fixed.append(key)
        if not herbs:
            return ()
        positions = range(len(job.inputs))
        if len(fixed) != 1:
            raise HomeReadError("Unexpected herb recipe layout")
        anchors = [index for index in positions if self._material_matches(frame, index, fixed[0])]
        if len(anchors) != 1:
            raise HomeReadError("Cannot locate the fixed ingredient in the herb recipe")
        return tuple(zip((i for i in positions if i != anchors[0]), herbs, strict=True))

    def _choose_herb(self, index, key, recipe):
        picker = self._picker(recipe, index)
        for page, columns in enumerate(((625, 772, 920, 1068, 1215), (692, 840, 987, 1134, 1282))):
            if page:
                picker = self._scroll_options(picker)
            for x in columns:
                if item_score(detail_area(picker, (x, 420, 102)), BACKPACK_ITEMS[key].icon) >= 0.7:
                    return self._select(x, recipe, BACKPACK_ITEMS[key].icon)
        raise HomeReadError(f"Herb not found: {key}")

    def enqueue(self, job: Batch, before_start=None) -> Running | None:
        """Only start after verifying the planned ingredients and free slots."""
        self.idle_slot = None
        frame, free = self.panel.read_queue("free production slots")
        if not free:
            return None
        self.idle_slot = QUEUE_CAPACITY - free
        frame = self.panel.open_recipe(frame, job.recipe)
        priority = FOOD_PRIORITIES.get(job.item)
        cooking = self.building in (HomeBuilding.COOKING_POT, HomeBuilding.COOKING_SHOP)
        grade = BACKPACK_ITEMS[job.item].grade if not priority and len(job.recipe.products) > 1 else 0
        ingredients = [
            (i, BACKPACK_ITEMS[job.inputs[i][0]].grade)
            for i, slot in enumerate(job.recipe.ingredients)
            if slot.affects_quality
        ]
        herbs = self._herb_sockets(frame, job)
        quantity = job.quantity
        manual_mill = False
        if job.item == 350006:
            self._choose_wood(frame, job)
        elif any(key == PARTICLES for key, _ in job.inputs):
            quantity = self._choose_particles(job)
        elif grade or priority:
            manual_mill = self.building is HomeBuilding.MILL and not self.panel._quality_control(frame)
            if manual_mill:
                quantity = self._choose_mill(job, ingredients[0][1])
            elif priority and not cooking:
                self.panel.refresh_quality(job.recipe, priority, force=True)
            else:
                self._choose_grade(job, grade, priority, ingredients)
        for index, key in herbs:
            if self._material_matches(frame, index, key):
                continue
            try:
                frame = self._choose_herb(index, key, job.recipe)
            except HomeReadError:
                self._dismiss_picker(job.recipe)
                raise

        def selection_ok(current):
            if any(ingredient_grade(current, i) != g for i, g in ingredients):
                return False
            if priority:
                if cooking:
                    # After manual changes the priority label may no longer describe the selected slots.
                    return bool(product_grade(current))
                if manual_mill:
                    return product_grade(current) == ingredients[0][1]
                control = self.panel._quality_control(current)
                return bool(control and control[0] == priority and product_grade(current))
            if grade:
                return product_grade(current) == grade and self.panel.no_upgrade_chance(current)
            if job.item == 350006:
                return self._wood_matches(current, job.inputs[0][0])
            return all(self._material_matches(current, index, key) for index, key in herbs)

        started = self.panel.start_batch(
            job.recipe,
            quantity,
            selection_ok=selection_ok,
            expected_free=free,
            before_start=before_start,
        )
        self.task.log_info(f"Queued {self.building}: {job.recipe.name} × {started.quantity}")
        return Running(replace(job, quantity=started.quantity), started.slot, started.started)
