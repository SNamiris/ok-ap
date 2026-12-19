"""三服文本回归。无缓存时仍可校验全部 OCR 样本和发布用的 PO/MO。"""

import json
import unittest

import polib

from src.data.game_map import map_catalog
from src.data.home_buildings import HomeBuilding
from src.data.home_forging import EQUIPMENT_OPTION_LABELS, FORGING_OPTION_LABELS
from src.data.home_orders import BACKPACK_ITEMS
from src.data.home_recipes import RECIPES_BY_ID
from src.data.lang import SUPPORTED_LOCALES, get_lang_accessor
from tools import sync_game_text as sync
from tools.game_cdn import RELEASES


class GameLanguageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.snapshots = {
            locale: json.loads(sync.fixture_path(server).read_text(encoding="utf-8"))
            for server, locale in sync.LOCALES.items()
        }

    def test_client_samples_cover_text_rules_without_locale_fallback(self):
        expected = {path.stem: set(json.loads(path.read_text(encoding="utf-8"))) for path in sync.LANG.glob("*.json")}
        # 距离由游戏按当前坐标计算。
        expected["map_ui"].remove("marker_distance")
        for server, locale in sync.LOCALES.items():
            with self.subTest(server=server):
                snapshot = self.snapshots[locale]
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

    def test_published_catalogs_match_sources_and_client_labels(self):
        required = (
            {item.name for item in BACKPACK_ITEMS.values()}
            | {recipe.name for recipe in RECIPES_BY_ID.values()}
            | {product.item.name for recipe in RECIPES_BY_ID.values() for product in recipe.products}
            | {building.display_name for building in HomeBuilding}
            | set(EQUIPMENT_OPTION_LABELS.values())
            | set(FORGING_OPTION_LABELS.values())
        )
        maps = {}
        for area in map_catalog().values():
            maps[f"area_{area.id}"] = area.name
            maps.update({f"waypoint_{wp.id}": wp.name for wp in area.waypoints})
        source_labels = self.snapshots["zh_CN"]["examples"]
        menu_names = {
            (module, key): source
            for module in ("commission", "home_order")
            for key, (source,) in source_labels[module].items()
            if not key.endswith("_objective") and key != "event_view"
        }
        self.assertCountEqual(SUPPORTED_LOCALES, ("zh_CN", "zh_TW", "en_US", "ja_JP", "ko_KR", "es_ES"))
        for locale in SUPPORTED_LOCALES:
            with self.subTest(locale=locale):
                path = sync.po_path(locale)
                po = {entry.msgid: entry.msgstr for entry in polib.pofile(str(path))}
                mo = {entry.msgid: entry.msgstr for entry in polib.mofile(str(path.with_suffix(".mo")))}
                self.assertTrue(po)
                self.assertEqual(po, mo)
                self.assertTrue(all(po.values()))
                if locale not in self.snapshots:
                    continue
                self.assertFalse(required - po.keys())
                cases = self.snapshots[locale]["examples"]
                self.assertEqual(cases["map_names"].keys(), maps.keys())
                for key, source in maps.items():
                    self.assertEqual(po[source], cases["map_names"][key][0], key)
                for (module, key), source in menu_names.items():
                    self.assertEqual(po[source], cases[module][key][0], key)
                for module, entries in source_labels.items():
                    for key, samples in entries.items():
                        if len(samples) == 1 and samples[0] in required:
                            self.assertIn(po[samples[0]], cases[module][key], key)
