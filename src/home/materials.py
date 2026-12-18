"""Read only the requested, unambiguous stocks at a production building."""

import re

from src.data.home_orders import BACKPACK_ITEMS
from src.data.home_recipes import HomeRecipe
from src.home.production import PICKER_CLOSE_POS, ProductionPanel, RecipeNotFoundError
from src.home.reading import HomeReadError, recognize
from src.home.workshop import MATERIAL_CENTERS
from src.image.home_items import crop, detail_area, item_score
from src.image.home_materials import matches_material_detail, material_detail_open
from src.image.home_recipes import INGREDIENT_COUNTS, material_choice_info

_INTEGER = re.compile(r"(?:0|[1-9]\d*|[1-9]\d{0,2}(?:,\d{3})+)")
_DETAIL_CLOSE = (0.823, 0.326)


def _exact(text: str) -> int | None:
    return int(text.replace(",", "")) if _INTEGER.fullmatch(text) else None


def _matches_socket(frame, index, item):
    image = detail_area(frame, (*MATERIAL_CENTERS[index], 66))
    return item_score(image, BACKPACK_ITEMS[item].icon) >= 0.70


def _preview(task, frame, recipe, product, sockets):
    """Batch the text recognizer. Require the denominator for the current batch size."""
    strips = []
    if product is not None:
        strips.append(crop(frame, 0.657, 0.220, 0.759, 0.259))
    if sockets:
        strips.append(crop(frame, 0.730, 0.735, 0.798, 0.789))
        for index in sockets.values():
            x, y = INGREDIENT_COUNTS[index]
            strips.append(crop(frame, x - 0.033, y - 0.013, x + 0.033, y + 0.013))
    texts = iter(recognize(task, strips))
    values = {}
    if product is not None and (owned := _exact(next(texts).rpartition(":")[2])) is not None:
        values[product] = owned
    if sockets and (quantity := _exact(next(texts))):
        for (item, index), label in zip(sockets.items(), texts, strict=True):
            stock, _, cost = label.partition("/")
            if _exact(cost) != recipe.ingredients[index].options[0].count * quantity:
                continue
            if (owned := _exact(stock)) is not None and _matches_socket(frame, index, item):
                values[item] = owned
    return values


def _inspect(panel: ProductionPanel, recipe: HomeRecipe, index: int, item: int) -> int | None:
    """Open one fixed ingredient, verify its icon and return to exactly this recipe."""
    task = panel.task
    attempts = 0
    closing = False
    previous = result = None
    retry = 0.0
    deadline = None
    for frame in task.loop(5, raise_if_time_out=False):
        if frame is None:
            previous = None
            continue
        now = task.active_time()
        if material_detail_open(frame):
            if not attempts:
                raise HomeReadError("Unexpected item details before checking ingredients")
            if not closing:
                if deadline is None:
                    deadline = now + 1
                value = None
                if matches_material_detail(frame, item):
                    (text,) = recognize(task, [crop(frame, 0.202, 0.329, 0.337, 0.359)])
                    value = _exact(text)
                if value is not None and previous == value:
                    result = value
                elif now < deadline:
                    previous = value
                    task.sleep(0.08)
                    continue
                closing = True
                retry = 0
            if now >= retry:
                task.click(*_DETAIL_CLOSE)
                retry = now + 0.45
            continue
        previous = None
        if material_choice_info(frame):
            # This should not be a selectable ingredient. Never press Use.
            if not attempts:
                raise HomeReadError("Unexpected material picker before checking ingredients")
            closing = True
            result = None
            if now >= retry:
                task.click(*PICKER_CLOSE_POS)
                retry = now + 0.45
        elif panel.on_recipe(frame, recipe):
            if closing:
                return result
            if not _matches_socket(frame, index, item):
                if not attempts:
                    return None
                continue
            if now >= retry:
                if attempts >= 3:
                    # Still on the original recipe after the last retry settled.
                    # Leave it to a targeted backpack read instead of clicking indefinitely.
                    return None
                x, y = MATERIAL_CENTERS[index]
                task.click(x / 1920, y / 1080)
                attempts += 1
                retry = now + 0.45
    raise HomeReadError(f"Could not verify the recipe after inspecting item {item}")


def read_recipe_counts(panel: ProductionPanel, recipe: HomeRecipe, wanted: set[int]) -> dict[int, int]:
    """Return confirmed counts only. Missing keys need a separate targeted check."""
    if panel.building not in recipe.buildings:
        return {}
    product = None
    if len(recipe.products) == 1:
        output = recipe.products[0].item
        if output.item_type == 3 and output.item_id in wanted and output.item_id in BACKPACK_ITEMS:
            product = output.item_id
    sockets = {}
    for index, slot in enumerate(recipe.ingredients):
        if len(slot.options) != 1 or index >= len(MATERIAL_CENTERS):
            continue
        material = slot.options[0].item
        key = material.item_id
        if material.item_type == 3 and key in wanted and key in BACKPACK_ITEMS and not BACKPACK_ITEMS[key].grade:
            sockets[key] = index
    if not sockets and product is None:
        return {}

    # Selecting a recipe can involve multiple pages. Start the stock-read
    # deadline only after the navigator has verified the selected card.
    for frame in panel.task.loop(3, raise_if_time_out=False):
        if frame is None or not panel.on_building(frame):
            continue
        try:
            first = panel.open_recipe(frame, recipe)
        except RecipeNotFoundError:
            return {}
        break
    else:
        raise HomeReadError(f"Could not locate the building for {recipe.name}")

    previous = _preview(panel.task, first, recipe, product, sockets)
    for frame in panel.task.loop(3, raise_if_time_out=False):
        if frame is None or not panel.on_recipe(frame, recipe):
            previous = None
            continue
        values = _preview(panel.task, frame, recipe, product, sockets)
        if previous == values:
            break
        previous = values
        panel.task.sleep(0.08)
    else:
        if previous is None:
            raise HomeReadError(f"Could not verify the recipe for {recipe.name}")
        return {}

    for item, index in sockets.items():
        if item not in values:
            count = _inspect(panel, recipe, index, item)
            if count is not None:
                values[item] = count
    return values
