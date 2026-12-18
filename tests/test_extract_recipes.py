import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import cv2
import numpy as np
from PIL import Image

from src.data.home_buildings import BUILDING_DIR, HOME_DIR, ITEM_DIR, BuildingTemplate, HomeBuilding
from src.data.home_recipes import RECIPE_DIR, RECIPE_IDS
from src.image.home_buildings import compile_building_template, decode_building_template
from tools.extract_home import extract_home
from tools.game_cdn import RELEASES
from tools.home.recipes import RecipeCatalog, write_csv
from tools.home.tables import HomeTables
from tools.home.textures import ICON_SIZE


class RecipeDataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = json.loads((RECIPE_DIR / "recipes.json").read_text(encoding="utf-8"))
        cls.building_data = json.loads((BUILDING_DIR / "buildings.json").read_text(encoding="utf-8"))
        cls.recipes = {r["id"]: r for r in cls.data["recipes"]}

    def test_snapshot_includes_every_output_and_its_sources(self):
        self.assertNotIn("buildings", self.data)
        self.assertNotIn("recipes", self.building_data)
        orders = json.loads((HOME_DIR / "orders/orders.json").read_text(encoding="utf-8"))
        for key in ("server", "version", "texture_version"):
            self.assertEqual(self.building_data[key], self.data[key])
            self.assertEqual(orders[key], self.data[key])
        self.assertEqual(self.building_data["language"], self.data["language"])
        self.assertEqual(self.data["texture_version"], RELEASES["cn"].texture_version)
        self.assertEqual(
            (self.data["server"], self.data["version"], self.data["language"]), ("cn", RELEASES["cn"].version, "chs")
        )
        self.assertEqual(self.data["skipped_empty_product_rows"], [710021])
        self.assertEqual(len(self.recipes), 244)
        outputs = [o["product_id"] for r in self.recipes.values() for o in r["outputs"]]
        self.assertEqual(len(outputs), 444)
        self.assertEqual(len(set(outputs)), len(outputs))
        self.assertEqual(len(set(RECIPE_IDS.values())), len(RECIPE_IDS))
        self.assertTrue(set(RECIPE_IDS.values()) <= self.recipes.keys())
        self.assertEqual(len(self.data["forging_recipes"]), 22)
        for recipe in [*self.recipes.values(), *self.data["forging_recipes"]]:
            with self.subTest(recipe=recipe["id"]):
                self.assertTrue(recipe["buildings"] or recipe["portable"] or recipe["id"] == 710028)
                self.assertIsInstance(recipe["seconds"], int)
                self.assertNotIsInstance(recipe["seconds"], bool)
                self.assertGreater(recipe["seconds"], 0)
                self.assertTrue(recipe["ingredients"])
                for ingredient in recipe["ingredients"]:
                    options = ingredient.get("options", [ingredient])
                    self.assertTrue(options)
                    for item in options:
                        self.assertTrue(item["name"])
                        self.assertGreater(item["count"], 0)
                self.assertTrue(recipe.get("outputs") or recipe.get("possible_outputs"))

    def test_enum_covers_the_entire_building_table_and_all_recipe_references(self):
        records = self.building_data["buildings"]
        self.assertCountEqual([str(b.game_id) for b in HomeBuilding], records.keys())
        self.assertEqual(sum("production_group" in record for record in records.values()), 19)
        for building in HomeBuilding:
            self.assertIs(HomeBuilding.from_id(building.game_id), building)
            self.assertIs(HomeBuilding(building.value), building)
            self.assertTrue(building.display_name)
        for recipe in [*self.recipes.values(), *self.data["forging_recipes"]]:
            for reference in recipe["buildings"]:
                building = HomeBuilding.from_id(reference["id"])
                self.assertEqual(building.display_name, reference["name"])
                self.assertIn(records[str(building.game_id)]["production_group"], recipe["groups"])
        self.assertEqual(HomeBuilding.HATCH_STATION.display_name, "孵化桩")
        self.assertEqual(HomeBuilding.FORGE.display_name, "锻造铺")
        self.assertEqual(HomeBuilding.DRY_FIELD.display_name, "旱田")
        self.assertIsNone(HomeBuilding.DRY_FIELD.template)
        self.assertIsNone(HomeBuilding.KIBO_DINING_TABLE.template)

    def test_only_managed_buildings_have_templates_and_all_phases(self):
        previews, templates = set(), set()
        frames = 0
        for building in HomeBuilding:
            with self.subTest(building=building):
                row = self.building_data["buildings"][str(building.game_id)]
                managed = "production_group" in row or "collection_plan" in row or building is HomeBuilding.FARM_HUT
                self.assertEqual(bool(building.template), managed)
                self.assertNotIn("icon", row)
                self.assertNotIn("animation", row)
                if not building.template:
                    self.assertIsNone(building.preview_icon)
                    continue
                ref = building.template
                templates.add(ref.name)
                frames += ref.frames
                data = (BUILDING_DIR / "templates" / ref.name).read_bytes()
                template = decode_building_template(ref, data)
                self.assertTrue(np.isfinite(template.kernel).all())
                self.assertAlmostEqual(float(template.weights.sum()), 1, places=5)
                if building.preview_icon:
                    previews.add(building.preview_icon)
                    with Image.open(ITEM_DIR / building.preview_icon) as icon:
                        self.assertEqual((icon.format, icon.mode, icon.size), ("WEBP", "RGBA", (252, 252)))
        self.assertEqual({p.name for p in (BUILDING_DIR / "templates").iterdir()}, templates)
        self.assertFalse(list(BUILDING_DIR.rglob("*.png")))
        self.assertEqual((len(previews), len(templates), frames), (4, 24, 684))
        self.assertEqual(HomeBuilding.ARMOR_BENCH.template, HomeBuilding.WORKBENCH.template)

    def test_building_template_rejects_bad_headers_and_payloads(self):
        sprite = np.asarray(_test_image())
        ref, data = compile_building_template([sprite])
        decode_building_template(ref, data)
        for invalid in (b"", b"old!" + data[4:], data[:-1], data + b"extra", data[:-2] + b"xx"):
            with self.assertRaises(ValueError):
                decode_building_template(ref, invalid)
        for bad in (BuildingTemplate("wrong.bin", 0), BuildingTemplate(ref.name, 1)):
            with self.assertRaises(ValueError):
                decode_building_template(bad, data)
        with self.assertRaises(ValueError):
            compile_building_template([sprite] * 258)

    def test_compiled_template_preserves_fractional_colors_and_animation_weights(self):
        # Reproduce the live calculation without needing any downloaded game packs.
        sprites = np.repeat(np.asarray(_test_image(124))[None], 7, axis=0)
        sprites[1:, 30:60, 30:60, 1] = 73
        sprites[2:4, 40:80, 40:80, 3] = 0
        ref, data = compile_building_template(list(sprites))
        restored = decode_building_template(ref, data)
        frames = np.array([cv2.resize(s, (62, 56), interpolation=cv2.INTER_AREA) for s in sprites], np.float32)
        colors = np.ascontiguousarray(frames[..., :3])
        mean = colors.mean(axis=0)
        stable = (frames[..., 3] > 200).mean(axis=0) >= 0.85
        expected = stable.astype(np.float32) / (1 + (colors.std(axis=0).mean(axis=2) / 20) ** 2)
        np.testing.assert_array_equal(restored.color, mean.astype(np.uint8))
        np.testing.assert_array_equal(restored.gray, cv2.cvtColor(mean, cv2.COLOR_BGR2GRAY))
        np.testing.assert_array_equal(restored.mask, expected)

    def test_alternatives_buildings_and_quality(self):
        bronze = self.recipes[304006]
        self.assertEqual([b["name"] for b in bronze["buildings"]], ["熔炉", "熔炼铺"])
        self.assertEqual(
            [(i["name"], i["count"]) for i in bronze["ingredients"]], [("闪锡矿", 2), ("木炭", 1), ("风铜矿", 1)]
        )
        self.assertEqual(bronze["outputs"][0]["name"], "青铜锭")
        self.assertEqual(bronze["seconds"], 6)
        choices = self.recipes[301002]["ingredients"][0]["options"]
        self.assertEqual([(i["name"], i["count"]) for i in choices], [("软木", 1), ("硬木", 1)])
        bread = self.recipes[9100101]
        self.assertEqual([r["grade"] for r in bread["outputs"]], [1, 2, 3, 4, 5])
        self.assertEqual({i["count"] for i in bread["ingredients"][0]["options"]}, {6})
        self.assertEqual(bread["seconds"], 20)
        self.assertFalse(self.recipes[710028]["buildings"])
        forge = self.data["forging_recipes"][0]
        self.assertEqual(forge["buildings"][0]["name"], "锻造铺")
        self.assertEqual(forge["seconds"], 60)
        self.assertEqual(forge["icon"], "tex_icon_item_dungeon_accessory_05.webp")
        self.assertEqual(forge["targeting_cost"][0]["name"], "织造图谱")
        self.assertEqual(forge["targeting_cost"][0]["icon"], "tex_icon_item_accessory_material_01.webp")
        self.assertTrue(all(r["type"] == 33 for r in forge["possible_outputs"]))
        all_equip_ids: set[int] = set()
        for forging_recipe in self.data["forging_recipes"]:
            outputs = forging_recipe["possible_outputs"]
            self.assertEqual(sum(out["weight_bps"] for out in outputs), 10000)
            for out in outputs:
                self.assertIn(out["slot"], (1, 2, 3, 4, 5))
                self.assertIn(out["rarity"], (2, 3, 4))
                self.assertIn(out["set_id"], {0, *range(7, 17)})
                self.assertEqual(bool(out["set_name"]), out["set_id"] > 0)
                self.assertGreater(out["weight_bps"], 0)
                all_equip_ids.add(out["id"])
        self.assertEqual(all_equip_ids, set(range(50016, 50148)))

    def test_icon_directory_contains_only_the_referenced_source_textures(self):
        self.assertCountEqual([r["id"] for r in self.recipes.values() if "icon" in r], RECIPE_IDS.values())
        for recipe in self.recipes.values():
            for slot in recipe["ingredients"]:
                for option in slot.get("options", (slot,)):
                    self.assertNotIn("icon", option)
            for output in recipe["outputs"]:
                self.assertNotIn("icon", output)
        recipes = {self.recipes[ident]["icon"] for ident in RECIPE_IDS.values()}
        self.assertEqual(len(recipes), 106)
        forging = set()
        for recipe in self.data["forging_recipes"]:
            self.assertTrue(recipe["icon"].endswith(".webp"))
            forging.add(recipe["icon"])
            for slot in recipe["ingredients"]:
                for option in slot.get("options", (slot,)):
                    self.assertTrue(option["icon"].endswith(".webp"))
                    forging.add(option["icon"])
            for entry in (*recipe["targeting_cost"], *recipe["possible_outputs"]):
                self.assertTrue(entry["icon"].endswith(".webp"))
                forging.add(entry["icon"])
        previews = {r["preview_icon"] for r in self.building_data["buildings"].values() if "preview_icon" in r}
        items = json.loads((HOME_DIR / "orders/orders.json").read_text(encoding="utf-8"))["items"]
        self.assertEqual(items["605111"]["name"], "织造图谱")
        self.assertEqual(items["605111"]["icon"], "tex_icon_item_accessory_material_01.webp")
        expected = recipes | forging | previews | {r["icon"] for r in items.values()}
        self.assertEqual(ITEM_DIR, HOME_DIR / "items")
        self.assertEqual({p.name for p in ITEM_DIR.iterdir()}, expected)
        self.assertEqual(set(HOME_DIR.rglob("*.webp")), {ITEM_DIR / name for name in expected})
        self.assertEqual(self.data["icon_size"], ICON_SIZE)
        for file in ITEM_DIR.iterdir():
            with self.subTest(icon=file.name), Image.open(file) as image:
                self.assertEqual((file.suffix, image.format), (".webp", "WEBP"))
                self.assertEqual((image.mode, image.size), ("RGBA", (252, 252)))
                self.assertEqual(image.getextrema()[-1], (0, 255))

    def test_csv_is_a_view_of_both_tables(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "recipes.csv"
            write_csv(self.data, path)
            with path.open(encoding="utf-8-sig", newline="") as file:
                rows = list(csv.reader(file))
        self.assertEqual(len(rows), 267)
        self.assertIn("软木×1 / 硬木×1", next(r for r in rows if r[1] == "301002"))
        self.assertEqual(next(r for r in rows if r[1] == "400101")[-2], "500")
        self.assertEqual(rows[-1][0], "accessory_product")
        self.assertEqual(rows[-1][-2:], ["1", "20"])


def _test_image(size=ICON_SIZE):
    image = Image.new("RGBA", (size, size), (7, 13, 17, 0))
    image.paste("red", (10, 10, size - 10, size - 10))
    image.paste("blue", (10, 10, size // 2, size // 2))
    return image


class RecipeExtractorTests(unittest.TestCase):
    @patch("tools.home.textures.configure_unitypy")
    @patch("tools.home.textures.decode_texture2d")
    def test_refresh_reads_only_used_textures_and_prunes_only_previous_exports(self, decode, unity):
        item = "UI/Icon/Item/selected.png"
        shared = "UI/Icon/Item/shared.png"
        building = "UI/Icon/HomeBuilding/managed.png"
        sheet = "UI/Texture/FrameTexture/sheet.png"
        product = {
            "group": "0",
            "type": 1,
            "tabId": 1,
            "material": "3#1#1",
            "materialSelect": "",
            "time": 60,
            "numberLimit": 50,
            "satietyScore": 3,
        }
        bag_item = {"bagType": 3, "subType": 1, "itemGrade": 0, "rarity": 0}
        tables = {
            "reward_type": [{"id": 3, "tableName": "common_item"}],
            "home_building_group": [{"groupId": i, "type": i} for i in (1, 2)],
            "home_building_type": [{"id": 1, "homeManageTab": 2}, {"id": 2, "homeManageTab": 0}],
            "home_building": [
                {"id": 1, "groupId": 1, "buildingPixelIcon": building, "frameTexture": 1},
                {"id": 2, "groupId": 2, "buildingPixelIcon": "UI/Icon/HomeBuilding/field.png", "frameTexture": 0},
            ],
            "frame_texture": [{"id": 1, "frameImage": sheet, "column": 1, "row": 1, "frameNum": 1}],
            "products": [
                {**product, "id": RECIPE_IDS["charcoal"], "rewardId": "3#1#1"},
                {**product, "id": 999999, "rewardId": "3#2#1"},
            ],
            "common_item": [
                {**bag_item, "id": 1, "icon": item},
                {**bag_item, "id": 2, "bagType": 0, "icon": "UI/Icon/Item/unused.png"},
                {**bag_item, "id": 3, "icon": shared},
            ],
            "home_exchange_order": [{"orderID": 4, "orderLevel": 2, "orderNeedMaterials": "3#3#1"}],
        }
        resources = Mock(server="cn", version="test", texture_version="test", source="test")
        resources.archive.languages = ["chs"]
        resources.assets_by_prefix.return_value = {
            "Assets/Arts/" + item: item,
            "Assets/Arts/" + shared: shared,
            "Assets/Arts/" + building: building,
            "Assets/ResourcesAssets/" + sheet: sheet,
        }
        decode.side_effect = lambda *_: _test_image()
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            for folder in ("recipes/icons", "buildings/icons", "buildings/animations"):
                (output / folder).mkdir(parents=True)
                (output / folder / "old.png").touch()
            (output / "recipes/icons/other.png").write_bytes(b"unrelated")
            (output / "recipes/icons/obsolete.webp").touch()
            (output / "items").mkdir()
            (output / "items/shared.webp").write_bytes(b"previous")
            (output / "items/retired.webp").touch()
            (output / "orders/icons").mkdir(parents=True)
            (output / "orders/icons/legacy.webp").touch()
            (output / "orders/orders.json").write_text(
                '{"items":{"1":{"icon":"shared.webp"},"2":{"icon":"orders/icons/legacy.webp"}}}', encoding="utf-8"
            )
            (output / "buildings/templates").mkdir()
            (output / "buildings/templates/obsolete.bin").touch()
            (output / "recipes/recipes.json").write_text(
                '{"recipes":[{"icon":"old.png"},{"icon":"obsolete.webp"},{"icon":"shared.webp"},{"icon":"retired.webp"}]}',
                encoding="utf-8",
            )
            (output / "buildings/buildings.json").write_text(
                '{"buildings":{"1":{"icon":"old.png","animation":{"image":"old.png"}},"2":{"template":"obsolete.bin"}}}',
                encoding="utf-8",
            )
            with (
                patch.object(HomeTables, "rows", side_effect=lambda name: tables.get(name, [])),
                patch.object(HomeTables, "name", return_value="test"),
                patch.object(RecipeCatalog, "forging_recipes", return_value=[{"id": 1}]),
            ):
                extract_home(resources, output)
            self.assertCountEqual(
                [c.args[0] for c in resources.read_bundle.call_args_list], [item, building, sheet, shared]
            )
            self.assertEqual((output / "recipes/icons/other.png").read_bytes(), b"unrelated")
            self.assertEqual(list(output.rglob("*.png")), [output / "recipes/icons/other.png"])
            self.assertCountEqual(
                output.rglob("*.webp"), [output / "items/selected.webp", output / "items/shared.webp"]
            )
            for name in ("selected.webp", "shared.webp"):
                with Image.open(output / "items" / name) as image:
                    self.assertEqual(image.tobytes(), _test_image().tobytes())
            (file,) = output.rglob("*.bin")
            self.assertEqual(file.parent, output / "buildings/templates")
            rows = json.loads((output / "buildings/buildings.json").read_text(encoding="utf-8"))["buildings"]
            self.assertEqual(rows["1"], {"name": "test", "template": file.name, "animation_frames": 1})
            self.assertEqual(rows["2"], {"name": "test"})

    def test_nested_drop_tables_and_recursion_guard(self):
        tables = {
            "reward_type": [{"id": 27, "tableName": "drop"}, {"id": 33, "tableName": "accessory_customed"}],
            "accessory_customed": [
                {"id": 123, "accessoryId": 1001},
                {"id": 124, "accessoryId": 1002},
            ],
            "accessory": [
                {"id": 1001, "type": 1, "rarity": 4, "setId": 0},
                {"id": 1002, "type": 2, "rarity": 3, "setId": 8},
            ],
            "accessory_set": [{"id": 8}],
            "drop": [
                {"dropId": 1, "type": 27, "itemId": 2, "weight": 4000},
                {"dropId": 1, "type": 33, "itemId": 124, "minValue": 1, "maxValue": 1, "weight": 6000},
                {"dropId": 2, "type": 33, "itemId": 123, "minValue": 1, "maxValue": 2, "weight": 2500},
                {"dropId": 2, "type": 33, "itemId": 124, "minValue": 1, "maxValue": 1, "weight": 7500},
            ],
        }
        source = HomeTables(Mock(), "chs")
        with (
            patch.object(source, "rows", side_effect=lambda name: tables.get(name, [])),
            patch.object(source, "name", side_effect=lambda table, ident: f"{table}_{ident}"),
        ):
            catalog = RecipeCatalog(source, {})
            self.assertEqual(
                list(catalog.drop_items(1)),
                [
                    {
                        "type": 33,
                        "id": 123,
                        "name": "accessory_1001",
                        "count": 1,
                        "max_count": 2,
                        "slot": 1,
                        "rarity": 4,
                        "set_id": 0,
                        "set_name": "",
                        "weight_bps": 1000,
                    },
                    {
                        "type": 33,
                        "id": 124,
                        "name": "accessory_1002",
                        "count": 1,
                        "slot": 2,
                        "rarity": 3,
                        "set_id": 8,
                        "set_name": "accessory_set_8",
                        "weight_bps": 3000,
                    },
                    {
                        "type": 33,
                        "id": 124,
                        "name": "accessory_1002",
                        "count": 1,
                        "slot": 2,
                        "rarity": 3,
                        "set_id": 8,
                        "set_name": "accessory_set_8",
                        "weight_bps": 6000,
                    },
                ],
            )
        catalog.drops[2] = [{"type": 27, "itemId": 1, "weight": 10000}]
        with self.assertRaisesRegex(ValueError, "循环"):
            list(catalog.drop_items(1))

    def test_durations_convert_forging_minutes_and_validate_consistency(self):
        base: dict[str, object] = {
            "group": "21",
            "type": 1,
            "tabId": 1,
            "material": "3#1#1",
            "materialSelect": "",
            "numberLimit": 50,
            "satietyScore": 3,
        }
        first = {**base, "id": 101, "rewardId": "3#1#1", "time": 20}
        second = {**base, "id": 102, "rewardId": "3#2#1", "time": 20}
        forging = {
            **base,
            "id": 5,
            "difficulty": 2,
            "locateCost": "",
            "dropId": 1,
            "time": 3,
            "pic": "UI/Icon/Item/forge.png,UI/Texture/AccessoryProduct/forge_bg.png",
        }
        tables = {
            "reward_type": [{"id": 3, "tableName": "common_item"}, {"id": 33, "tableName": "accessory_customed"}],
            "products_multi_quality": [
                {
                    "id": 9,
                    "productId": "1#101|2#102",
                    "calculateNeedMaterial": "",
                    "uncalculateNeedMaterial": "",
                }
            ],
            "products": [first, second],
            "accessory_product": [forging],
            "drop": [{"dropId": 1, "type": 33, "itemId": 50016, "minValue": 1, "maxValue": 1}],
        }
        source = HomeTables(Mock(), "chs")
        groups = {21: [{"id": 20241, "name": "锻造铺"}]}
        with (
            patch.object(source, "rows", side_effect=lambda name: tables.get(name, [])),
            patch.object(source, "name", return_value="示例"),
            patch.object(
                source,
                "row",
                return_value={
                    "accessoryId": 1,
                    "icon": "UI/Icon/Item/item.png",
                    "texture": "UI/Icon/EquipmentItem/eq.png,UI/Icon/EquipmentUI/eq_ui.png",
                },
            ),
        ):
            built = RecipeCatalog(source, groups).build()
            self.assertEqual(built["recipes"][0]["seconds"], 20)
            self.assertEqual(built["forging_recipes"][0]["seconds"], 180)
            self.assertEqual(built["forging_recipes"][0]["icon"], "UI/Icon/Item/forge.png")
            self.assertEqual(built["forging_recipes"][0]["possible_outputs"][0]["icon"], "UI/Icon/EquipmentItem/eq.png")

            for field in ("time", "numberLimit", "satietyScore"):
                with (
                    self.subTest(field=field),
                    patch.dict(second, {field: 25}),
                    self.assertRaisesRegex(ValueError, "不同品质的配方结构不一致"),
                ):
                    RecipeCatalog(source, groups).build()

            for field, bad in (("numberLimit", 0), ("satietyScore", -1), ("numberLimit", True)):
                with (
                    self.subTest(field=field, bad=bad),
                    patch.dict(first, {field: bad}),
                    self.assertRaisesRegex(ValueError, field),
                ):
                    RecipeCatalog(source, groups).build()

            for row, saved, bad in ((first, 20, 0), (forging, 3, 0), (forging, 3, -1)):
                row["time"] = bad
                with self.assertRaisesRegex(ValueError, "生产时间无效"):
                    RecipeCatalog(source, groups).build()
                row["time"] = saved
