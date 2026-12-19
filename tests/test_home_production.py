import unittest
from unittest.mock import Mock, call

from src.config import config
from src.data.home_buildings import HomeBuilding
from src.data.home_recipes import HOME_RECIPES
from src.data.lang import get_lang_accessor
from src.home.buildings import BuildingNavigator
from src.home.production import (
    BatchUnconfirmed,
    ProductionPanel,
)
from src.tasks.onetime.home_order_task import HomeOrderTask

ORNAMENT = "spirit_horn_ornament"


class ProductionPanelTests(unittest.TestCase):
    def setUp(self):
        executor = Mock(config=config, locale="zh_CN", pause_start=None, text_fix={}, ocr_po_translation=None)
        executor.method.width, executor.method.height = 1920, 1080
        executor.device_manager.supported_ratio = 16 / 9
        self.task = HomeOrderTask(executor, Mock(tr=str))
        self.task.config = {}
        self.task.lang = get_lang_accessor("zh_CN")
        self.task.tr = lambda message: message
        self.info_updates = Mock()
        self.task.info_set = self.info_updates
        self.worker = self.building(HomeBuilding.WORKSHOP)

    def building(self, kind):
        return ProductionPanel(BuildingNavigator(self.task), kind)

    def test_unchanged_queue_cannot_confirm_a_new_batch(self):
        panel = self.worker
        self.task.loop = Mock(return_value=[object(), object()])
        self.task.sleep = Mock()
        self.task.click = Mock()
        self.task.next_frame = Mock(return_value=object())
        panel.on_building = Mock(return_value=True)
        panel.open_recipe = Mock()
        panel.has_red_ingredient_count = Mock(return_value=False)
        panel.count_idle_slots = Mock(return_value=3)
        panel.slot_quantity = Mock(return_value=2)
        panel._quantity_preview = Mock(return_value=(object(), 2))
        with self.assertRaises(BatchUnconfirmed):
            panel.start_batch(HOME_RECIPES[ORNAMENT], 2)
        self.assertEqual(self.task.click.call_args_list.count(call(0.820, 0.839)), 1)
        panel.slot_quantity.assert_not_called()

    def test_lost_start_reuses_one_pending_record_and_stops_on_first_queue_change(self):
        panel = self.worker
        self.task.loop = Mock(return_value=[3, 3, 3, 3, 2, 3, 3, 2, 2])
        self.task.active_time = Mock(side_effect=range(0, 90, 3))
        self.task.click = Mock()
        self.task.sleep = Mock()
        panel._quantity_preview = Mock(return_value=(3, 1))
        panel.on_building = Mock(return_value=True)
        panel.on_recipe = Mock(return_value=True)
        panel.has_red_ingredient_count = Mock(return_value=False)
        panel._quantity = Mock(return_value=1)
        panel.count_idle_slots = Mock(side_effect=lambda frame: frame)
        panel.slot_quantity = Mock(return_value=1)
        pending = Mock()
        batch = panel.start_batch(HOME_RECIPES[ORNAMENT], 1, before_start=pending)
        pending.assert_called_once_with(1)
        self.assertEqual(batch.quantity, 1)
        self.assertEqual(self.task.click.call_count, 3)
