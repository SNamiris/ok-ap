"""Tests for modular i18n sources (i18n_src/*.json) and pure-stdlib .mo compilation."""

from __future__ import annotations

import gettext
import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from src.core.i18n import (
    I18N_OUT_DIR,
    I18N_SRC_DIR,
    SUPPORTED_LOCALES,
    compile_all,
    decode_mo,
    encode_mo,
    ensure_mo_compiled,
    format_source_json,
    format_sources,
    is_mo_stale,
    load_catalogs,
    load_sources,
    mo_path_for,
    read_mo,
    update_source_entries,
)
from tools import i18n as i18n_cli


class TestRepoI18nCatalogs(unittest.TestCase):
    def test_repo_sources_are_valid_and_canonically_formatted(self):
        entries, owners, errors = load_sources(I18N_SRC_DIR, check_format=True)
        self.assertEqual(errors, [])
        self.assertGreater(len(entries), 1000)
        self.assertGreaterEqual(len(set(owners.values())), 5)
        self.assertFalse((I18N_SRC_DIR / "legacy.json").exists())

    def test_feature_terms_belong_to_the_module_that_defines_them(self):
        _, owners, _ = load_sources()
        for msgid, module in {
            "取消": "common",
            "保存当前账号配置": "account",
            "官方云游戏": "cloud",
            "添加映射": "key_mapping",
            "读写角色模板失败。{error}": "character",
            "战斗方案": "combat",
            "生成汇总文件": "daily",
            "自动源千代活动": "chiyo",
            "使用元素石炉转换": "home",
            "子路线": "route",
            "巡游路线": "patrol",
            "保存方案": "super_queue",
            "可选。路线和巡游默认生成地图预览。": "workshop",
            "宝箱开锁": "trigger",
            "颜色带检测": "debug",
            "普通派派粉": "game_text",
            "家园-工作台": "game_text",
        }.items():
            with self.subTest(msgid=msgid):
                self.assertEqual(owners[msgid].stem, module)

    def test_compiled_mo_matches_sources_via_gettext_and_polib(self):
        catalogs = load_catalogs(I18N_SRC_DIR)
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            written = compile_all(I18N_SRC_DIR, out_dir)
            self.assertEqual(len(written), len(SUPPORTED_LOCALES))

            try:
                import polib
            except ImportError:
                polib = None

            for locale in SUPPORTED_LOCALES:
                with self.subTest(locale=locale):
                    mo_file = mo_path_for(locale, out_dir)
                    self.assertTrue(mo_file.is_file())
                    decoded = read_mo(mo_file)
                    self.assertEqual(decoded, catalogs[locale])

                    tr = gettext.translation("ok", localedir=str(out_dir), languages=[locale])
                    for msgid, expected in catalogs[locale].items():
                        self.assertEqual(tr.gettext(msgid), expected)

                    if polib is not None:
                        polib_map = {e.msgid: e.msgstr for e in polib.mofile(str(mo_file)) if e.msgid}
                        self.assertEqual(polib_map, catalogs[locale])


