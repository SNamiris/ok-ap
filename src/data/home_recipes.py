"""Home recipes, ingredient requirements and the products they can yield."""

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from src.data.home_buildings import HOME_DIR, HomeBuilding
from src.data.home_recipe_ids import RECIPE_IDS

RECIPE_DIR = HOME_DIR / "recipes"

EQUIPMENT_SLOTS: dict[int, str] = {
    1: "武器",
    2: "上装",
    3: "下装",
    4: "头饰",
    5: "手饰",
}


@dataclass(frozen=True, slots=True)
class Item:
    """An item's identity is scoped to its reward type, independent of its role in a recipe."""

    item_type: int
    item_id: int
    name: str = field(compare=False)
    icon: str | None = field(compare=False)


@dataclass(frozen=True, slots=True)
class Ingredient:
    """One way to satisfy a material requirement, with its own required count."""

    item: Item
    count: int
    grade: int | None


@dataclass(frozen=True, slots=True)
class IngredientSlot:
    """Every slot is required. The options within a slot are alternatives."""

    options: tuple[Ingredient, ...]
    material_group: int | None
    food_group: int | None
    affects_quality: bool | None

    @property
    def icon(self) -> str | None:
        # A slot can identify a recipe only if the current choice cannot change its icon.
        icons = {option.item.icon for option in self.options}
        return icons.pop() if len(icons) == 1 else None


@dataclass(frozen=True, slots=True)
class Product:
    """One output variant. Only ordinary production has a source row in the products table."""

    item: Item
    count: int
    product_id: int | None
    grade: int | None
    max_count: int | None
    slot: int | None = None
    rarity: int | None = None
    set_id: int | None = None
    set_name: str = ""
    weight_bps: int | None = None


@dataclass(frozen=True, slots=True)
class _Recipe:
    recipe_id: int
    name: str
    buildings: tuple[HomeBuilding, ...]
    group_ids: tuple[int, ...]
    portable: bool
    seconds: int
    batch_limit: int | None
    satiety_cost: int | None
    ingredients: tuple[IngredientSlot, ...]


@dataclass(frozen=True, slots=True)
class HomeRecipe(_Recipe):
    """One production card, potentially covering multiple output grades."""

    products: tuple[Product, ...]
    tab_id: int
    quality_id: int | None

    @property
    def selectable_quality(self) -> bool:
        return self.quality_id is not None

    @property
    def icon(self) -> str | None:
        # The extractor checks that every grade shares the same texture.
        return self.products[0].item.icon


@dataclass(frozen=True, slots=True)
class ForgingRecipe(_Recipe):
    """A drop pool and an optional targeting cost, separate from guaranteed ingredients."""

    difficulty: int
    drop_id: int
    possible_products: tuple[Product, ...]
    targeting_cost: tuple[Ingredient, ...]
    icon: str | None = None


class _RecipeLoader:
    def __init__(self, rows: Sequence[dict], forging_rows: Sequence[dict] = ()):
        self._items: dict[tuple[int, int], Item] = {}
        self._icons: dict[tuple[int, int], str] = {}
        for row in rows:
            if icon := row.get("icon"):
                for output in row["outputs"]:
                    self._register_icon((output["type"], output["id"]), icon)
        for row in forging_rows:
            for slot in row.get("ingredients", ()):
                for option in slot.get("options", (slot,)):
                    if icon := option.get("icon"):
                        self._register_icon((option["type"], option["id"]), icon)
            for entry in (*row.get("targeting_cost", ()), *row.get("possible_outputs", ())):
                if icon := entry.get("icon"):
                    self._register_icon((entry["type"], entry["id"]), icon)

    def _register_icon(self, key: tuple[int, int], raw_icon: str) -> None:
        name = Path(raw_icon).name
        if (previous := self._icons.get(key)) is not None and previous != name:
            raise ValueError(f"Conflicting item icon for {key}: {previous} vs {name}")
        self._icons[key] = name

    def item(self, row: dict) -> Item:
        key = row["type"], row["id"]
        if key not in self._items:
            self._items[key] = Item(*key, row["name"], self._icons.get(key))
        return self._items[key]

    def ingredient(self, row: dict) -> Ingredient:
        return Ingredient(self.item(row), row["count"], row.get("grade"))

    def slot(self, row: dict) -> IngredientSlot:
        options = tuple(self.ingredient(option) for option in row.get("options", (row,)))
        if not options:
            raise ValueError(f"Empty ingredient group: {row}")
        return IngredientSlot(options, row.get("material_group"), row.get("food_group"), row.get("affects_quality"))

    def product(self, row: dict) -> Product:
        return Product(
            self.item(row),
            row["count"],
            row.get("product_id"),
            row.get("grade"),
            row.get("max_count"),
            slot=row.get("slot"),
            rarity=row.get("rarity"),
            set_id=row.get("set_id"),
            set_name=row.get("set_name", ""),
            weight_bps=row.get("weight_bps"),
        )

    def common_fields(self, row: dict) -> dict:
        return {
            "recipe_id": row["id"],
            "name": row["name"],
            "buildings": tuple(HomeBuilding.from_id(b["id"]) for b in row["buildings"]),
            "group_ids": tuple(row["groups"]),
            "portable": row["portable"],
            "seconds": row["seconds"],
            "batch_limit": row.get("batch_limit"),
            "satiety_cost": row.get("satiety_cost"),
            "ingredients": tuple(self.slot(material) for material in row["ingredients"]),
        }

    def recipe(self, row: dict) -> HomeRecipe:
        return HomeRecipe(
            **self.common_fields(row),
            products=tuple(self.product(output) for output in row["outputs"]),
            tab_id=row["tab_id"],
            quality_id=row.get("quality_id"),
        )

    def forging_recipe(self, row: dict) -> ForgingRecipe:
        return ForgingRecipe(
            **self.common_fields(row),
            difficulty=row["difficulty"],
            drop_id=row["drop_id"],
            possible_products=tuple(self.product(output) for output in row["possible_outputs"]),
            targeting_cost=tuple(self.ingredient(cost) for cost in row["targeting_cost"]),
            icon=Path(icon).name if (icon := row.get("icon")) else None,
        )


def _load_recipes() -> tuple[dict[int, HomeRecipe], dict[int, ForgingRecipe]]:
    data = json.loads((RECIPE_DIR / "recipes.json").read_text(encoding="utf-8"))
    forging_rows = data.get("forging_recipes", ())
    loader = _RecipeLoader(data["recipes"], forging_rows)
    # These IDs come from different game tables and have independent namespaces.
    recipes = {row["id"]: loader.recipe(row) for row in data["recipes"]}
    forging = {row["id"]: loader.forging_recipe(row) for row in forging_rows}
    return recipes, forging


RECIPES_BY_ID, FORGING_RECIPES_BY_ID = _load_recipes()

HOME_RECIPES = {key: RECIPES_BY_ID[recipe_id] for key, recipe_id in RECIPE_IDS.items()}


def _index_by_building() -> dict[HomeBuilding, dict[str, HomeRecipe]]:
    by_building = {}
    for building in HomeBuilding:
        choices = {key: recipe for key, recipe in HOME_RECIPES.items() if building in recipe.buildings and recipe.icon}
        if choices:
            by_building[building] = choices
    return by_building


RECIPES_BY_BUILDING = _index_by_building()
