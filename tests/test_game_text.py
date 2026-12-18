"""三服文本回归。无缓存时仍可校验全部 OCR 样本和发布用的 PO/MO。"""

import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import polib

from src.data.game_map import map_catalog
from src.data.home_buildings import HomeBuilding
from src.data.home_forging import EQUIPMENT_OPTION_LABELS, FORGING_OPTION_LABELS
from src.data.home_orders import BACKPACK_ITEMS
from src.data.home_recipes import RECIPES_BY_ID
from src.data.lang import get_lang_accessor
from tools import sync_game_text as sync
from tools.game_cdn import RELEASES


class GameTextTests(unittest.TestCase):
    def test_exact_signed_reference_not_column_number_or_first_language(self):
        resources = Mock(server="tw")
        archive = resources.archive
        archive.languages = ["en", "cht"]
        ref = -8941026277233280095
        archive.get_table.side_effect = [
            Mock(
                names=["title", "words"],
                rows=[
                    {"title": "low", "words": str(ref)},
                    {"title": "missing", "words": "357"},
                    {"title": "empty", "words": "42"},
                ],
            ),
            Mock(rows=[{"id": 42, "value": ""}, {"id": ref, "value": "優先低品質食材"}]),
        ]
        text = sync.GameText(resources)
        self.assertEqual(text.word("low"), "優先低品質食材")
        archive.get_table.assert_called_with("words", "cht")
        for key in ("missing", "empty", "unknown"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, f"cht.*{key}"):
                text.word(key)

    def test_conflicting_names_cannot_silently_replace_a_translation(self):
        names = {}
        sync.add_name(names, "急炽之御", "急熾之御")
        sync.add_name(names, "急炽之御", "急熾之御")
        with self.assertRaisesRegex(ValueError, "急炽之御"):
            sync.add_name(names, "急炽之御", "急熾之禦")

    def test_failed_ocr_check_leaves_maps_untouched_and_never_replaces_patterns(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(sync, "LANG", Path(tmp)):
            path = Path(tmp) / "map_names.json"
            path.write_text('{"a":{"zh_CN":{"string":"家园"},"zh_TW":{"string":""}}}', encoding="utf-8")
            other = Path(tmp) / "map_ui.json"
            other.write_text('{"locked":{"zh_TW":{"pattern":"未解鎖"}}}', encoding="utf-8")
            original = path.read_bytes()
            rule = other.read_bytes()
            samples = {"map_names": {"a": ["家園"]}, "map_ui": {"locked": ["未啟動"]}}
            with self.assertRaisesRegex(ValueError, "map_ui.locked"):
                sync.check_ocr(samples, "zh_TW", write_maps=True)
            self.assertEqual(path.read_bytes(), original)
            samples["map_ui"]["locked"] = ["未解鎖"]
            sync.check_ocr(samples, "zh_TW", write_maps=True)
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["a"], {"zh_CN": {"string": "家园"}, "zh_TW": {"string": "家園"}})
            self.assertEqual(other.read_bytes(), rule)

    def test_pinned_tables_match_checked_in_data_when_cached(self):
        with patch("tools.game_cdn.requests.get", side_effect=unittest.SkipTest("本机没有该服解包缓存")):
            for server in sync.LOCALES:
                with self.subTest(server=server):
                    sync.main(["--server", server])


class GameLanguageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.snapshots = {}
        cls.catalogs = {}
        cls.compiled = {}
        for server, locale in sync.LOCALES.items():
            cls.snapshots[server] = json.loads(sync.fixture_path(server).read_text(encoding="utf-8"))
            path = sync.po_path(locale)
            cls.catalogs[server] = {e.msgid: e.msgstr for e in polib.pofile(str(path))}
            # gettext 对缺失条目返回 msgid，会使简中和同名日文的漏编译无法被发现。
            cls.compiled[server] = {e.msgid: e.msgstr for e in polib.mofile(str(path.with_suffix(".mo")))}

    def test_client_samples_cover_text_rules_without_locale_fallback(self):
        expected = {path.stem: set(json.loads(path.read_text(encoding="utf-8"))) for path in sync.LANG.glob("*.json")}
        # 距离由游戏按当前坐标计算。
        expected["map_ui"].remove("marker_distance")
        for server, locale in sync.LOCALES.items():
            with self.subTest(server=server):
                snapshot = self.snapshots[server]
                self.assertEqual(snapshot["cn"], RELEASES["cn"].version)
                self.assertEqual(snapshot[server], RELEASES[server].version)
                cases = snapshot["examples"]
                self.assertEqual(expected, {module: set(entries) for module, entries in cases.items()})
                self.assertTrue(all(samples for entries in cases.values() for samples in entries.values()))
                sync.check_ocr(cases, locale, exclusions=snapshot["exclusions"])
                lang = get_lang_accessor(locale)
                self.assertTrue(lang.map_ui.marker_distance.fullmatch("120m"))
                prod = cases["home_production"]
                self.assertIsNone(lang.home_production.prefer_high_quality.fullmatch(prod["prefer_low_quality"][0]))
                self.assertIsNone(lang.home_production.prefer_low_quality.fullmatch(prod["prefer_high_quality"][0]))
                self.assertIsNone(lang.map_ui.kibo_summon.search(cases["map_ui"]["kibo_recall"][0]))
                self.assertIsNone(lang.map_ui.kibo_recall.search(cases["map_ui"]["kibo_summon"][0]))
                unlocked = {"cn": "已激活", "tw": "已啟動", "jp": "解放済み"}[server]
                self.assertIsNone(lang.map_ui.locked.search(unlocked))

    def test_cross_locale_interaction_filter_does_not_block_backpack_names(self):
        # 路线收集会合并六种语言的规则。楼层提示和金麦腿扒千层不能混淆。
        rules = get_lang_accessor("zh_CN").resource_gathering.matchers_for_all_locales("blocked_label")
        for server, catalog in self.catalogs.items():
            with self.subTest(server=server):
                names = [catalog[item.name] for item in BACKPACK_ITEMS.values()]
                self.assertEqual([name for name in names if any(re.search(rule, name) for rule in rules)], [])

    def test_commission_and_compass_names_match_the_menu_and_ocr(self):
        for server in sync.LOCALES:
            for module in ("commission", "home_order"):
                cases = self.snapshots[server]["examples"][module]
                for key, (source,) in self.snapshots["cn"]["examples"][module].items():
                    if key.endswith("_objective") or key == "event_view":
                        continue
                    with self.subTest(server=server, key=key):
                        self.assertEqual(self.catalogs[server][source], cases[key][0])
                        self.assertEqual(self.compiled[server][source], cases[key][0])

    def test_map_names_match_both_the_route_menu_and_ocr(self):
        expected = {}
        for area in map_catalog().values():
            expected[f"area_{area.id}"] = area.name
            expected.update({f"waypoint_{wp.id}": wp.name for wp in area.waypoints})
        labels = get_lang_accessor("zh_CN").map_names
        for server, snapshot in self.snapshots.items():
            names = snapshot["examples"]["map_names"]
            self.assertEqual(names.keys(), expected.keys())
            for key, source in expected.items():
                with self.subTest(server=server, key=key):
                    self.assertEqual(labels.get(key), source)
                    self.assertEqual(self.catalogs[server][source], names[key][0])
                    self.assertEqual(self.compiled[server][source], names[key][0])
                    self.assertIn(names[key][0], labels.matchers_for_all_locales(key))

    def test_home_names_include_graded_items_recipes_buildings_and_forge_labels(self):
        required = (
            {item.name for item in BACKPACK_ITEMS.values()}
            | {recipe.name for recipe in RECIPES_BY_ID.values()}
            | {product.item.name for recipe in RECIPES_BY_ID.values() for product in recipe.products}
            | {building.display_name for building in HomeBuilding}
            | set(EQUIPMENT_OPTION_LABELS.values())
            | set(FORGING_OPTION_LABELS.values())
        )
        for server, po in self.catalogs.items():
            with self.subTest(server=server):
                self.assertFalse(required - po.keys())
                self.assertEqual(po, self.compiled[server])
        self.assertFalse({k for k in required if self.catalogs["cn"][k] != k})
        for source, target in {
            "脆心红萝种子": "紅あまダイコンの種",
            "普通脆心红萝种子": "普通の紅あまダイコンの種",
            "奶香薯泥": "クリーミーポテト",
            "普通奶香薯泥": "普通のクリーミーポテト",
            "长风之护 IV": "大気の抱擁 IV",
            "清月果": "ムーンベリー",
            "料理铺": "調理場",
            "珍贵的星结卡": "希少なステラカード",
        }.items():
            self.assertEqual(self.catalogs["jp"][source], target)
        for source, target in {
            "脆心红萝种子": "脆心紅蘿蔔種子",
            "糖心包菜": "糖心高麗菜",
            "普通糖心包菜": "普通糖心高麗菜",
            "奶香薯泥": "乳香薯泥",
            "普通奶香薯泥": "普通奶香薯泥",
            "普通玉米煎饼": "一般玉米煎餅",
            "急炽之御 IV": "急熾之御 IV",
            "强效的喵须草": "強效喵鬚草",
            "织造图谱": "織造圖鑑",
        }.items():
            self.assertEqual(self.catalogs["tw"][source], target)
