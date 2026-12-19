"""Account settings through the offscreen task forms and a temporary registry."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtWidgets import QApplication

from src.account import store
from src.account.settings import registered_defaults
from src.gui.account_config_tab import AccountConfigTab, Dialog
from src.home.hatch_config import MODE, ORDERED, REFILL, SPECIAL, STRATEGY
from src.tasks.onetime.claim_daily_task import ClaimDailyTask
from src.tasks.onetime.commission_daily_task import CommissionDailyTask
from src.tasks.onetime.daily_task import DailyTask
from src.tasks.onetime.home_daily_task import HomeDailyTask
from src.tasks.onetime.home_hatch_task import HomeHatchTask
from src.tasks.onetime.home_order_task import HomeOrderTask
from src.tasks.onetime.seed_shop_task import SeedShopTask


class AccountConfigTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication(["account-settings", "-platform", "offscreen"])

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(
            patch.multiple(
                store,
                _STORE_PATH=str(root / "accounts.json"),
                _CACHE_MTIME=store._UNSET,
                _CACHE_DATA=store._new_store(),
                _TASK_DEFAULTS={},
            )
        )
        executor = Mock(onetime_tasks=[], trigger_tasks=[])
        for cls in (
            DailyTask,
            HomeDailyTask,
            HomeHatchTask,
            HomeOrderTask,
            CommissionDailyTask,
            ClaimDailyTask,
            SeedShopTask,
        ):
            task = cls(executor, Mock(tr=str))
            task.config = dict(task.default_config)
            executor.onetime_tasks.append(task)
        self.daily = executor.onetime_tasks[0]
        self.daily.config["自动买种子"] = True
        self.defaults = registered_defaults(executor)
        store.initialize_task_settings(self.defaults)
        self.tab = AccountConfigTab()
        self.addCleanup(self.close_tab)
        self.tab.executor = executor
        self.tab.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        self.tab.show()
        self.tab.account_list_edit.setPlainText("alpha\nbravo")
        self.tab.save_base_button.click()
        self.a, self.b = store.registered_accounts()

    def close_tab(self):
        self.tab.close()
        self.tab.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def controls(self, task):
        self.tab.task_selector.setCurrentIndex(
            next(i for i, t in enumerate(self.tab.task_map.values()) if isinstance(t, task))
        )
        self.assertIsInstance(self.tab.current_task, task)
        assert self.tab.current_editor_card is not None
        return self.tab.current_editor_card.config_widget_by_key

    def test_new_records_are_complete_and_only_edited_fields_are_merged(self):
        self.assertEqual(len(self.tab.task_map), 7)
        self.assertEqual(store.read_account_snapshot()["accounts"], {self.a: self.defaults, self.b: self.defaults})
        daily = self.controls(DailyTask)
        self.assertFalse(daily["自动买种子"].switch_button.isChecked())
        daily["自动孵化"].switch_button.click()
        # A second editor has updated another field since this form was built.
        store.set_account_task_overrides(self.a, "DailyTask", {"一键家园订单": True})
        self.tab.account_selector.setCurrentIndex(1)
        other = self.controls(DailyTask)
        self.assertTrue(other["自动孵化"].switch_button.isChecked())
        self.assertFalse(other["一键家园订单"].switch_button.isChecked())
        other["自动生产"].switch_button.click()
        self.tab.account_selector.setCurrentIndex(0)
        own = self.controls(DailyTask)
        self.assertFalse(own["自动孵化"].switch_button.isChecked())
        self.assertTrue(own["一键家园订单"].switch_button.isChecked())
        self.assertFalse(own["自动生产"].switch_button.isChecked())
        self.controls(HomeDailyTask)["自动添加种子"].switch_button.click()
        self.tab.hide()
        records = store.read_account_snapshot()["accounts"]
        self.assertEqual(records[self.a]["HomeDailyTask"], {"自动添加种子": True})
        self.assertEqual(records[self.b]["DailyTask"], {**self.defaults["DailyTask"], "自动生产": True})
        self.assertTrue(self.daily.config["自动孵化"])

    def test_removal_during_confirmation_does_not_reset_the_next_account(self):
        store.set_account_task_overrides(self.b, "DailyTask", {"自动生产": True})
        self.controls(DailyTask)["自动孵化"].switch_button.click()

        def remove_selection():
            store.sync_account_list_text("bravo")
            return 1

        with patch.object(Dialog, "exec", side_effect=remove_selection):
            self.tab.reset_account_button.click()
        self.assertEqual(self.tab.current_account_id, self.b)
        self.assertTrue(self.controls(DailyTask)["自动生产"].switch_button.isChecked())
        self.tab.account_list_edit.setPlainText("alpha\nbravo")
        self.tab.save_base_button.click()
        self.tab.account_selector.setCurrentIndex(0)
        self.assertEqual(self.tab.current_account_id, self.a)
        self.assertTrue(self.controls(DailyTask)["自动孵化"].switch_button.isChecked())

    def test_nested_hatch_settings_and_confirmed_resets_do_not_affect_other_accounts(self):
        self.controls(HomeOrderTask)["提交普通订单"].switch_button.click()
        hatch = self.controls(HomeHatchTask)
        self.assertTrue(hatch[STRATEGY].isHidden())
        hatch[MODE].combo_box.setCurrentIndex(hatch[MODE].options.index(REFILL))
        self.assertFalse(hatch[STRATEGY].isHidden())
        hatch[STRATEGY].combo_box.setCurrentIndex(hatch[STRATEGY].options.index(ORDERED))
        self.assertFalse(hatch[SPECIAL].isHidden())
        hatch[SPECIAL].switch_button.click()
        self.tab.save_current_config_button.click()
        self.tab.account_selector.setCurrentIndex(1)
        self.controls(SeedShopTask)["红茄种子"].switch_button.click()
        self.tab.account_selector.setCurrentIndex(0)
        with patch.object(Dialog, "exec", side_effect=[0, 1, 1]) as confirm:
            self.tab.reset_account_button.click()
            self.assertTrue(self.controls(HomeHatchTask)[SPECIAL].switch_button.isChecked())
            self.tab.reset_task_button.click()
            records = store.read_account_snapshot()["accounts"]
            self.assertEqual(records[self.a]["HomeHatchTask"], self.defaults["HomeHatchTask"])
            self.assertTrue(records[self.a]["HomeOrderTask"]["提交普通订单"])
            self.assertTrue(self.controls(HomeHatchTask)[STRATEGY].isHidden())
            self.tab.reset_account_button.click()
            self.assertEqual(confirm.call_count, 3)
        self.assertFalse(self.controls(HomeOrderTask)["提交普通订单"].switch_button.isChecked())
        records = store.read_account_snapshot()["accounts"]
        self.assertEqual(records[self.a], self.defaults)
        self.assertTrue(records[self.b]["SeedShopTask"]["红茄种子"])
