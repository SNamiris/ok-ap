"""三服文本回归。无缓存时仍可校验全部 OCR 样本和发布用的 PO/MO。"""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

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

    def test_ocr_only_matches_supported_locales_and_preserves_three_server_hatch_rules(self):
        for path in sync.LANG.glob("*.json"):
            for key, row in json.loads(path.read_bytes()).items():
                with self.subTest(module=path.stem, key=key):
                    self.assertLessEqual(set(row), set(SUPPORTED_LOCALES))
                    if path.stem == "home":
                        self.assertLessEqual(set(sync.LOCALES.values()), set(row))
                    else:
                        self.assertCountEqual(row, SUPPORTED_LOCALES)

        with TemporaryDirectory() as tmp:
            folder = Path(tmp) / "assets/lang"
            folder.mkdir(parents=True)
            data = {"confirm_button": {"es_ES": {"string": "Confirmar"}, "en_US": {"string": "Confirm"}}}
            (folder / "example.json").write_text(json.dumps(data), encoding="utf-8")
            lang = get_lang_accessor("es_ES")
            lang._repo_root = Path(tmp)
            self.assertEqual(lang.locale, "zh_CN")
            self.assertEqual(lang.example.confirm_button, "Confirm")
            self.assertEqual(lang.example.matchers_for_all_locales("confirm_button"), ["Confirm"])

    def test_language_menu_saves_supported_locales_and_falls_back_for_retired_preferences(self):
        from ok import og
        from ok.ui.qt.common import config
        from ok.ui.qt.settings import settings_page
        from PySide6.QtCore import QLocale
        from PySide6.QtWidgets import QApplication

        from src.patches.language_patch import _system_locale, install_language_patch

        for system, expected in (("es_ES", "zh_CN"), ("es_MX", "zh_CN"), ("zh_HK", "zh_TW"), ("en_GB", "en_US")):
            self.assertEqual(_system_locale(QLocale(system)).name(), expected)
        install_language_patch()
        app = QApplication.instance() or QApplication(["language-menu", "-platform", "offscreen"])
        self.assertIs(settings_page.Language, config.Language)
        self.assertEqual(
            [lang.value.name() for lang in config.Language if lang.name != "AUTO"], list(SUPPORTED_LOCALES)
        )
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "ui_config.json"
            original = '{"MainWindow":{"Language":"es_ES"},"theme":"dark","backdrop":"none"}'
            path.write_text(original, encoding="utf-8")
            cfg = config.UiConfig(str(path))
            self.assertEqual(cfg.language, config.Language.AUTO)
            self.assertEqual(path.read_text("utf-8"), original)
            with patch.object(settings_page, "cfg", cfg), patch.object(og, "executor", None):
                page = settings_page.SettingsPage()
                self.addCleanup(page.close)
                combo = page.language_combo
                self.assertEqual(combo.count(), len(SUPPORTED_LOCALES) + 1)
                self.assertEqual(combo.currentIndex(), len(SUPPORTED_LOCALES))
                labels = ["简体中文", "繁體中文", "English", "日本語", "한국어"]
                for index, (locale, label) in enumerate(zip(SUPPORTED_LOCALES, labels, strict=True)):
                    self.assertEqual(combo.itemText(index), label)
                    combo.activated.emit(index)
                    app.processEvents()
                    self.assertEqual(json.loads(path.read_bytes())["language"], locale)
                    saved = config.UiConfig(str(path))
                    self.assertEqual(saved.language.value.name(), locale)
                    self.assertEqual((saved.theme_mode, saved.backdrop), ("dark", "none"))
                combo.activated.emit(len(SUPPORTED_LOCALES))
                self.assertEqual(json.loads(path.read_bytes())["language"], "Auto")
                self.assertIs(config.UiConfig(str(path)).language, config.Language.AUTO)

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
        self.assertEqual(SUPPORTED_LOCALES, ("zh_CN", "zh_TW", "en_US", "ja_JP", "ko_KR"))
        for ext in ("po", "mo"):
            paths = (sync.ROOT / "i18n").glob(f"*/LC_MESSAGES/ok.{ext}")
            self.assertCountEqual([p.parent.parent.name for p in paths], SUPPORTED_LOCALES)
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
