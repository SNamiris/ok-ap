import json
import unittest

from PIL import Image

from src.data.home_buildings import BUILDING_DIR, HOME_DIR, ITEM_DIR, HomeBuilding
from src.data.home_recipes import RECIPE_DIR, RECIPE_IDS
from tools.game_cdn import RELEASES


class RecipeDataTests(unittest.TestCase):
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
                        if "icon" in option:
                            icons.add(option["icon"])
                if "possible_outputs" in recipe:
                    self.assertEqual(sum(out["weight_bps"] for out in recipe["possible_outputs"]), 10000)
                    icons.update(item["icon"] for item in (*recipe["targeting_cost"], *recipe["possible_outputs"]))
        self.assertEqual({p.name for p in ITEM_DIR.iterdir()}, icons)
        for name in sorted(icons):
            with self.subTest(icon=name), Image.open(ITEM_DIR / name) as image:
                self.assertEqual((image.format, image.mode, image.size), ("WEBP", "RGBA", (252, 252)))
