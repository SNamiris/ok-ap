"""Select the planned ingredients and observe new production slots without collecting them."""

from dataclasses import dataclass, replace

from src.data.feature_list import FeatureList
from src.data.home_orders import BACKPACK_ITEMS, FOOD_PRIORITIES, output_ids
from src.home.planner import PARTICLES, Batch
from src.home.production import (
    QUEUE_CAPACITY,
    QUEUE_SLOT_CENTERS,
    ProductionPanel,
    apply_material_choice,
    open_material_picker,
)
from src.home.reading import HomeReadError, ratio, recognize
from src.image.home_items import detail_area, item_score, reference_frame
from src.image.home_recipes import ingredient_grade, material_choice_info, product_grade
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
        if max(first)[0] >= required:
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

    def particle_stock(self, recipe, required):
        self.panel.open_recipe(self.panel.next_frame(), recipe)
        first, last = self._particle_options(recipe, required)
        apply_material_choice(self.panel, recipe)
        return sum(q for q, _ in first + last)

    def _choose_particles(self, job):
        first, last = self._particle_options(job.recipe, job.quantity)
        quantity, x = max(first + last)
        if last and (quantity, x) in first:
            apply_material_choice(self.panel, job.recipe)
            self._picker(job.recipe)
        if not quantity:
            raise HomeReadError("No elemental particles left")
        self._select(x, job.recipe)
        return min(job.quantity, quantity)

    def _choose_grade(self, job, grade, priority, ingredients):
        if priority:
            self.panel.refresh_quality(job.recipe, priority, force=True)
            return
        frame = self.panel.refresh_quality(job.recipe, "low" if grade <= 2 else "high")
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

    def _choose_herb(self, index, key, recipe):
        picker = self._picker(recipe, index)
        for page, columns in enumerate(((625, 772, 920, 1068, 1215), (692, 840, 987, 1134, 1282))):
            if page:
                picker = self._scroll_options(picker)
            for x in columns:
                if item_score(detail_area(picker, (x, 420, 102)), BACKPACK_ITEMS[key].icon) >= 0.7:
                    self._select(x, recipe, BACKPACK_ITEMS[key].icon)
                    return
        raise HomeReadError(f"Herb not found: {key}")

    def enqueue(self, job: Batch, before_start=None) -> Running | None:
        """Only start after verifying the planned ingredients and free slots."""
        frame, free = self.panel.read_queue("free production slots")
        if not free:
            return None
        frame = self.panel.open_recipe(frame, job.recipe)
        priority = FOOD_PRIORITIES.get(job.item)
        grade = BACKPACK_ITEMS[job.item].grade if not priority and len(job.recipe.products) > 1 else 0
        ingredients = [
            (i, BACKPACK_ITEMS[job.inputs[i][0]].grade)
            for i, slot in enumerate(job.recipe.ingredients)
            if slot.affects_quality
        ]
        herbs = [
            key
            for slot, (key, _) in zip(job.recipe.ingredients, job.inputs, strict=True)
            if slot.material_group and key != PARTICLES and len(slot.options) > 2
        ]
        quantity = job.quantity
        if job.item == 350006:
            self._choose_wood(frame, job)
        elif any(key == PARTICLES for key, _ in job.inputs):
            quantity = self._choose_particles(job)
        elif grade or priority:
            self._choose_grade(job, grade, priority, ingredients)
        for index, key in enumerate(herbs):
            self._choose_herb(index, key, job.recipe)

        def selection_ok(current):
            if any(ingredient_grade(current, i) != g for i, g in ingredients):
                return False
            if priority:
                control = self.panel._quality_control(current)
                return bool(control and control[0] == priority and product_grade(current))
            if grade:
                return product_grade(current) == grade and self.panel.no_upgrade_chance(current)
            if job.item == 350006:
                return self._wood_matches(current, job.inputs[0][0])
            return all(
                item_score(detail_area(current, (*MATERIAL_CENTERS[index], 66)), BACKPACK_ITEMS[key].icon) > 0.65
                for index, key in enumerate(herbs)
            )

        started = self.panel.start_batch(
            job.recipe,
            quantity,
            selection_ok=selection_ok,
            expected_free=free,
            before_start=before_start,
        )
        self.task.log_info(f"Queued {self.building}: {job.recipe.name} × {started.quantity}")
        return Running(replace(job, quantity=started.quantity), started.slot, started.started)

    def matches_slots(self, rows: list[Running]) -> bool:
        """Disambiguate buildings of the same type without collecting or starting anything."""
        frame, free = self.panel.read_queue("production slots on return")
        if any(row.slot >= QUEUE_CAPACITY - free for row in rows):
            return False
        for row in rows:
            quantity = self.panel.slot_quantity(frame, row.slot)
            if quantity is None:
                # An unreadable occupied slot could be a second match.
                raise HomeReadError(f"Cannot read {self.building} slot {row.slot + 1}")
            if quantity != row.batch.quantity:
                return False
            # The icon sits below the count's baseline on the tilted queue panel.
            y = round(1080 * QUEUE_SLOT_CENTERS[row.slot]) + 17
            area = detail_area(frame, (250 + 3 * row.slot, y, 80))
            if item_score(area, BACKPACK_ITEMS[output_ids(row.batch.item)[0]].icon) < 0.70:
                return False
        return True

    def remaining(self, running: Running) -> int:
        """Observe only. A ready slot calls for a refresh, never an inventory credit."""
        index = running.slot
        y = QUEUE_SLOT_CENTERS[index]
        total = running.batch.quantity
        area = self.task.box_of_screen(0.210, y - 0.05, 0.248, y + 0.04)
        for frame in self.task.loop(8, raise_if_time_out=False):
            if frame is None or not self.panel.on_building(frame):
                continue
            value = self.panel.slot_progress(frame, index)
            if value and value[1] == total and value[0].isdecimal() and int(value[0]) < total:
                return total - int(value[0])
            if (
                self.task.find_one(FeatureList.home_hatch_collect, box=area, frame=frame)
                and self.panel.slot_quantity(frame, index) == total
            ):
                return 0
            self.task.sleep(0.12)
        raise HomeReadError(f"Cannot verify {self.building} slot {index + 1}")
