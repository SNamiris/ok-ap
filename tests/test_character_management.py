import gettext
import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from textwrap import dedent
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import UUID

import cv2
import numpy as np
from ok import og
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.inputs import ComboBox
from PySide6.QtCore import QEvent, QEventLoop, QTimer
from PySide6.QtWidgets import QApplication, QLabel

from src import char
from src.char.base_char import BaseChar
from src.char.starborn import Starborn
from src.combat import registry
from src.combat.combat import Combat, CombatTeamError
from src.combat.meta import META
from src.combat.team_manager import TeamManager
from src.config import config
from src.core.base_game_task import BaseGameTask
from src.data.char_templates import CharTemplateStore
from src.gui.character_tab import CharacterTab
from src.gui.combat_tab import CombatTab

ROOT = Path(__file__).resolve().parents[1]


def game_frame(name):
    path = ROOT / "ok_templates" / f"screenshot_{name}.png"
    return cv2.imdecode(np.frombuffer(path.read_bytes(), np.uint8), cv2.IMREAD_COLOR)


class TestCharacterManagement(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.frame = game_frame("20261127_005435")

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "角色模板"
        self.store = CharTemplateStore(self.folder)
        self.manager = TeamManager(self.store)

    def test_meta_behavior_follows_bound_portrait_between_real_hud_slots(self):
        class SkillStarborn(Starborn):
            pass

        old_frame = game_frame("20260918_224930")
        captured = self.manager.observe(old_frame, capture=True)
        assert captured[0].template_id is not None
        self.manager.bind(captured[0].template_id, "Starborn")
        task = BaseGameTask(SimpleNamespace(frame=old_frame, scene=None), SimpleNamespace(tr=str))
        custom = Combat(task, META | {"chars": (None, None, SkillStarborn)}, team_manager=self.manager)
        default = Combat(task, META, team_manager=self.manager)
        for frame, slot in ((old_frame, 0), (self.frame, 1)):
            with self.subTest(slot=slot):
                task.executor.frame = frame
                self.assertTrue(custom.load_chars())
                actor = custom.require_char(SkillStarborn)
                self.assertIs(custom.chars[slot], actor)
                self.assertEqual((actor.char_name, actor.index), ("Starborn", slot))
                self.assertGreaterEqual(actor.confidence, self.manager.MATCH_THRESHOLD)
                self.assertTrue(default.load_chars())
                self.assertIs(type(default.chars[slot]), Starborn)

    def test_three_slots_restart_resize_swap_and_real_combat_entry(self):
        modules = self.folder.parent / "char_modules"
        modules.mkdir()
        (modules / "portrait_fixture.py").write_text(
            dedent("""\
            from abc import ABC, abstractmethod
            from src.char.base_char import BaseChar
            from src.char.starborn import Starborn

            class PortraitFixture(BaseChar):
                def __init__(self, *args, tag=None, **kwargs):
                    super().__init__(*args, **kwargs)
                    self.tag = tag

            class AbstractFixture(BaseChar, ABC):
                @abstractmethod
                def do_perform(self): ...

            class _PrivateFixture(BaseChar):
                pass

            Alias = PortraitFixture
            """),
            encoding="utf-8",
        )
        self.enterContext(patch.object(char, "__path__", [*char.__path__, str(modules)]))
        self.enterContext(patch.object(char, "portrait_fixture", create=True))
        self.addCleanup(sys.modules.pop, "src.char.portrait_fixture", None)
        self.manager = TeamManager(self.store)
        for name in ("AbstractFixture", "_PrivateFixture", "Alias", "BaseChar"):
            self.assertIsNone(self.manager.factory.get_spec(name))
        self.assertEqual(self.manager.factory.display_msgid("PortraitFixture"), "PortraitFixture")

        old_frame = game_frame("20260918_224930")
        old_slots = self.manager.observe(old_frame, capture=True)
        self.assertEqual([slot.char_name for slot in old_slots], ["BaseChar"] * 3)
        self.assertEqual([slot.confidence for slot in old_slots], [0.0] * 3)
        self.assertEqual(
            json.loads(self.store.index.read_bytes()), {slot.template_id: "BaseChar" for slot in old_slots}
        )
        for slot, name in zip(old_slots, ("Starborn", "PortraitFixture", "PortraitFixture"), strict=True):
            assert slot.template_id is not None
            self.manager.bind(slot.template_id, name)
            self.assertEqual(UUID(slot.template_id).version, 4)
            self.assertTrue((self.folder / f"{slot.template_id}.png").is_file())
        self.assertEqual(
            json.loads(self.store.index.read_text(encoding="utf-8")),
            {slot.template_id: slot.char_name for slot in self.manager.current_team},
        )

        manager = TeamManager(CharTemplateStore(self.folder))
        fixture_spec = manager.factory.get_spec("PortraitFixture")
        assert fixture_spec is not None
        fixture_cls = fixture_spec.cls
        manager.factory.register("PortraitFixture", fixture_cls, tag="test")
        task = BaseGameTask(SimpleNamespace(frame=self.frame, scene=None, debug=False), SimpleNamespace(tr=str))
        combat = Combat(task, META, team_manager=manager)
        task.find_best_match_in_box = task.find_one = Mock(side_effect=AssertionError("FeatureSet used"))
        task.info_set = Mock()
        # The same blue-haired portrait has moved from slot 1 in the CN screenshot to slot 2 in JP.
        for size in ((1920, 1080), (2560, 1440), (1280, 720)):
            with self.subTest(size=size):
                task.executor.frame = cv2.resize(self.frame, size)
                self.assertTrue(combat.load_chars())
                self.assertEqual([c.char_name for c in combat.chars], ["BaseChar", "Starborn", "BaseChar"])
                self.assertIsInstance(combat.chars[1], Starborn)
                self.assertIs(combat.has_char("Starborn"), combat.chars[1])
                self.assertTrue(combat.chars[0].is_current_char)
                self.assertGreater(combat.chars[1].confidence, 0.82)
        self.assertEqual(len(self.store.templates()), 3)
        # A correction on the JP appearance changes that new UUID only.
        new_slot = self.manager.observe(self.frame, capture=True)[1]
        assert new_slot.template_id is not None and old_slots[0].template_id is not None
        self.assertNotEqual(new_slot.template_id, old_slots[0].template_id)
        self.assertEqual(new_slot.char_name, "Starborn")
        self.manager.bind(new_slot.template_id, "PortraitFixture")
        self.assertTrue(combat.load_chars())
        self.assertIsInstance(combat.chars[1], fixture_cls)
        self.assertEqual(getattr(combat.chars[1], "tag", None), "test")
        self.assertEqual(self.manager.observe(old_frame)[0].char_name, "Starborn")
        # An explicit base binding on this appearance wins over a less similar named portrait.
        self.manager.bind(new_slot.template_id, "BaseChar")
        with self.assertRaisesRegex(CombatTeamError, "默认"):
            combat.load_chars()
        self.assertEqual(manager.current_team[1].template_id, new_slot.template_id)
        self.assertEqual(manager.current_team[1].confidence, 0)
        self.assertEqual(self.manager.observe(old_frame)[0].char_name, "Starborn")
        for key in (new_slot.template_id, old_slots[0].template_id):
            self.manager.delete(key)
        with self.assertRaisesRegex(CombatTeamError, "默认"):
            combat.load_chars()
        self.assertEqual(manager.current_team[1].char_name, "BaseChar")
        self.assertEqual(manager.current_team[1].confidence, 0)

    def test_unimplemented_legacy_binding_survives_recapture_and_can_be_rebound(self):
        key = self.manager.observe(self.frame, capture=True)[0].template_id
        assert key is not None
        self.store.bind(key, "RetiredChar")
        index = self.store.index.read_bytes()
        image_file = self.folder / f"{key}.png"
        image = image_file.read_bytes()
        manager = TeamManager(CharTemplateStore(self.folder))
        with self.assertRaises(ValueError):
            manager.bind(key, "RetiredChar")
        task = BaseGameTask(SimpleNamespace(frame=self.frame, scene=None), SimpleNamespace(tr=str))
        combat = Combat(task, META, team_manager=manager)
        current = manager.instantiate(combat, self.frame, 1, [])[0]
        self.assertIs(type(current), BaseChar)
        self.assertEqual((current.char_name, current.confidence), ("BaseChar", 0))

        class RetiredChar(BaseChar):
            pass

        custom = Combat(task, META | {"chars": (None, RetiredChar, None)}, team_manager=manager)
        self.assertTrue(custom.load_chars())
        actor = custom.require_char(RetiredChar)
        self.assertEqual((actor.char_name, actor.index), ("RetiredChar", 0))
        self.assertGreaterEqual(actor.confidence, manager.MATCH_THRESHOLD)
        self.assertEqual(manager.current_team[0].char_name, "BaseChar")
        with self.assertRaisesRegex(CombatTeamError, "默认"):
            combat.load_chars()
        slot = manager.observe(self.frame, capture=True)[0]
        self.assertEqual((slot.template_id, slot.char_name, slot.confidence), (key, "BaseChar", 0))
        self.assertEqual(self.store.index.read_bytes(), index)
        self.assertEqual(image_file.read_bytes(), image)

        manager.bind(key, "Starborn")
        current = manager.instantiate(combat, self.frame, 3, [])[0]
        self.assertIsInstance(current, Starborn)
        self.assertEqual(self.store.templates()[0].char_name, "Starborn")

    def test_legacy_unknown_bindings_resolve_to_base_and_normalize_on_save(self):
        keys = [slot.template_id for slot in self.manager.observe(self.frame, capture=True)]
        assert all(k is not None for k in keys)
        typed_keys = [k for k in keys if k is not None]
        old_bindings = dict(zip(typed_keys, (None, "unknown", "BaseChara"), strict=True))
        self.store.index.write_text(json.dumps(old_bindings), encoding="utf-8")
        manager = TeamManager(CharTemplateStore(self.folder))
        self.assertEqual(
            [(t.uuid, t.char_name) for t in manager.store.templates()], [(key, "BaseChar") for key in typed_keys]
        )
        team = manager.observe(self.frame, capture=True)
        self.assertEqual(
            [(slot.template_id, slot.char_name, slot.confidence) for slot in team],
            [(key, "BaseChar", 0) for key in typed_keys],
        )
        self.assertEqual(json.loads(self.store.index.read_bytes()), old_bindings)
        manager.bind(typed_keys[0], None)
        self.assertEqual(json.loads(self.store.index.read_bytes()), dict.fromkeys(typed_keys, "BaseChar"))

    def test_recapture_missing_images_multiple_appearances_and_partial_party(self):
        slots = self.manager.observe(self.frame, capture=True)
        self.assertEqual(
            [s.template_id for s in self.manager.observe(self.frame, capture=True)], [s.template_id for s in slots]
        )
        for slot in slots[:2]:
            assert slot.template_id is not None
            self.manager.bind(slot.template_id, "Starborn")
        matched = self.manager.observe(self.frame)
        self.assertEqual([slot.char_name for slot in matched[:2]], ["Starborn", "Starborn"])
        self.assertEqual([slot.template_id for slot in matched[:2]], [slot.template_id for slot in slots[:2]])
        (self.folder / f"{slots[0].template_id}.png").unlink()
        team = self.manager.observe(self.frame)
        self.assertEqual([s.char_name for s in team], ["BaseChar", "Starborn", "BaseChar"])
        # One slot remains in the HUD. Capturing the background must not create new templates.
        cropped = self.frame.copy()
        cropped[285:460, 1660:] = 0
        self.assertEqual(self.manager.team_state(cropped), (True, 0, 1))
        one = self.manager.observe(cropped, capture=True)
        self.assertEqual([s.template_id is not None for s in one], [True, False, False])
        self.assertEqual(len(self.store.templates()), 4)
        self.assertTrue(all(s.template_id is None for s in self.manager.observe(np.zeros_like(cropped), capture=True)))
        self.assertEqual(len(self.store.templates()), 4)

    def test_index_failure_is_recoverable(self):
        with patch.object(self.store, "_write", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.manager.observe(self.frame, capture=True)
        self.assertEqual(list(self.folder.iterdir()), [])
        self.store.index.write_text("broken", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.manager.observe(self.frame, capture=True)
        self.assertEqual(self.store.index.read_text(encoding="utf-8"), "broken")

    def test_combat_tab_tracks_saved_plan_and_usable_templates_by_base_character(self):
        self.assertIn(["src.gui.combat_tab", "CombatTab"], config["custom_tabs"])
        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        translations = gettext.translation("ok", ROOT / "i18n", languages=["en_US"])
        self.enterContext(patch.object(og, "app", SimpleNamespace(tr=translations.gettext)))
        directory = self.folder.parent / "combat"
        self.enterContext(patch.object(registry, "COMBAT_DIR", directory))
        custom = directory / "自定义"
        custom.mkdir(parents=True)
        (custom / "rotation.py").write_text(
            dedent("""\
            from src.char.starborn import Starborn
            class Opening(Starborn):
                pass
        """),
            encoding="utf-8",
        )
        (custom / "meta.py").write_text(
            dedent("""\
            from .rotation import Opening
            from src.combat import DefaultScheduler
            META = {"name": "首发", "scheduler": DefaultScheduler, "chars": (None, Opening, None)}
        """),
            encoding="utf-8",
        )
        broken = directory / "broken"
        broken.mkdir()
        (broken / "meta.py").write_text(
            'from pathlib import Path\nPath(__file__).with_suffix(".ran").touch()\nraise ValueError("bad plan")',
            encoding="utf-8",
        )
        tab = CombatTab(self.manager)
        self.addCleanup(app.sendPostedEvents, tab, QEvent.Type.DeferredDelete)
        self.addCleanup(tab.deleteLater)
        self.addCleanup(tab.close)
        tab.show()
        app.processEvents()
        self.assertEqual(tab.selector.currentText(), "Default combat plan")
        self.assertFalse(tab.warning.isVisible())
        self.assertFalse((broken / "meta.ran").exists())
        tab.selector.setCurrentIndex(tab.selector.findText("首发"))
        self.assertEqual(registry.selected_plan(), custom.name)
        self.assertEqual(tab.characters.count(), 1)
        self.assertTrue(tab.warning.isVisible())
        (key,) = self.store.add([(np.zeros((56, 56, 3), dtype=np.uint8), None)])
        tab.refresh()
        self.assertTrue(tab.warning.isVisible())
        self.manager.bind(key, "Starborn")
        (other,) = self.store.add([(np.full((56, 56, 3), 180, dtype=np.uint8), "Starborn")])
        tab.hide()
        tab.show()
        self.assertFalse(tab.warning.isVisible())
        self.assertEqual(tab.selector.currentData(), custom.name)
        first_item = tab.characters.itemAt(0)
        assert first_item is not None
        card = first_item.widget()
        assert card is not None
        self.assertEqual(sum(not label.pixmap().isNull() for label in card.findChildren(QLabel)), 2)
        (self.folder / f"{key}.png").write_bytes(b"broken")
        tab.refresh()
        self.assertFalse(tab.warning.isVisible())
        self.manager.delete(other)
        tab.refresh()
        self.assertTrue(tab.warning.isVisible())
        tab.selector.setCurrentIndex(tab.selector.findData(broken.name))
        self.assertIn("bad plan", tab.error.text())
        self.assertEqual(tab.selector.currentData(), custom.name)
        self.assertEqual(registry.selected_plan(), custom.name)
        tab.selector.setCurrentIndex(tab.selector.findData(""))
        self.assertEqual(registry.selected_plan(), "")
        self.assertFalse((directory / "default").exists())
        self.assertFalse(tab.warning.isVisible())
        self.assertFalse(tab.error.isVisible())

    def test_tab_capture_edit_save_locale_restart_and_scrollable_delete(self):
        self.assertIn(["src.gui.character_tab", "CharacterTab"], config["custom_tabs"])
        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        translations = gettext.translation("ok", ROOT / "i18n", languages=["ja_JP"])
        with patch.object(og, "app", SimpleNamespace(tr=translations.gettext)):
            tab = CharacterTab(self.manager)
            tab.resize(700, 460)
            tab.show()
            self.addCleanup(tab.close)
            device_manager = SimpleNamespace(capture_method=None, hwnd_window=None)
            self.enterContext(patch.object(tab, "executor", SimpleNamespace(device_manager=device_manager)))
            tab.capture_button.click()
            self.assertTrue(tab.message.isVisible())
            capture = Mock()
            capture.get_frame.return_value = self.frame
            device_manager.capture_method = capture
            self.enterContext(patch("src.core.game_window.win32gui.GetForegroundWindow", return_value=12))
            self.enterContext(patch("src.core.game_window.win32gui.IsWindow", return_value=True))
            self.enterContext(patch("src.core.game_window.win32gui.IsIconic", return_value=False))
            window = Mock(hwnd=73, top_hwnd=73)
            capture.hwnd_window = window
            device_manager.hwnd_window = window
            loop = QEventLoop()
            tab.capture_events.finished.connect(loop.quit)
            tab.capture_button.click()
            QTimer.singleShot(5000, loop, loop.quit)
            loop.exec()
            capture.get_frame.assert_called_once()
            window.bring_to_front.assert_not_called()
            self.assertEqual(tab.table.rowCount(), 3)
            device_manager.hwnd_window = None
            tab.capture_button.click()
            QTimer.singleShot(5000, loop, loop.quit)
            loop.exec()
            self.assertEqual(tab.message.text(), translations.gettext("请先连接游戏窗口，再截图。"))
            self.assertEqual(tab.table.rowCount(), 3)
            capture.get_frame.assert_called_once()
            card = tab.cards[0]
            assert card.slot.template_id is not None
            self.store.bind(card.slot.template_id, "RetiredChar")
            tab.refresh_library()
            cell = tab.table.item(0, 1)
            assert cell is not None
            self.assertEqual(cell.text(), "RetiredChar")
            self.assertEqual(card.name_label.text(), "デフォルト")
            card.edit_button.click()
            self.assertTrue(card.selector.isVisible())
            self.assertEqual(card.edit_button.text(), "保存")
            self.assertEqual(card.selector.currentData(), "BaseChar")
            self.assertEqual(card.selector.currentText(), "デフォルト")
            self.assertEqual(card.selector.findData("RetiredChar"), -1)
            self.assertEqual(card.selector.itemText(card.selector.findData("Abby")), translations.gettext("阿比"))
            self.assertEqual(card.selector.count(), len(self.manager.factory.characters) + 1)
            card.selector.setCurrentIndex(card.selector.findData("Starborn"))
            self.assertEqual(card.selector.currentText(), "星臨者")
            card.edit_button.click()
            self.assertTrue(card.selector.isHidden())
            self.assertEqual(card.name_label.text(), "星臨者")
            self.assertEqual(card.confidence_label.text(), "一致度 100%")
            self.assertEqual(self.store.templates()[0].char_name, "Starborn")
            assert card.slot.portrait is not None
            self.store.add([(card.slot.portrait, None)] * 8)
            tab.refresh_library()
            app.processEvents()
            self.assertGreater(tab.table.verticalScrollBar().maximum(), 0)
            self.assertEqual(tab.verticalScrollBar().maximum(), 0)
            edit, delete = tab.table.cellWidget(0, 3).findChildren(Button)
            self.assertEqual((edit.text(), delete.text()), (tab.tr("编辑"), tab.tr("删除")))
            self.assertLess(edit.geometry().right(), delete.geometry().left())
            row_item = tab.table.item(0, 2)
            assert row_item is not None
            row_center = tab.table.visualItemRect(row_item).center().y()
            for button in (edit, delete):
                self.assertGreaterEqual(button.width(), button.sizeHint().width())
                center = button.mapTo(tab.table.viewport(), button.rect().center())
                self.assertLessEqual(abs(center.y() - row_center), 1)
            tab.close()

        translations = gettext.translation("ok", ROOT / "i18n", languages=["en_US"])
        with patch.object(og, "app", SimpleNamespace(tr=translations.gettext)):
            manager = TeamManager(CharTemplateStore(self.folder))
            manager.observe(self.frame)
            reopened = CharacterTab(manager)
            reopened.show()
            self.addCleanup(reopened.close)
            reopened_cell = reopened.table.item(0, 1)
            assert reopened_cell is not None
            self.assertEqual(reopened_cell.text(), "Starborn")
            key = self.store.templates()[0].uuid
            card = reopened.cards[0]
            card.edit_button.click()
            edit, _ = reopened.table.cellWidget(0, 3).findChildren(Button)
            edit.click()
            selector = reopened.table.cellWidget(0, 1)
            assert isinstance(selector, ComboBox)
            self.assertEqual((edit.text(), selector.currentData()), ("Save", "Starborn"))
            selector.setCurrentIndex(selector.findData("BaseChar"))
            edit.click()
            self.assertIsNone(reopened.table.cellWidget(0, 1))
            self.assertTrue(card.selector.isHidden())
            self.assertEqual(card.name_label.text(), "Default")
            updated_cell = reopened.table.item(0, 1)
            assert updated_cell is not None
            self.assertEqual(updated_cell.text(), "Default")
            self.assertEqual(card.slot.confidence, 0)
            self.assertEqual(json.loads(self.store.index.read_bytes())[key], "BaseChar")
            _, delete = reopened.table.cellWidget(0, 3).findChildren(Button)
            delete.click()
            self.assertFalse((self.folder / f"{key}.png").exists())
            self.assertNotIn(key, json.loads(self.store.index.read_text(encoding="utf-8")))

    def test_library_edits_historical_templates_by_uuid(self):
        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        image = np.zeros((48, 48, 3), np.uint8)
        first, second = self.store.add([(image, "RetiredChar"), (image, "Starborn")])
        translations = gettext.translation("ok", ROOT / "i18n", languages=["es_ES"])
        self.enterContext(patch.object(og, "app", SimpleNamespace(tr=translations.gettext)))
        tab = CharacterTab(self.manager)
        tab.show()
        self.addCleanup(tab.close)
        for row, (current, new) in enumerate((("BaseChar", "Abby"), ("Starborn", "BaseChar"))):
            edit, _ = tab.table.cellWidget(row, 3).findChildren(Button)
            edit.click()
            app.processEvents()
            selector = tab.table.cellWidget(row, 1)
            assert isinstance(selector, ComboBox)
            self.assertGreaterEqual(edit.width(), edit.sizeHint().width())
            self.assertGreaterEqual(selector.width(), selector.sizeHint().width())
            self.assertEqual(selector.currentData(), current)
            self.assertEqual(selector.findData("RetiredChar"), -1)
            selector.setCurrentIndex(selector.findData(new))
        self.assertEqual(json.loads(self.store.index.read_bytes()), {first: "RetiredChar", second: "Starborn"})
        first_edit, _ = tab.table.cellWidget(0, 3).findChildren(Button)
        first_edit.click()
        first_cell = tab.table.item(0, 1)
        assert first_cell is not None
        self.assertEqual(first_cell.text(), tab.display_name("Abby"))
        second_selector = tab.table.cellWidget(1, 1)
        assert isinstance(second_selector, ComboBox)
        self.assertEqual(second_selector.currentData(), "BaseChar")
        second_edit, _ = tab.table.cellWidget(1, 3).findChildren(Button)
        second_edit.click()
        self.assertEqual(json.loads(self.store.index.read_bytes()), {first: "Abby", second: "BaseChar"})
        self.assertTrue(all(slot.template_id is None for slot in self.manager.current_team))
