import json
import unittest
from unittest.mock import Mock

from PIL import Image

from src.data.home_buildings import BUILDING_DIR, HOME_DIR, ITEM_DIR, HomeBuilding
from src.data.home_orders import BACKPACK_ITEMS, PARTICLE_IDS, PARTICLE_TAB
from src.data.home_recipes import RECIPE_DIR, RECIPE_IDS
from src.image.home_inventory import TABS, backpack_tab
from tools.game_cdn import RELEASES
from tools.home.orders import build_orders


class RecipeDataTests(unittest.TestCase):
    def test_particle_currency_references_are_exported_separately_from_ordinary_items(self):
        tables = Mock()
        tables.rows.side_effect = {
            "home_exchange_item": [],
            "common_item": [],
            "home_exchange_order": [{"orderID": 1, "orderLevel": 1, "orderNeedMaterials": "3#5#2"}],
        }.__getitem__
        tables.row.side_effect = lambda table, key: (
            {"bagType": 1, "subType": 33, "itemGrade": 1, "rarity": 1, "icon": "ordinary.png"}
            if table == "common_item"
            else {"quality": 2, "icon": f"{key}.png"}
        )
        tables.name.side_effect = lambda table, key: f"{table}/{key}"
        recipe = {"outputs": [{"type": 10, "id": 707}], "ingredients": [{"options": [{"type": 10, "id": 708}]}]}
        forge = {"ingredients": [{"type": 10, "id": 700}]}
        items = build_orders(tables, [recipe], [forge])["items"]
        self.assertEqual(items[5]["tab"], 33)
        for key in (700, 707, 708):
            self.assertEqual(
                items[key],
                {"name": f"currency/{key}", "tab": 10, "grade": 0, "rarity": 2, "icon": f"{key}.png"},
            )

    def test_exported_recipes_reference_matching_buildings_items_and_icons(self):
        data = json.loads((RECIPE_DIR / "recipes.json").read_bytes())
        buildings = json.loads((BUILDING_DIR / "buildings.json").read_bytes())
        orders = json.loads((HOME_DIR / "orders/orders.json").read_bytes())
        release = RELEASES["cn"]
        for table in (data, buildings, orders):
            self.assertEqual(table["server"], "cn")
            self.assertEqual(table["version"], release.version)
            self.assertEqual(table["texture_version"], release.texture_version)

        records = buildings["buildings"]
        self.assertCountEqual([str(b.game_id) for b in HomeBuilding], records.keys())
        self.assertCountEqual([r["id"] for r in data["recipes"] if "icon" in r], RECIPE_IDS.values())
        outputs = [o["product_id"] for r in data["recipes"] for o in r["outputs"]]
        self.assertEqual(len(outputs), 444)
        self.assertEqual(len(set(outputs)), len(outputs))
        self.assertEqual(len(data["forging_recipes"]), 22)
        self.assertEqual(PARTICLE_IDS, set(range(700, 709)))
        self.assertNotIn(PARTICLE_TAB, TABS)
        self.assertEqual({backpack_tab(i) for i in BACKPACK_ITEMS}, set(TABS) | {PARTICLE_TAB})
        icons = {item["icon"] for item in orders["items"].values()}
        icons.update(r["preview_icon"] for r in records.values() if "preview_icon" in r)
        for recipe in [*data["recipes"], *data["forging_recipes"]]:
            with self.subTest(recipe=recipe["id"]):
                self.assertGreater(recipe["seconds"], 0)
                self.assertTrue(recipe["ingredients"])
                self.assertTrue(recipe.get("outputs") or recipe.get("possible_outputs"))
                for ref in recipe["buildings"]:
                    self.assertEqual(HomeBuilding.from_id(ref["id"]).display_name, ref["name"])
                    self.assertIn(records[str(ref["id"])]["production_group"], recipe["groups"])
                if "icon" in recipe:
                    icons.add(recipe["icon"])
                for slot in recipe["ingredients"]:
                    for option in slot.get("options", [slot]):
                        self.assertGreater(option["count"], 0)
                        if option["type"] == 10:
                            self.assertIn(option["id"], PARTICLE_IDS)
                            self.assertEqual(BACKPACK_ITEMS[option["id"]].name, option["name"])
                        if "icon" in option:
                            icons.add(option["icon"])
                if "possible_outputs" in recipe:
                    self.assertEqual(sum(out["weight_bps"] for out in recipe["possible_outputs"]), 10000)
                    icons.update(item["icon"] for item in (*recipe["targeting_cost"], *recipe["possible_outputs"]))
        self.assertEqual({p.name for p in ITEM_DIR.iterdir()}, icons)
        for name in sorted(icons):
            with self.subTest(icon=name), Image.open(ITEM_DIR / name) as image:
                self.assertEqual((image.format, image.mode, image.size), ("WEBP", "RGBA", (252, 252)))
