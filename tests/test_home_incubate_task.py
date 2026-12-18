import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import cv2
import numpy as np
import polib
from ok import Box, WaitFailedException
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.data.feature_list import FeatureList
from src.data.lang import SUPPORTED_LOCALES
from src.home.hatch import HatchCollector
from src.home.incubate import HatchIncubator, SelectiveIncubator
from src.home.production import count_idle_slots
from src.image.home_hatch import has_card_cost, scroll_position, visible_eggs
from src.tasks.onetime.home_hatch_task import HomeHatchTask
from tests.test_home_fixtures import screen_executor

ROOT = Path(__file__).resolve().parents[1]


def paste(frame, name, x, y):
    crop = cv2.imread(str(ROOT / "tests/fixtures/home_hatch" / f"{name}.png"))
    assert crop is not None, name
    h, w = crop.shape[:2]
    frame[y : y + h, x : x + w] = crop
    return frame


class HomeIncubateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.features = FeatureSet(debug=False, coco_json="", **config["template_matching"])
        claim = cv2.imread(str(ROOT / "ok_templates/home_hatch_claim.png"))
        assert claim is not None
        cls.claim = cv2.resize(claim, (1920, 1080), interpolation=cv2.INTER_AREA)
        empty = cls.claim.copy()
        empty[168:940, 515:1210] = 220
        empty[540:950, 206:462] = 60
        cls.empty = paste(empty, "empty_slots", 211, 550)
        # 同一座空桩，前四格依次为其他桩孵化中、带标志、其他桩排队中、可用。
        cls.other = paste(empty.copy(), "other_station", 530, 184)
        cls.queued = paste(cls.other.copy(), "other_queue", 530, 184)
        cls.ready = paste(cls.queued.copy(), "available", 910, 184)
        cls.ready[184:325, 775:901] = cls.other[184:325, 775:901]
        paste(cls.ready, "card_cost", 1270, 300)
        paste(cls.ready, "start_button", 1470, 866)
        cls.prompt = paste(np.zeros_like(cls.claim), "card_prompt", 515, 470)
        cls.checked = paste(cls.prompt.copy(), "remembered", 865, 537)
        cls.started = empty.copy()
        cls.started[550:650, 211:304] = cls.claim[550:650, 211:304]

    def setUp(self):
        executor = screen_executor()
        executor.feature_set = self.features
        self.task = task = HomeHatchTask(executor, Mock(tr=str))
        task.config = dict(task.default_config)
        task.click = self.click = Mock(return_value=True)
        task.sleep = Mock()
        task.scroll_relative = self.scroll = Mock()
        self.inc = HatchIncubator(task)

    def replay(self, *frames):
        stream = iter(frames)
        self.task.loop = Mock(side_effect=lambda *args, **kwargs: stream)

    def test_registered_default_and_translations(self):
        task = self.task
        self.assertIn([HomeHatchTask.__module__, HomeHatchTask.__name__], config["onetime_tasks"])
        self.assertNotIn("HomeIncubateTask", [name for _, name in config["onetime_tasks"]])
        self.assertTrue(task.visible)
        self.assertEqual(task.name, "自动孵化")
        self.assertEqual(task.config["孵化模式"], "仅领取")
        self.assertEqual(task.config["选蛋策略"], "按条件筛选")
        self.assertIs(task.config["允许特殊标志蛋"], False)
        for locale in SUPPORTED_LOCALES:
            catalog = polib.mofile(str(ROOT / "i18n" / locale / "LC_MESSAGES/ok.mo"))
            choices = [option for spec in task.config_type.values() for option in spec.get("options", [])]
            for key in [task.name, task.description, *task.default_config, *task.config_description.values(), *choices]:
                self.assertTrue(catalog.find(key).msgstr, (locale, key))

    def test_one_task_selects_exactly_one_collector_and_never_falls_back_to_ordered(self):
        task = self.task
        with (
            patch("src.tasks.onetime.home_hatch_task.HatchCollector") as collect,
            patch("src.tasks.onetime.home_hatch_task.SelectiveIncubator") as selective,
            patch("src.tasks.onetime.home_hatch_task.HatchIncubator") as ordered,
        ):
            task.info_set = Mock()
            task.run()
            collect.return_value.run.assert_called_once_with(shared_visit=False)
            selective.assert_not_called()
            ordered.assert_not_called()
            task.config.update({"孵化模式": "领取并补蛋", "允许特殊标志蛋": True})
            task.run(shared_visit=True)
            selective.assert_called_once_with(task)
            selective.return_value.run.assert_called_once_with(shared_visit=True)
            ordered.assert_not_called()
            task.config["选蛋策略"] = "按列表顺序"
            task.run()
            ordered.assert_called_once_with(task, include_special=True)
            ordered.return_value.run.assert_called_once_with(shared_visit=False)
            task.config["选蛋策略"] = "invalid"
            with self.assertRaises(ValueError):
                task.run()
            self.assertEqual([ctor.call_count for ctor in (collect, selective, ordered)], [1, 1, 1])

    def test_read_marks_queue_and_empty_cells_at_game_resolutions(self):
        for size in ((1280, 720), (1920, 1080), (2560, 1440), (3840, 2160)):
            with self.subTest(size=size):
                eggs = visible_eggs(cv2.resize(self.claim, size))
                self.assertEqual(len(eggs), 22)
                self.assertEqual([i for i, e in enumerate(eggs) if e.busy], [0, 1, 2, 3])
                self.assertEqual([i for i, e in enumerate(eggs) if e.special], [4, 19, 20, 21])
                self.assertEqual([e.x for e in visible_eggs(cv2.resize(self.ready, size)) if e.selected], [967])
                self.assertTrue(has_card_cost(cv2.resize(self.ready, size)))
                self.assertFalse(has_card_cost(cv2.resize(self.other, size)))
        self.assertFalse(visible_eggs(self.empty))
        self.assertFalse(has_card_cost(np.zeros_like(self.ready)))

    def test_only_starts_first_free_unmarked_egg_and_verifies_slot(self):
        self.assertEqual(count_idle_slots(self.task, self.other), 4)
        self.assertEqual(count_idle_slots(self.task, self.started), 3)
        self.replay(
            self.other,
            self.other,
            self.queued,
            self.queued,
            self.ready,
            self.ready,
            self.ready,
            self.prompt,
            self.prompt,
            self.checked,
            self.checked,
            self.other,
            self.started,
            None,
            self.started,
            self.started,
        )
        egg = self.inc._select_next(self.other, 4)
        self.assertIsNotNone(egg)
        _, free = self.inc._queue(after_start=4, egg=egg)
        self.assertEqual(free, 3)
        clicks = [c.args for c in self.click.call_args_list]
        self.assertEqual([round(c[0] * 1920) for c in clicks[:3]], [840, 967, 1574])
        self.assertEqual(
            [c[0].name for c in clicks[3:]],
            [FeatureList.dialog_remember_uncheck] * 2 + [FeatureList.confirm_button_2] * 2,
        )
        self.assertEqual(len(clicks), 7)

    def test_special_option_preserves_order_and_never_includes_busy_eggs(self):
        for enabled, expected in ((False, (586, 392)), (True, (1094, 244))):
            with self.subTest(enabled=enabled):
                inc = HatchIncubator(self.task, include_special=enabled)
                inc._preview = Mock(return_value=True)
                self.assertTrue(inc._select_next(self.claim, 1))
                egg = inc._preview.call_args.args[0]
                self.assertEqual((egg.x, egg.y), expected)

    def test_scrolled_row_can_start_partway_down_book(self):
        frame = self.empty.copy()
        frame[193:455, 1200:1203] = 181
        scrolled = paste(self.empty.copy(), "scrolled", 530, 227)
        scrolled[336:600, 1200:1203] = 181
        self.assertEqual(scroll_position(frame), 0)
        self.assertGreater(scroll_position(scrolled) or 0, 100)
        self.inc._preview = Mock(return_value=True)
        self.replay(frame, frame, scrolled)
        self.assertTrue(self.inc._select_next(frame, 4))
        egg = self.inc._preview.call_args.args[0]
        self.assertEqual((egg.x, egg.y), (713, 286))
        self.assertEqual(self.scroll.call_count, 2)

    def test_end_of_list_and_no_eggs_stop_without_click(self):
        self.assertFalse(self.inc._select_next(self.empty, 4))
        frame = self.empty.copy()
        frame[193:455, 1200:1203] = 181
        self.replay(*[frame] * 4)
        self.assertFalse(self.inc._select_next(frame, 4))
        self.assertEqual(self.scroll.call_count, 3)
        self.click.assert_not_called()

    def test_new_placement_skips_across_stations_and_refreshes_after_reordering(self):
        inc = self.inc
        inc.started = 1
        inc._queue = Mock(side_effect=[(self.other, 2), (self.other, 1), (self.claim, 0)])
        inc._preview = Mock(side_effect=[False, True, True])
        with patch.object(HatchCollector, "process_building") as claim:
            inc.process_building()
        claim.assert_called_once()
        self.assertEqual([c.kwargs.get("after_start") for c in inc._queue.call_args_list], [None, 2, 1])
        self.assertEqual([c.args[0].x for c in inc._preview.call_args_list], [840, 967, 967])
        self.assertEqual(inc.started, 3)

    def test_full_station_and_failed_placement_do_not_retry(self):
        with patch.object(HatchCollector, "process_building"):
            self.replay(self.claim, self.claim)
            self.inc.process_building()
            self.click.assert_not_called()
            self.replay(
                self.other, self.other, self.other, self.queued, self.queued, self.ready, self.ready, self.ready
            )
            with self.assertRaisesRegex(WaitFailedException, "未能确认孵化已开始"):
                self.inc.process_building()
        self.assertEqual(self.inc.started, 0)
        self.assertEqual(sum(c.args[0] == 0.82 for c in self.click.call_args_list), 1)

    def test_rejects_changed_selection_cancel_and_ambiguous_buttons(self):
        target = visible_eggs(self.ready)[3]
        for text in ("取消孵化", "完成孵化", "确认", ""):
            with self.subTest(text=text):
                self.task.ocr = Mock(return_value=[Mock(name="button")])
                self.task.ocr.return_value[0].name = text
                self.replay(self.ready, self.ready)
                with self.assertRaises(WaitFailedException):
                    self.inc._preview(target, 4)
        self.click.assert_not_called()

    def test_local_filter_stops_at_dawn_egg_and_keeps_collecting(self):
        inc = SelectiveIncubator(self.task)
        label = Mock()
        label.name = " 曦 光 之 蛋。"
        inc._read = Mock(return_value=[label])
        egg = next(e for e in visible_eggs(self.ready) if e.selected)
        with patch("src.home.incubate.egg_selection_visible", return_value=True):
            self.assertFalse(inc._allowed(self.ready, egg))
        self.assertTrue(inc.exhausted)
        with patch.object(HatchCollector, "process_building") as claim, patch.object(inc, "_queue") as queue:
            inc.process_building()
        claim.assert_called_once()
        queue.assert_not_called()
        self.click.assert_not_called()

    def test_local_filter_checks_game_text_before_selecting(self):
        for title in ("健康的恩赞奇波蛋", "健康的恩贊奇波蛋", "健康な恩恵のキボのタマゴ"):
            self.assertTrue(SelectiveIncubator(self.task)._matches_name(title, "egg_hatch_healthy_name"))
        for text in ("曦光之蛋", "曙光のタマゴ"):
            inc = SelectiveIncubator(self.task)
            label = Mock()
            label.name = text
            inc._read = Mock(return_value=[label])
            inc._preview = Mock()
            self.assertIsNone(inc._select_next(self.ready, 4))
            self.assertTrue(inc.exhausted)
            inc._preview.assert_not_called()

    def test_local_filter_requires_selected_egg_and_matching_name(self):
        inc = SelectiveIncubator(self.task)
        egg = next(e for e in visible_eggs(self.ready) if e.selected)
        inc._name = Mock(side_effect=["普通的恩赞", "普通的丰壤"])
        with patch("src.home.incubate.egg_selection_visible", return_value=False):
            self.assertFalse(inc._allowed(self.ready, egg))
            inc._name.assert_not_called()
        with patch("src.home.incubate.egg_selection_visible", return_value=True):
            self.assertFalse(inc._allowed(self.ready, egg))
        self.click.assert_not_called()

    def test_local_healthy_egg_requires_only_aptitude_badge(self):
        inc = SelectiveIncubator(self.task)
        frame = cv2.resize(self.ready, (2560, 1440))
        description = Box(1670, 663, 600, 36)
        aptitude = Box(1680, 585, 70, 26)
        text = Box(1800, 585, 200, 26)
        self.task.ocr = Mock(return_value=[aptitude, text])
        labels = {
            "egg_hatch_plain_desc": [description],
            "egg_hatch_aptitude": [aptitude],
            "egg_hatch_aptitude_desc": [text],
        }
        inc._read = lambda frame, region, *keys: [box for key in keys for box in labels.get(key, [])]
        inc._box = Mock(return_value=Mock(y=554))
        with patch("src.home.incubate.egg_trait_rows", return_value=[(33, 62)]):
            self.assertTrue(inc._traits_safe(frame, True))
            labels["egg_hatch_special"] = [text]
            self.assertFalse(inc._traits_safe(frame, True))
            labels["egg_hatch_special"] = []
            self.task.ocr.return_value = [aptitude, text, Mock()]
            self.assertFalse(inc._traits_safe(frame, True))

    def test_unrelated_popup_never_confirmed_even_when_checked(self):
        story = cv2.imread(str(ROOT / "ok_templates/screenshot_20261126_123650.png"))
        self.assertIsNone(self.inc._card_action(story))
        self.task.ocr = Mock(return_value=[])
        self.replay(self.checked)
        with self.assertRaises(WaitFailedException):
            self.inc._queue(after_start=4)
        self.click.assert_not_called()

    def test_japanese_card_confirmation_excludes_card_replacement(self):
        # ui_eggSelectCard_tip_text_1 和 _2 都包含「孵化」「ステラカード」「消費」。
        for lines, expected in (
            (("今回の孵化には", "普通のステラカード×1を消費します。", "孵化を確定しますか？"), True),
            (
                (
                    "選択していたステラカードはゲーム内ですべて消費されました。",
                    "今回の孵化に使用するステラカードを変更しますか？",
                ),
                False,
            ),
            (("今回の孵化には普通のステラカード×1を消費します。",), False),
            (("孵化を確定しますか？",), False),
        ):
            with self.subTest(lines=lines):
                self.task.ocr = Mock(return_value=[Box(0, 0, 1, 1, name=line) for line in lines])
                action = self.inc._card_action(self.checked)
                self.assertEqual(getattr(action, "name", None), FeatureList.confirm_button_2 if expected else None)

    def test_confirmation_requires_fresh_check_and_pending_start(self):
        self.replay(self.checked)
        with self.assertRaises(WaitFailedException):
            self.inc._queue()
        self.click.assert_not_called()
        self.replay(self.prompt, self.prompt, None, self.prompt)
        with self.assertRaises(WaitFailedException):
            self.inc._queue(after_start=4)
        self.click.assert_not_called()
        self.replay(self.ready, self.ready, self.checked, self.started, self.started)
        self.inc._queue(after_start=4, egg=next(e for e in visible_eggs(self.ready) if e.selected))
        self.assertEqual(self.click.call_count, 2)
        self.assertEqual(self.click.call_args.args[0].name, FeatureList.confirm_button_2)