class TestI18nCompilerAndValidation(unittest.TestCase):
    def test_encode_decode_round_trip_and_zh_cn_default_and_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "i18n_src"
            out = Path(tmp) / "i18n"
            src.mkdir()
            (src / "sample.json").write_text(
                format_source_json(
                    {
                        "确认": {"zh_TW": "確認", "en_US": "Confirm"},
                        "Test": {"zh_CN": "测试", "en_US": "Test"},
                    }
                ),
                encoding="utf-8",
                newline="\n",
            )
            catalogs = load_catalogs(src)
            self.assertEqual(catalogs["zh_CN"], {"确认": "确认", "Test": "测试"})
            self.assertEqual(catalogs["zh_TW"], {"确认": "確認"})
            self.assertEqual(catalogs["en_US"], {"确认": "Confirm", "Test": "Test"})
            self.assertEqual(catalogs["ja_JP"], {})

            compile_all(src, out)
            self.assertEqual(read_mo(mo_path_for("zh_CN", out)), {"确认": "确认", "Test": "测试"})
            tr_en = gettext.translation("ok", localedir=str(out), languages=["en_US"])
            self.assertEqual(tr_en.gettext("确认"), "Confirm")
            self.assertEqual(tr_en.gettext("Test"), "Test")
            # Round-trip encode/decode directly with UTF-8 multi-byte strings
            payload = encode_mo({"带换行\n的词条": "Line1\nLine2", "日本語": "テスト"})
            self.assertEqual(decode_mo(payload), {"带换行\n的词条": "Line1\nLine2", "日本語": "テスト"})

    def test_validation_detects_duplicates_empty_unknown_locale_and_unformatted(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "i18n_src"
            src.mkdir()
            (src / "a.json").write_text(
                '{\n  "重复键": {"en_US": "One"},\n  "重复键": {"en_US": "Two"}\n}\n',
                encoding="utf-8",
            )
            (src / "b.json").write_text(
                '{"重复键": {"en_US": "Three"}, "空值": {"en_US": ""}, "错语种": {"en-US": "Bad"}}\n',
                encoding="utf-8",
            )
            _, _, errors = load_sources(src, check_format=True)
            joined = "\n".join(errors)
            self.assertIn("duplicate JSON key '重复键'", joined)
            self.assertIn("duplicate msgid '重复键' in a.json and b.json", joined)
            self.assertIn("must be a non-empty string", joined)
            self.assertIn("unknown locale 'en-US'", joined)

    def test_placeholders_preserve_counts_formats_and_conversions_across_modules(self):
        with self.assertRaisesRegex(ValueError, "cannot mix"):
            format_source_json({"{} {}": {"en_US": "{} {1}"}})
        with self.assertRaisesRegex(ValueError, "non-empty"):
            format_source_json({"确认": {"en_US": "  \t "}})
        self.assertIn('"  Confirm "', format_source_json({"确认": {"en_US": "  Confirm "}}))
        msgid = "{name!r} {count:,} / {count:,} {{ok}}"
        valid = "{count:,} of {count:,}: {name!r} {{OK}}"
        self.assertIn(valid, format_source_json({msgid: {"en_US": valid}}))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, out = root / "src", root / "out"
            src.mkdir()
            first, second = src / "a.json", src / "b.json"
            first.write_bytes(format_source_json({"标题": {"en_US": "Title"}}).encode())
            second.write_bytes(format_source_json({msgid: {"en_US": valid}}).encode())
            compile_all(src, out)
            before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
            for invalid in ("{count:,} {name!r}", "{count} {count:,} {name!r}", "{name} {count:,} {count:,}", "{x"):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    update_source_entries({"标题": {"en_US": "New"}, msgid: {"en_US": invalid}}, src_dir=src)
                for path, data in before.items():
                    self.assertEqual(path.read_bytes(), data)
            second.write_bytes(b'{"{total}": {"en_US": "{other}"}}')
            self.assertTrue(any("Placeholder mismatch" in e for e in load_sources(src)[2]))
            with self.assertRaisesRegex(ValueError, "Placeholder mismatch"):
                compile_all(src, out)
            for path in out.rglob("*.mo"):
                self.assertEqual(path.read_bytes(), before[path])

    def test_format_sources_normalizes_order_and_strips_redundant_zh_cn(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "i18n_src"
            src.mkdir()
            target = src / "mod.json"
            target.write_text(
                '{"第二":{"en_US":"Two","zh_CN":"第二"},"第一":{"ko_KR":"One","zh_TW":"第一"}}',
                encoding="utf-8",
            )
            _, _, errors = load_sources(src, check_format=True)
            self.assertTrue(any("not canonically formatted" in err for err in errors))

            changed = format_sources(src)
            self.assertEqual(changed, [target])
            _, _, errors_after = load_sources(src, check_format=True)
            self.assertEqual(errors_after, [])
            text = target.read_text(encoding="utf-8")
            self.assertNotIn('"zh_CN"', text)
            self.assertLess(text.index('"第一"'), text.index('"第二"'))
            self.assertLess(text.index('"zh_TW"'), text.index('"ko_KR"'))

    def test_format_source_json_rejects_unknown_locale_instead_of_dropping_it(self):
        with self.assertRaisesRegex(ValueError, "unknown locale 'zh-TW'"):
            format_source_json({"测试": {"en_US": "Test", "zh-TW": "測試"}})

    def test_ensure_mo_compiled_handles_missing_stale_deleted_and_release_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "i18n_src"
            out = root / "i18n"

            # Release install: no i18n_src directory -> never tries to compile
            self.assertFalse(is_mo_stale(src, out))
            self.assertFalse(ensure_mo_compiled(src, out))

            # Dev checkout: compiles when .mo is missing
            src.mkdir()
            a_file = src / "a.json"
            b_file = src / "b.json"
            a_file.write_text(format_source_json({"你好": {"en_US": "Hello"}}), encoding="utf-8", newline="\n")
            b_file.write_text(format_source_json({"再见": {"en_US": "Bye"}}), encoding="utf-8", newline="\n")
            self.assertTrue(is_mo_stale(src, out))
            self.assertTrue(ensure_mo_compiled(src, out))
            self.assertFalse(is_mo_stale(src, out))
            self.assertFalse(ensure_mo_compiled(src, out))
            self.assertEqual(read_mo(mo_path_for("en_US", out)), {"你好": "Hello", "再见": "Bye"})

            # Editing a source file makes .mo stale and triggers recompile
            a_file.write_text(format_source_json({"你好": {"en_US": "Hi"}}), encoding="utf-8", newline="\n")
            future_ns = max(mo_path_for(loc, out).stat().st_mtime_ns for loc in SUPPORTED_LOCALES) + 5_000_000_000
            os.utime(a_file, ns=(future_ns, future_ns))
            self.assertTrue(is_mo_stale(src, out))
            self.assertTrue(ensure_mo_compiled(src, out))
            self.assertEqual(read_mo(mo_path_for("en_US", out)), {"你好": "Hi", "再见": "Bye"})

            # Deleting a source module bumps directory mtime and removes stale entries
            b_file.unlink()
            future_ns_2 = max(mo_path_for(loc, out).stat().st_mtime_ns for loc in SUPPORTED_LOCALES) + 10_000_000_000
            os.utime(src, ns=(future_ns_2, future_ns_2))
            self.assertTrue(is_mo_stale(src, out))
            self.assertTrue(ensure_mo_compiled(src, out))
            self.assertEqual(read_mo(mo_path_for("en_US", out)), {"你好": "Hi"})

    def test_update_source_entries_preserves_owning_module_without_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "i18n_src"
            src.mkdir()
            (src / "ui.json").write_text(
                format_source_json({"现有": {"ja_JP": "旧", "en_US": "Existing"}}),
                encoding="utf-8",
                newline="\n",
            )
            counts, touched = update_source_entries(
                {
                    "现有": {"ja_JP": "新"},
                    "新增": {"zh_TW": "新增", "ja_JP": "新規"},
                },
                default_module="game_text",
                src_dir=src,
            )
            self.assertEqual(counts["ja_JP"], 2)
            self.assertEqual(counts["zh_TW"], 1)
            self.assertEqual(len(touched), 3)

            _, owners, errors = load_sources(src, check_format=True)
            self.assertEqual(errors, [])
            self.assertEqual(owners["现有"].name, "ui.json")
            self.assertEqual(owners["新增"].name, "game_text.json")
            catalogs = load_catalogs(src)
            self.assertEqual(catalogs["ja_JP"]["现有"], "新")
            self.assertEqual(catalogs["en_US"]["现有"], "Existing")
            self.assertEqual(catalogs["ja_JP"]["新增"], "新規")

    def test_repo_i18n_out_dir_compiles_cleanly(self):
        ensure_mo_compiled(I18N_SRC_DIR, I18N_OUT_DIR)
        for locale in SUPPORTED_LOCALES:
            self.assertTrue(mo_path_for(locale, I18N_OUT_DIR).is_file())


class TestTranslationMenu(unittest.TestCase):
    def test_debug_translation_actions_compile_json_and_ignore_legacy_po(self):
        from ok import og
        from ok.core import translation
        from ok.ui.qt.debug import diagnosis_page
        from ok.ui.qt.util import Alert
        from PySide6.QtCore import QCoreApplication, QEvent
        from PySide6.QtWidgets import QApplication

        from src.core import i18n
        from src.patches.language_patch import install_language_patch

        install_language_patch()

        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        with tempfile.TemporaryDirectory() as tmp:
            src, out = Path(tmp) / "i18n_src", Path(tmp) / "i18n"
            src.mkdir()
            module = src / "common.json"
            module.write_bytes(i18n.format_source_json({"确认": {"en_US": "Confirm"}}).encode())
            i18n.compile_all(src, out)
            old_po = i18n.mo_path_for("en_US", out).with_suffix(".po")
            old_po.write_bytes(b'msgid "Confirm"\nmsgstr ""\n')
            legacy_app = Mock()
            with (
                patch.multiple(i18n, I18N_SRC_DIR=src, I18N_OUT_DIR=out),
                patch.object(og, "app", legacy_app),
                patch.object(translation, "convert_to_mo_files") as legacy_convert,
                patch.object(diagnosis_page, "reveal_in_explorer") as reveal,
                patch.object(Alert, "alert_error") as alert,
            ):
                page = diagnosis_page.DiagnosisPage(debug=True)
                self.addCleanup(app.sendPostedEvents, page, QEvent.Type.DeferredDelete)
                self.addCleanup(page.deleteLater)
                actions = {action.text(): action for action in page.dev_menu.actions()}
                self.assertIn(page.reload_action, actions.values())
                for label, value in (("Generate i18n files", "OK"), ("Convert i18n files", "Accept")):
                    with self.subTest(label=label):
                        module.write_bytes(i18n.format_source_json({"确认": {"en_US": value}}).encode())
                        actions[QCoreApplication.translate("DebugTab", label)].trigger()
                        app.processEvents()
                        for locale, expected in i18n.load_catalogs(src).items():
                            self.assertEqual(i18n.read_mo(i18n.mo_path_for(locale, out)), expected)
                alert.assert_not_called()
                compiled = {path: path.read_bytes() for path in out.rglob("*.mo")}
                module.write_bytes(b'{"Test":{"en_US":null}}')
                page.gen_tr()
                alert.assert_called_once()
                alert.reset_mock()
                module.unlink()
                src.rmdir()
                page.convert_tr()
                alert.assert_called_once()
                for path, original in compiled.items():
                    self.assertEqual(path.read_bytes(), original)
                legacy_app.gen_tr_po_files.assert_not_called()
                legacy_convert.assert_not_called()
                reveal.assert_called_once_with(out)
                self.assertEqual(list(out.rglob("*.po")), [old_po])


class TestI18nCli(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.src = root / "i18n_src"
        self.src.mkdir()
        self.module = self.src / "daily.json"
        self.out = root / "i18n"

    def run_cli(self, command, *options):
        args = [command, "--src", str(self.src), *options]
        if command in {"compile", "repair"}:
            args.extend(["--i18n", str(self.out)])
        with redirect_stdout(io.StringIO()) as output:
            i18n_cli.main(args)
        return output.getvalue()

    def test_scan_reports_missing_config_and_literal_tr_once(self):
        self.module.write_text('{"每日": {"en_US": "Daily"}}', encoding="utf-8")
        task = self.src.parent / "task.py"
        task.write_text(
            'self.name = "每日"\n'
            'self.default_config.update({"收菜": True})\n'
            'self.tr(" 已收取 {count}").format(count=1)\n'
            'self.tr("收菜")\n'
            "self.tr(dynamic)\n",
            encoding="utf-8",
        )
        self.assertEqual(
            self.run_cli("scan", "--task", str(task), "--missing").splitlines(), ["收菜", " 已收取 {count}"]
        )

    def test_strict_compile_checks_format_before_writing(self):
        original = b'{"Test":{"en_US":"English"}}'
        self.module.write_bytes(original)
        for command in ("check", "compile"):
            with self.subTest(command=command):
                with self.assertRaises(SystemExit) as error:
                    self.run_cli(command, "--strict-format")
                self.assertEqual(error.exception.code, 1)
        self.assertEqual(self.module.read_bytes(), original)
        self.assertFalse(self.out.exists())

        self.run_cli("format")
        self.run_cli("check", "--strict-format")
        self.run_cli("compile", "--strict-format")
        for locale, expected in load_catalogs(self.src).items():
            self.assertEqual(read_mo(mo_path_for(locale, self.out)), expected)

    def test_format_validates_all_modules_before_writing_any_file(self):
        original = b'{"Test":{"en_US":"English"}}'
        later = self.src / "z.json"
        for invalid, reason in (
            ('{"测试":{"en_US":"Test","zh-TW":"測試"}}', "unknown locale"),
            ('{"测试":{"en_US":"Test","ja_JP":null}}', "non-empty string"),
            ('{"测试":{"ko_KR":false}}', "non-empty string"),
            ('{"测试":{"en_US":""}}', "non-empty string"),
            ('{"测试":{}}', "no translations"),
            ('{"测试":', "invalid JSON"),
            ('{"Test":{"ja_JP":"テスト"}}', "duplicate msgid"),
            ('{"测试":{"en_US":"One","en_US":"Two"}}', "duplicate JSON key"),
        ):
            with self.subTest(invalid=invalid):
                self.module.write_bytes(original)
                later.write_bytes(invalid.encode())
                with self.assertRaisesRegex(ValueError, reason):
                    self.run_cli("format")
                self.assertEqual(self.module.read_bytes(), original)
                self.assertEqual(later.read_bytes(), invalid.encode())

    def test_sync_rejects_invalid_existing_translation_without_rewriting_it(self):
        original = '{"测试":{"en_US":"Test","ja_JP":null}}'.encode()
        self.module.write_bytes(original)
        with self.assertRaisesRegex(ValueError, "non-empty string"):
            update_source_entries({"测试": {"zh_TW": "測試"}}, src_dir=self.src)
        self.assertEqual(self.module.read_bytes(), original)

    def test_repair_preserves_official_game_names_in_sources_and_compiled_catalogs(self):
        official = self.src / "game_text.json"
        names = {
            "厚岩之盾": {"zh_TW": "厚岩之盾", "en_US": "Shield", "ja_JP": "Shield", "ko_KR": "Shield"},
            "缘岩山地·星脉节点": {"zh_TW": "緣岩山地·星脈節點"},
        }
        original = format_source_json(names).encode()
        official.write_bytes(original)
        self.module.write_bytes(format_source_json({"开门": {"zh_TW": "Open", "en_US": "Open"}}).encode())
        with patch.object(i18n_cli, "translate_entries") as online:
            preview = self.run_cli("repair")
            self.assertIn("本地简繁中文修复候选共 1 条", preview)
            self.run_cli("repair", "--apply", "--local-only")
            self.run_cli("repair", "--apply")
            online.assert_not_called()
        self.assertEqual(official.read_bytes(), original)
        compiled = read_mo(mo_path_for("zh_TW", self.out))
        self.assertEqual(compiled["开门"], "開門")
        for msgid, translations in names.items():
            self.assertEqual(compiled[msgid], translations["zh_TW"])

    def test_newer_empty_mo_is_rebuilt_only_when_the_locale_has_translations(self):
        self.module.write_bytes(format_source_json({"确认": {"en_US": "Confirm"}}).encode())
        compile_all(self.src, self.out)
        self.assertFalse(is_mo_stale(self.src, self.out))  # 日文等语言允许暂时没有译文。
        target = mo_path_for("en_US", self.out)
        target.write_bytes(encode_mo({}))
        newer = self.module.stat().st_mtime_ns + 5_000_000_000
        os.utime(target, ns=(newer, newer))
        self.assertTrue(ensure_mo_compiled(self.src, self.out))
        self.assertEqual(read_mo(target), {"确认": "Confirm"})
        self.assertFalse(ensure_mo_compiled(self.src, self.out))

    def test_repair_preview_and_local_apply_keep_other_locales(self):
        original = format_source_json({"开门": {"zh_TW": "Open", "en_US": "Open", "ko_KR": "Open"}})
        self.module.write_text(original, encoding="utf-8", newline="\n")
        with patch.object(i18n_cli, "translate_entries") as online:
            self.run_cli("repair")
            self.assertEqual(self.module.read_bytes(), original.encode())
            self.assertFalse(self.out.exists())
            self.run_cli("repair", "--apply", "--local-only")
            online.assert_not_called()
        self.assertEqual(read_mo(mo_path_for("zh_TW", self.out)), {"开门": "開門"})
        self.assertEqual(load_catalogs(self.src)["ko_KR"], {"开门": "Open"})

    def test_repair_rejects_lost_placeholders_before_writing(self):
        original = format_source_json({"领取 {n}": {"en_US": "Claim {n}", "ko_KR": "Claim {n}"}})
        self.module.write_text(original, encoding="utf-8", newline="\n")
        translator = Mock()
        translator.GoogleTranslator.return_value.translate_batch.return_value = ["받기"]
        with patch.dict("sys.modules", deep_translator=translator), self.assertRaisesRegex(ValueError, "Placeholder"):
            self.run_cli("repair", "--apply")
        self.assertEqual(self.module.read_bytes(), original.encode())
        self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main()
