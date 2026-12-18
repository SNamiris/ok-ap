"""Stable home building identities shared by navigation and production."""

import json
from dataclasses import dataclass
from enum import StrEnum, auto, unique
from functools import cache
from pathlib import Path

HOME_DIR = Path(__file__).resolve().parents[2] / "assets" / "home"
BUILDING_DIR = HOME_DIR / "buildings"
ITEM_DIR = HOME_DIR / "items"


@cache
def _buildings() -> dict:
    return json.loads((BUILDING_DIR / "buildings.json").read_text(encoding="utf-8"))["buildings"]


@dataclass(frozen=True, slots=True)
class BuildingTemplate:
    name: str
    frames: int


@unique
class HomeBuilding(StrEnum):
    """The lowercase member name is the persisted key. The numeric ID comes from home_building."""

    game_id: int

    def __new__(cls, key: str, game_id: int):
        member = str.__new__(cls, key)
        member._value_ = key
        member.game_id = game_id
        return member

    # Declaration order also determines the order in the production menu.
    WORKBENCH = auto(), 10000
    WORKSHOP = auto(), 20231
    FURNACE = auto(), 20041
    SMELTERY = auto(), 20201
    TANNING_TABLE = auto(), 20071
    TANNERY = auto(), 20211
    SPINNING_WHEEL = auto(), 20081
    WEAVERY = auto(), 20221
    ALCHEMY = auto(), 90011
    RESONANCE = auto(), 110011
    MILL = auto(), 20141
    COOKING_POT = auto(), 100011
    COOKING_SHOP = auto(), 20271

    ELEMENTAL_KILN = auto(), 20091
    FORGE = auto(), 20241
    HATCH_STATION = auto(), 30231
    WEAPON_BENCH = auto(), 20051
    ARMOR_BENCH = auto(), 20101
    ARMOR_SHOP = auto(), 20251

    KIBO_DINING_TABLE = auto(), 10011
    DRY_FIELD = auto(), 20161
    FARM_HUT = auto(), 20171
    FERTILE_FIELD = auto(), 20331
    SAPSTONE_BOAT = auto(), 30051
    CAMPFIRE_PILLAR = auto(), 30061
    BRAZIER = auto(), 30071
    WOODEN_CART = auto(), 30081
    SPIRIT_DRUM = auto(), 30091
    SHALULU_FISH_STALL = auto(), 30101
    LILAC_PLANTER = auto(), 30111
    EMERGENCY_FOOD = auto(), 30121
    ROCKING_HORSE = auto(), 30131
    STRAIGHT_LAMP = auto(), 30141
    STUMP_MEETING = auto(), 30151
    OWL_TOTEM = auto(), 30161
    WOLF_GOD_TRIBUTE = auto(), 30171
    HONEY_FLOWER_PLANTER = auto(), 30181
    WILD_BERRY_PLANTER = auto(), 30191
    TILTED_LAMP = auto(), 30201
    CURVED_LAMP = auto(), 30211
    MUSHROOM_STUMP = auto(), 30221
    KIBO_SHRINE = auto(), 30241
    GATHERING_STATION = auto(), 30261
    SHALULU_DORM = auto(), 50011
    FRIS_DORM = auto(), 50021
    TRADING_POST = auto(), 60011
    ELEMENTAL_STAR_WEDGE = auto(), 80011
    ORCHARD = auto(), 130011
    WIND_COPPER_MINE = auto(), 130021
    STARLIGHT_MINE = auto(), 130031
    ELEMENTAL_ALTAR = auto(), 130041
    FEEDING_POINT = auto(), 130051
    KIBO_DISPLAY = auto(), 130101
    BRIGHT_TIN_MINE = auto(), 130111
    MIRROR_IRON_MINE = auto(), 130121
    VOID_IRON_MINE = auto(), 130131
    FLAME_TOTEM = auto(), 140001
    WIND_TOTEM = auto(), 140002
    ROCK_TOTEM = auto(), 140003
    VERDANT_TOTEM = auto(), 140004
    FROST_TOTEM = auto(), 140005
    WAVE_TOTEM = auto(), 140006
    THUNDER_TOTEM = auto(), 140007
    LIGHT_TOTEM = auto(), 140008
    DARK_TOTEM = auto(), 140009
    VITALITY_TOTEM = auto(), 140010

    @classmethod
    def from_id(cls, game_id: int) -> "HomeBuilding":
        return _BY_ID[game_id]

    @property
    @cache
    def template(self) -> BuildingTemplate | None:
        if name := self._record.get("template"):
            return BuildingTemplate(Path(name).name, self._record["animation_frames"])
        return None

    @property
    def _record(self) -> dict:
        return _buildings()[str(self.game_id)]

    @property
    def display_name(self) -> str:
        return self._record["name"]

    @property
    def equipment_layout(self) -> bool:
        # Weapon and armor production use the equipment book.
        return self._record.get("production_type") in (7, 16)

    @property
    def collection_layout(self) -> bool:
        return "collection_plan" in self._record

    @property
    def preview_icon(self) -> str | None:
        name = self._record.get("preview_icon")
        return Path(name).name if name else None

    @property
    def compact_cards(self) -> bool:
        return self._record.get("list_type") == 1

    @property
    def tabs(self) -> tuple[int, ...]:
        return tuple(self._record.get("tabs", ()))

    @property
    def has_recipe_tabs(self) -> bool:
        # The mill has one category and does not show a tab selector.
        return len(self.tabs) > 1


_BY_ID = {building.game_id: building for building in HomeBuilding}
