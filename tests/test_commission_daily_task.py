"""Replay an event commission through its public task and the queue's actual settlement checks."""

from unittest.mock import Mock

from src.data.page import page_main
from src.tasks.onetime.commission_daily_task import (
    COMMISSION_RETURN_BOX,
    COMMISSION_START_BOX,
    EVENT_TEAM_TITLE_BOX,
    CommissionDailyTask,
    EventStage,
)
from tests.test_daily_queue_adapter import DailyQueueFixture


class EventCommissionTests(DailyQueueFixture):
    def setUp(self):
        super().setUp()
        task = self.task = self.make(CommissionDailyTask)
        task.config.update({"选择委托": "祖灵战歌", "使用游戏内自动战斗": True})
        boards = {
            "first": EventStage("告灵之章", 120, 30),
            "other": EventStage("归胜之章", 30, 30),
            "changed": EventStage("告灵之章", 30, 20),
            "paid": EventStage("告灵之章", 30, 30),
            "empty": EventStage("告灵之章", 0, 30),
        }
        task.box_of_screen = lambda *bounds: bounds
        task.is_loading_screen = lambda frame: frame == "loading"
        task._handle_bond_level_up = Mock(return_value=False)
        task._event_menu_visible = lambda frame: frame == "menu"
        task._event_challenge = lambda frame, names: "challenge" if frame in boards else None
        task._read_event_stage = boards.__getitem__
        task._game_auto_combat_enabled = lambda frame: True if frame == "combat" else None
        task._ui_page_appear_in_frame = lambda page, frame: page == page_main and frame == "main"
        task.find_button = lambda box, *, frame, thresholds: {
            (COMMISSION_START_BOX, "team"): "start",
            (COMMISSION_RETURN_BOX, "result"): "return",
        }.get((box, frame))
        task.ocr = lambda box, *, frame, match: frame == "team" and box == EVENT_TEAM_TITLE_BOX and match == "告灵之章"

    def test_retries_wait_for_the_same_chapter_cost_and_confirmed_deduction(self):
        task = self.task
        actions = []
        first = ("first", "first", "first", "unknown", "team", "combat", "result")
        delayed = ("first", "first", "other", "changed", "paid")
        second = ("paid", "team", "combat", "result", "empty", "empty")
        sequence = first + delayed + second + ("empty", "loading", "menu", "main")

        def frames():
            for index, frame in enumerate(sequence):
                self.now = index
                yield frame
            self.fail("Unexpected frame after returning to the main screen")

        self.now = 0
        task.active_time = lambda: self.now
        task.next_frame = Mock(side_effect=frames())
        task.click = task.send_key = lambda action: actions.append((sequence[self.now], action))
        self.executor.current_task = task
        task.run()
        self.assertEqual(
            actions,
            [
                ("first", "challenge"),
                ("first", "challenge"),
                ("team", "start"),
                ("result", "return"),
                ("paid", "challenge"),
                ("team", "start"),
                ("result", "return"),
                ("empty", "esc"),
                ("menu", "esc"),
            ],
        )
        (history,) = self.host.snapshot.history.values()
        self.assertEqual(history.result, "done")
        task.ensure_main.assert_not_called()
        task.screenshot.assert_not_called()
