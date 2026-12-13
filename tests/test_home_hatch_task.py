import unittest
from unittest.mock import MagicMock, call, patch

from ok.feature.Box import Box

from src.data.feature_list import FeatureList
from src.tasks.onetime.home_building_task import HomeBuildingTask
from src.tasks.onetime.home_hatch_task import HomeHatchTask, _EggSlot, _HatchClaimInterrupted


class HomeHatchTaskTest(unittest.TestCase):
    def _claim_task(self, windows, *, pillars=(), claims=None, results=()):
        task = HomeHatchTask(MagicMock(), MagicMock())
        task.box_of_screen = MagicMock(side_effect=lambda *region: region)
        task.loop = MagicMock(side_effect=windows)
        task.click = MagicMock()
        task.ensure_main = MagicMock()
        task._start_initial_eggs = MagicMock()
        matches = {
            FeatureList.tutorial_close: dict.fromkeys(pillars, True),
            FeatureList.home_hatch_collect: claims or {},
            FeatureList.home_hatch_result: dict.fromkeys(results, True),
        }
        task.find_one = MagicMock(side_effect=lambda feature, *, frame, **_: matches[feature].get(frame))
        return task

    def test_claim_is_bounded_and_closes_result_before_next_claim(self):
        task = self._claim_task(
            [
                ["ready one"],
                ["animation", "retry one", "result"],
                ["result", "transition", "ready two"],
                ["ready two"],
                ["result"],
                ["empty"],
                ["empty"],
            ],
            pillars=("ready one", "retry one", "ready two", "empty"),
            claims={"ready one": "claim one", "retry one": "retry claim one", "ready two": "claim two"},
            results=("result",),
        )

        task.process_building()

        self.assertEqual(
            task.click.call_args_list,
            [
                call("claim one", after_sleep=1),
                call("retry claim one", after_sleep=1),
                call(0.5, 0.93, after_sleep=1),
                call(0.5, 0.93, after_sleep=1),
                call("claim two", after_sleep=1),
                call(0.5, 0.93, after_sleep=1),
            ],
        )
        task.ensure_main.assert_not_called()
        task._start_initial_eggs.assert_not_called()

    def test_crisis_after_claim_returns_to_main_before_rescanning(self):
        task = self._claim_task(
            [["ready one"], ["crisis"], ["ready two"], ["result"], ["empty"], ["empty"]],
            pillars=("ready one", "ready two", "empty"),
            claims={"ready one": "claim one", "crisis": "false match", "ready two": "claim two"},
            results=("result",),
        )
        events = MagicMock()
        events.attach_mock(task.ensure_main, "ensure_main")
        events.attach_mock(task.click, "click")
        events.attach_mock(task._start_initial_eggs, "start_eggs")
        with patch.object(HomeBuildingTask, "run", side_effect=task.process_building) as scan:
            events.attach_mock(scan, "scan")
            task.run_with_egg_hatching()

        self.assertEqual(
            events.mock_calls,
            [
                call.scan(),
                call.click("claim one", after_sleep=1),
                call.ensure_main(),
                call.scan(),
                call.click("claim two", after_sleep=1),
                call.click(0.5, 0.93, after_sleep=1),
                call.start_eggs(),
            ],
        )
        self.assertFalse(task._start_eggs)

    def test_unknown_page_after_closing_result_restarts_without_another_click(self):
        task = self._claim_task(
            [["ready"], ["result"], ["unknown"], ["empty"]],
            pillars=("ready", "empty"),
            claims={"ready": "claim"},
            results=("result",),
        )
        with patch.object(HomeBuildingTask, "run", side_effect=task.process_building) as scan:
            task.run()

        self.assertEqual(scan.call_count, 2)
        task.ensure_main.assert_called_once_with()
        self.assertEqual(task.click.call_args_list, [call("claim", after_sleep=1), call(0.5, 0.93, after_sleep=1)])

    def test_repeated_unknown_page_stops_after_restart_limit(self):
        task = self._claim_task([["unknown"]] * 3, claims={"unknown": "false match"})
        with (
            patch.object(HomeBuildingTask, "run", side_effect=task.process_building) as scan,
            self.assertRaises(_HatchClaimInterrupted),
        ):
            task.run()

        self.assertEqual(scan.call_count, 3)
        self.assertEqual(task.ensure_main.call_count, 3)
        task.click.assert_not_called()

    def test_scan_collects_matches_across_frames_once_per_column(self):
        task = MagicMock()
        task.ROW_COUNT = HomeBuildingTask.ROW_COUNT
        task.COLUMN_COUNT = HomeBuildingTask.COLUMN_COUNT
        task.ROW_BOUNDARIES = HomeBuildingTask.ROW_BOUNDARIES
        task.COLUMN_BOUNDARIES = HomeBuildingTask.COLUMN_BOUNDARIES
        task.box_of_screen.return_value = Box(80, 14, 720, 29)
        first = Box(100, 20, 10, 10)
        repeated = Box(105, 20, 10, 10)
        third = Box(470, 20, 10, 10)
        task.loop.return_value = ["frame1", "frame2"]
        task.find_feature.side_effect = [[first], [repeated, third]]
        result = HomeBuildingTask._find_row_buildings(task)
        self.assertEqual(result, {(0, 0): first, (0, 2): third})

    def test_two_rows_in_same_column_are_distinct(self):
        from ok.feature.Box import Box

        task = MagicMock()
        task.ROW_COUNT = HomeBuildingTask.ROW_COUNT
        task.COLUMN_COUNT = HomeBuildingTask.COLUMN_COUNT
        task.ROW_BOUNDARIES = HomeBuildingTask.ROW_BOUNDARIES
        task.COLUMN_BOUNDARIES = HomeBuildingTask.COLUMN_BOUNDARIES
        task.box_of_screen.return_value = Box(80, 140, 720, 580)
        task.loop.return_value = ["frame1", "frame2"]
        upper = Box(100, 200, 20, 20)
        lower = Box(100, 500, 20, 20)
        task.find_feature.side_effect = [[upper, lower], [upper, lower]]
        result = HomeBuildingTask._find_row_buildings(task)
        self.assertEqual(result, {(0, 0): upper, (1, 0): lower})

    def test_bottom_two_rows_allow_empty_last_cell(self):
        from ok.feature.Box import Box

        task = MagicMock()
        task.ROW_COUNT = HomeBuildingTask.ROW_COUNT
        task.COLUMN_COUNT = HomeBuildingTask.COLUMN_COUNT
        task.ROW_BOUNDARIES = HomeBuildingTask.ROW_BOUNDARIES
        task.COLUMN_BOUNDARIES = HomeBuildingTask.COLUMN_BOUNDARIES
        task.box_of_screen.return_value = Box(154, 270, 1382, 572)
        task.loop.return_value = ["frame"]
        upper = [Box(x, 410, 60, 60) for x in (270, 617, 964, 1311)]
        lower = [Box(x, 710, 60, 60) for x in (270, 617, 964)]
        task.find_feature.return_value = upper + lower
        result = HomeBuildingTask._find_row_buildings(task)
        self.assertEqual(set(result), {(0, 0), (0, 1), (0, 2), (0, 3), (1, 0), (1, 1), (1, 2)})

    def test_stops_mid_batch_at_building_limit(self):
        task = MagicMock()
        task.MAX_SCROLLS = 5
        task.MAX_BUILDINGS = 3
        task.ROW_COUNT = 2
        task._find_row_buildings.side_effect = [
            {(0, 0): "first"},
            {(0, 0): "skip", (1, 0): "third", (1, 2): "second"},
        ]
        task._scroll_to_next_row_at_end.return_value = False

        HomeBuildingTask.run(task)

        self.assertEqual(task._visit_building.call_args_list, [call("first"), call("second"), call("third")])
        task._scroll_to_next_row_at_end.assert_called_once_with()

    def test_does_not_rescan_when_scroll_stops(self):
        task = MagicMock()
        task.MAX_SCROLLS = 5
        task.MAX_BUILDINGS = 3
        task.ROW_COUNT = 2
        task._find_row_buildings.return_value = {}
        task._scroll_to_next_row_at_end.return_value = True

        HomeBuildingTask.run(task)

        task._find_row_buildings.assert_called_once_with()
        task._visit_building.assert_not_called()

    def test_claim_stops_after_four(self):
        task = self._claim_task(
            [["ready"], ["result"], ["ready"]] * 4,
            pillars=("ready",),
            claims={"ready": "claim"},
            results=("result",),
        )
        task._start_eggs = True
        task.process_building()
        self.assertEqual(task.click.call_args_list, [call("claim", after_sleep=1), call(0.5, 0.93, after_sleep=1)] * 4)
        task._start_initial_eggs.assert_called_once_with()

    def test_read_current_slot_name_and_stop_egg(self):
        task = MagicMock()
        slot = _EggSlot(0, 0)
        first = Box(705, 400, 150, 24, name="普通的恩赞...")
        stop = Box(705, 400, 150, 24, name="曦光之蛋")
        task._egg_read.side_effect = [[first], [stop], [first, stop]]
        self.assertEqual(HomeHatchTask._egg_slot_name(task, "frame", slot), "普通的恩赞")
        self.assertEqual(HomeHatchTask._egg_slot_name(task, "frame", slot), "曦光之蛋")
        self.assertEqual(HomeHatchTask._egg_slot_name(task, "frame", slot), "")

    def _egg_scan_task(self):
        task = HomeHatchTask(MagicMock(), MagicMock())
        task.loop = MagicMock(return_value=["pillar"])
        task.next_frame = MagicMock(return_value="pillar")
        task._egg_read = MagicMock(return_value=[True])
        task._has_idle_hatch_slot = MagicMock(return_value=True)
        task._egg_slot_name = MagicMock(return_value="")
        task._egg_corner_clear = MagicMock(return_value=True)
        return task

    def test_no_eligible_eggs_skips_search_but_not_claims_for_rest_of_run(self):
        for name in ("", "曦光之蛋", "普通的恩赞"):
            with self.subTest(name=name):
                task = self._egg_scan_task()
                task.box_of_screen = MagicMock()
                task.click = MagicMock()
                task._find_hatch_claim = MagicMock(side_effect=[None, "claim", None, None, None])
                task._wait_and_close_hatch_result = MagicMock()
                task._egg_slot_name.return_value = name
                # 列表名未识别出曦光之蛋时，详情页仍能识别。
                task._safe_egg_start = MagicMock(return_value="曦光之蛋")
                task._start_initial_eggs = MagicMock(wraps=task._start_initial_eggs)

                def scan():
                    task.process_building()
                    task.process_building()

                with patch.object(HomeBuildingTask, "run", side_effect=scan):
                    task.run_with_egg_hatching()
                    task._start_initial_eggs.assert_called_once_with()
                    task._wait_and_close_hatch_result.assert_called_once()
                    task.run_with_egg_hatching()
                    self.assertEqual(task._start_initial_eggs.call_count, 2)

    def test_scan_rechecks_same_cell_after_start_and_stops_at_dawn_egg(self):
        task = self._egg_scan_task()
        task._start_eggs = True
        task._egg_slot_name.side_effect = ["普通的恩赞", "稀有的丰壤", "普通的丰壤", "健康的恩赞", "曦光之蛋"]
        task._try_start_egg = MagicMock(side_effect=[True, None, True, None])
        task.scroll = MagicMock()

        task._start_initial_eggs()

        self.assertFalse(task._start_eggs)
        self.assertEqual(
            task._try_start_egg.call_args_list,
            [
                call(_EggSlot(0, 0), "普通的恩赞"),
                call(_EggSlot(0, 0), "稀有的丰壤"),
                call(_EggSlot(0, 1), "普通的丰壤"),
                call(_EggSlot(0, 1), "健康的恩赞"),
            ],
        )
        task.scroll.assert_not_called()

    def test_lost_pillar_does_not_disable_hatching_at_next_pillar(self):
        task = self._egg_scan_task()
        task._start_eggs = True
        task.next_frame.return_value = None
        task._start_initial_eggs()
        task._egg_slot_name.assert_called_once()
        self.assertTrue(task._start_eggs)

    def test_scan_stops_when_sidebar_has_no_idle_slot(self):
        task = self._egg_scan_task()
        task._start_eggs = True
        task._has_idle_hatch_slot.return_value = False
        task._try_start_egg = MagicMock()
        task._start_initial_eggs()
        self.assertTrue(task._start_eggs)
        task._egg_slot_name.assert_not_called()
        task._try_start_egg.assert_not_called()

    def test_scan_stops_when_no_idle_slot_remains_after_start(self):
        task = self._egg_scan_task()
        task._start_eggs = True
        task._egg_slot_name.return_value = "普通的恩赞"
        task._try_start_egg = MagicMock(return_value=False)
        task._start_initial_eggs()
        self.assertTrue(task._start_eggs)
        task._try_start_egg.assert_called_once_with(_EggSlot(0, 0), "普通的恩赞")
        task.next_frame.assert_not_called()

    def test_select_egg_and_skip_when_pillar_does_not_recover(self):
        task = MagicMock()
        slot = _EggSlot(0, 0)
        action = Box(1950, 1190, 105, 35, name="开始孵化")
        task.loop.return_value = ["ready1", "ready2"]
        task._egg_box.side_effect = lambda region: region
        task._safe_egg_start.return_value = action
        task._has_idle_hatch_slot.return_value = True
        task._confirm_started_egg.return_value = None
        task._egg_read.return_value = []
        task.active_time.side_effect = [1.0, 1.3]
        self.assertIsNone(HomeHatchTask._try_start_egg(task, slot, "普通的恩赞"))
        self.assertEqual(
            task.click.call_args_list,
            [call(slot.box(-8, -8, 8, 8), after_sleep=0.25), call(action, after_sleep=0.45)],
        )
        task._confirm_started_egg.assert_called_once_with()
        task.logger.warning.assert_called_once()

    def test_requires_selected_matching_egg_with_start_action(self):
        task = MagicMock()
        slot = _EggSlot(0, 0)
        title = Box(1680, 285, 240, 30, name="普通的恩赞奇波蛋")
        action = Box(1950, 1190, 105, 35, name="开始孵化")
        readings = {"egg_hatch_name": [title], "egg_hatch_start": [action]}
        task._egg_read.side_effect = lambda frame, region, *keys: [box for key in keys for box in readings.get(key, [])]
        self.assertIs(HomeHatchTask._safe_egg_start(task, "frame", slot, "普通的恩赞"), action)
        readings["egg_hatch_cancel"] = [True]
        self.assertIsNone(HomeHatchTask._safe_egg_start(task, "frame", slot, "普通的恩赞"))
        readings["egg_hatch_cancel"] = []
        self.assertIsNone(HomeHatchTask._safe_egg_start(task, "frame", slot, "普通的丰壤"))
        readings["egg_hatch_name"] = []
        readings["egg_hatch_stop"] = [Box(1680, 285, 150, 30, name="曦光之蛋")]
        self.assertEqual(HomeHatchTask._safe_egg_start(task, "frame", slot, "普通的恩赞"), "曦光之蛋")
        task._egg_slot_selected.return_value = False
        self.assertIsNone(HomeHatchTask._safe_egg_start(task, "frame", slot, "普通的恩赞"))

    @patch("src.tasks.onetime.home_hatch_task.egg_trait_rows", return_value=[(33, 62)])
    def test_healthy_egg_requires_only_the_aptitude_badge(self, trait_rows):
        task = MagicMock()
        frame = MagicMock(shape=(1440, 2560, 3))
        aptitude = Box(1687, 588, 52, 30, name="资质")
        explanation = Box(1795, 587, 235, 28, name="孵化出资质更强的个体。")
        description = Box(1680, 652, 300, 30, name="栗栗花找到的蛋，能够孵化出拥有更")
        readings = {
            "egg_hatch_plain_desc": [description],
            "egg_hatch_aptitude": [aptitude],
            "egg_hatch_aptitude_desc": [explanation],
        }
        task._egg_read.side_effect = lambda frame, region, key: readings.get(key, [])
        task._egg_box.return_value = MagicMock(y=554)
        task.ocr.return_value = [aptitude, explanation]
        self.assertTrue(HomeHatchTask._egg_traits_safe(task, frame, True))
        for trait in ("闪光", "星彩"):
            with self.subTest(trait=trait):
                readings["egg_hatch_special"] = [Box(1687, 630, 52, 30, name=trait)]
                self.assertFalse(HomeHatchTask._egg_traits_safe(task, frame, True))
        readings["egg_hatch_special"] = []
        trait_rows.return_value = [(33, 62), (72, 94)]
        self.assertFalse(HomeHatchTask._egg_traits_safe(task, frame, True))
        trait_rows.return_value = None
        self.assertFalse(HomeHatchTask._egg_traits_safe(task, frame, True))

    def test_idle_slot_uses_presence_of_any_idle_label(self):
        labels = [Box(610, 1562, 146, 54, name="空闲中"), Box(616, 1759, 150, 57, name="空闲中")]
        task = MagicMock()
        task.ocr.side_effect = [[], labels[:1], labels]
        self.assertIs(HomeHatchTask._has_idle_hatch_slot(task, "full"), False)
        self.assertIs(HomeHatchTask._has_idle_hatch_slot(task, "one idle"), True)
        self.assertIs(HomeHatchTask._has_idle_hatch_slot(task, "two idle"), True)
        task.lang.home_order.matchers_for_all_locales.assert_called_with("queue_idle")

    def test_confirm_hatching_dialog_once_and_check_only_stable_sidebar(self):
        for has_idle in (True, False):
            with self.subTest(has_idle=has_idle):
                task = MagicMock()
                button = Box(1635, 848, 60, 30, name="确认")
                task.loop.return_value = [
                    "other dialog",
                    "hatch prompt",
                    "hatch prompt",
                    "early",
                    "other dialog",
                    "recovered",
                    "too soon",
                    "stable",
                ]
                task.ocr.return_value = [button]
                readings = {
                    ("hatch prompt", "egg_hatch_confirm"): [True],
                    ("early", "egg_hatch_pillar"): [True],
                    ("recovered", "egg_hatch_pillar"): [True],
                    ("too soon", "egg_hatch_pillar"): [True],
                    ("stable", "egg_hatch_pillar"): [True],
                }
                task._egg_read.side_effect = lambda frame, region, key: readings.get((frame, key), [])
                task._has_idle_hatch_slot.return_value = has_idle
                task.active_time.side_effect = [1.0, 1.3, 1.4, 1.6]
                self.assertIs(HomeHatchTask._confirm_started_egg(task), has_idle)
                task._has_idle_hatch_slot.assert_called_once_with("stable")
                task.click.assert_called_once_with(button, after_sleep=1.5)
                task.send_key.assert_not_called()

    def test_confirm_returns_unknown_when_pillar_does_not_recover(self):
        task = MagicMock()
        task._egg_read.side_effect = lambda frame, region, key: (
            [True] if frame == "hatch prompt" and key == "egg_hatch_confirm" else []
        )
        task.loop.return_value = ["other dialog"]
        self.assertIsNone(HomeHatchTask._confirm_started_egg(task))
        task.click.assert_not_called()
        task.send_key.assert_not_called()
        task._has_idle_hatch_slot.assert_not_called()

        task.loop.return_value = ["hatch prompt", "hatch prompt"]
        task.ocr.return_value = []
        self.assertIsNone(HomeHatchTask._confirm_started_egg(task))
        task.click.assert_not_called()
        task.send_key.assert_called_once_with("esc", after_sleep=0.4)
        task._has_idle_hatch_slot.assert_not_called()


if __name__ == "__main__":
    unittest.main()
