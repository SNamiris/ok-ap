"""Single-account production through the queue, using an offline game and a temporary ledger."""

import time
from collections import Counter
from unittest.mock import Mock, patch

import numpy as np
from ok import TaskDisabledException, WaitFailedException
from ok.feature.Box import Box

from src.data.home_buildings import HomeBuilding
from src.data.home_orders import ORDER_DEMANDS
from src.home.buildings import BuildingNavigator
from src.home.orders.board import BoardScan
from src.home.production import QUEUE_CAPACITY, BatchUnconfirmed
from src.home.scheduler import TerminalRunner
from src.home.terminal import Rule
from src.home.workshop import Running
from src.super_queue.model import Member, Plan
from src.tasks.onetime.home_order_task import HomeOrderTask
from tests.test_super_queue_host import QueueFixture

WOOD, STONE = 300000, 301000
BOARD, CHARCOAL, BRICK, SALT = 350000, 350006, 351000, 353006
CARVING, FIGURE = 1200001, 1200002


def order(item, quantity=1):
    return Member("order", str(item), options={"quantity": quantity})


class Machine:
    """Game-side slots are independent of the terminal's records."""

    def __init__(self, case, building, *, free=QUEUE_CAPACITY):
        self.case = case
        self.building = HomeBuilding(building)
        self.older = QUEUE_CAPACITY - free
        self.rows = []
        self.receipts = 0
        self.fail_after_start = False
        self.panel = self
        case.machines.append(self)

    def free_slots(self):
        return QUEUE_CAPACITY - self.older - len(self.rows)

    def enqueue(self, batch, before_start):
        if not self.free_slots():
            return None
        self.idle_slot = self.older + len(self.rows)
        before_start(batch.quantity, batch.seconds)
        intent = self.case.home.read().starting
        self.case.assertIsNotNone(intent)
        self.case.assertEqual(
            (intent.item, intent.quantity, intent.index, intent.duration),
            (batch.item, batch.quantity, self.idle_slot, batch.seconds),
        )
        for item, count in batch.inputs:
            self.case.live[item] -= count * batch.quantity
            self.case.assertGreaterEqual(self.case.live[item], 0)
        self.case.starts.append((batch.item, batch.quantity))
        start = max(self.case.now, self.rows[-1][0]) if self.rows else self.case.now
        self.rows.append((start + batch.seconds, batch.item, batch.quantity))
        if self.fail_after_start:
            raise BatchUnconfirmed("lost confirmation")
        return Running(batch, self.idle_slot, self.case.now)

    def finish(self):
        self.case.now = max(self.case.now, self.rows[-1][0])

    def harvest(self):
        if self.rows and self.rows[0][0] <= self.case.now:
            self.receipts += 1
        while self.rows and self.rows[0][0] <= self.case.now:
            _, item, quantity = self.rows.pop(0)
            self.case.live[item] += quantity


class TerminalQueueFixture(QueueFixture):
    """A real queue and terminal with simulated building, inventory, board and clock readings."""

    def setUp(self):
        super().setUp()
        self.now = 1_800_000_000.0
        clock = Mock(wraps=time)
        clock.time.side_effect = lambda: self.now
        for module in (
            "src.tasks.onetime.super_queue_task",
            "src.home.scheduler",
            "src.home.terminal",
            "src.home.collection",
        ):
            self.enterContext(patch(f"{module}.time", clock))
        self.host.loop = Mock(return_value=range(400))
        self.host.active_time = lambda: self.now
        self.host.sleep.side_effect = self.sleep
        self.host.ui_ensure = Mock(return_value=True)
        self.host._recover_bond_level_up = Mock()
        self.live = Counter()
        self.starts = []
        self.machines = []
        self.worker = Machine(self, "workbench")
        nav = self.enterContext(patch("src.home.scheduler.BuildingNavigator")).return_value
        nav.MAX_SCROLLS = 1
        nav.numbered_cards.side_effect = lambda b, _: list(enumerate((m for m in self.machines if m.building == b), 1))
        self.enterContext(
            patch("src.home.scheduler.ProductionPanel", side_effect=lambda *_: nav.open.call_args.args[1])
        )
        self.enterContext(patch("src.home.scheduler.Workshop", side_effect=lambda panel: panel))
        self.inventory = self.enterContext(patch("src.home.scheduler.HomeInventory", autospec=True)).return_value
        self.bag_scan = self.inventory.scan
        self.bag_scan.side_effect = lambda: +self.live
        self.panel_counts = self.enterContext(
            patch("src.home.scheduler.read_recipe_counts", side_effect=lambda p, r, keys: self.read(keys))
        )
        self.scan = self.enterContext(patch("src.tasks.onetime.home_order_task.OrderBoard")).return_value.scan
        self.claim = self.enterContext(patch("src.home.harvest.claim_home", side_effect=self.harvest))
        board = self.board_task = HomeOrderTask(self.executor, self.app)
        board.config = dict(board.default_config)
        board.ensure_main = Mock()
        board.ui_ensure = Mock(return_value=True)
        self.executor.onetime_tasks.append(board)
        self.orders = Member("task", f"{HomeOrderTask.__module__}.HomeOrderTask")
        self.round = Member("replenish", "terminal")

    def buildings(self, *names):
        workers = {machine.building: machine for machine in self.machines}
        for name in names:
            building = HomeBuilding(name)
            if building not in workers:
                workers[building] = Machine(self, building)
        return workers

    def sleep(self, seconds):
        self.now += seconds

    def harvest(self, task):
        for worker in self.machines:
            worker.harvest()

    def read(self, keys):
        return {key: self.live[key] for key in keys}

    def finish(self, *members, **options):
        self.host.pending_plan = Plan(members, repeat=False, **options)
        result = self.host.run()
        self.assertEqual(result.status, "completed", result)
        self.assertFalse(result.review)
        self.assertFalse(self.host.snapshot.runs)
        return self.host.snapshot.history

    def run_board(self, *cards):
        for card in cards:
            self.assertTrue(any(q == card.quantity and card.item in items for (_, q), items in ORDER_DEMANDS.items()))
        self.scan.return_value = BoardScan(list(cards), 0, self.read({card.item for card in cards}))
        with (
            patch.object(self.executor, "current_task", self.board_task),
            patch("src.tasks.onetime.home_order_task.time", side_effect=lambda: self.now),
        ):
            self.board_task.run()
        snapshot = self.host.snapshot
        return snapshot.history[snapshot.plan.members[0].id], self.board_task.info


class TerminalDispatchTests(TerminalQueueFixture):
    def test_lost_scroll_confirmation_does_not_misroute_the_next_two_stations(self):
        self.live.update({WOOD: 9, STONE: 3})
        with self.home.edit() as state:
            state.set_rules([Rule(BOARD, None, building="workbench"), Rule(SALT, None)])

        # Identical workbench icons occupy the same screen position on different pages.
        second, mill = Machine(self, "workbench"), Machine(self, "mill")
        pages = ({1: self.worker}, {13: second, 14: mill})
        frames = [np.zeros((1080, 1920, 3), dtype=np.uint8) for _ in pages]
        frames[1][200:500, 200:500] = 255
        page = 0
        moves, clicks, recovered = [], [], []
        task = Mock()
        nav = BuildingNavigator(task)
        task.next_frame.side_effect = lambda: frames[page]
        task.box_of_screen.return_value = Box(0, 0, 1920, 1080)
        task.active_time.side_effect = lambda: self.now

        def loop(time_out, **kwargs):
            for _ in range(int(time_out * 5)):
                self.sleep(0.2)
                yield frames[page]

        def scroll(x, y, count, **kwargs):
            nonlocal page
            destination = int(count < 0)
            if page == destination:
                return
            page = destination
            moves.append(page)
            if moves == [1, 0]:
                raise WaitFailedException("Lost frame after scrolling to the first workbench")

        def cards(building, frame=None):
            return {
                (0, col): Box(241 + 347 * col, 254, 124, 112)
                for col, worker in enumerate(pages[page].values())
                if worker.building == building
            }

        def click(card, **kwargs):
            col = round((card.center()[0] - 303) / 347)
            clicks.append(tuple(pages[page].values())[col])

        recover = TerminalRunner._recover_list

        def track_recovery(runner):
            recover(runner)
            recovered.append(runner.page)
            task.scroll_relative.reset_mock()

        task.loop.side_effect = loop
        task.scroll_relative.side_effect = scroll
        task.ocr.side_effect = lambda *a, **kw: [
            Box(227 + 347 * col, 190, 60, 20, name=f"NO.{number}") for col, number in enumerate(pages[page])
        ]
        task.click_box.side_effect = click
        nav.cards = cards
        nav.close = close = Mock()
        nav.list_ready = lambda frame: len(clicks) == close.call_count
        nav.on_building = lambda frame, building: not nav.list_ready(frame) and clicks[-1].building == building
        nav.leave_list = Mock()
        with (
            patch("src.home.scheduler.BuildingNavigator", return_value=nav),
            patch("src.home.scheduler.ProductionPanel", side_effect=lambda *_: clicks[-1]),
            patch.object(TerminalRunner, "_recover_list", track_recovery),
        ):
            self.finish(self.round)
        self.assertEqual(recovered, [None])
        self.assertEqual(moves, [1, 0, 1])
        # After recovery go directly down to #13. The mill is already on the same page.
        task.scroll_relative.assert_called_once()
        self.assertLess(task.scroll_relative.call_args.args[2], 0)
        self.assertEqual(clicks, [second, mill])
        self.assertEqual(self.starts, [(BOARD, 3), (SALT, 1)])
        self.assertEqual([(s.instance, s.item) for s in self.home.read().slots], [("13", BOARD), ("14", SALT)])

    def test_max_minimum_spans_workbenches_and_only_successful_harvest_retires_due_work(self):
        self.live[WOOD] = 1800
        self.worker.older = 3
        rule = Rule(BOARD, None, 550)
        with self.home.edit() as state:
            state.set_rules([rule])
        self.finish(self.round)
        self.assertFalse(self.starts)
        self.assertEqual(self.home.read().results[rule.rule_id].status, "minimum")

        second = Machine(self, "workbench", free=1)
        self.finish(self.round)
        saved = self.home.read()
        self.assertEqual(self.starts, [(BOARD, 500), (BOARD, 100)])
        self.assertEqual(len({slot.instance for slot in saved.slots}), 2)
        self.assertEqual(saved.next_check, self.now + 300)
        self.assertEqual(self.live[WOOD], 0)

        second.finish()
        with (
            patch("src.home.harvest.claim_home", side_effect=TaskDisabledException),
            self.assertRaises(TaskDisabledException),
        ):
            self.finish(self.round)
        self.assertEqual(self.home.read().slots, saved.slots)
        self.assertEqual(self.live[BOARD], 0)
        self.finish(self.round)
        self.assertEqual(self.live[BOARD], 100)
        self.assertEqual(self.home.read().running, {BOARD: 500})
        self.worker.finish()
        self.finish(self.round)
        self.assertEqual(self.live[BOARD], 600)
        self.assertFalse(self.home.read().slots or self.home.read().pending)
        self.assertEqual((self.worker.receipts, second.receipts), (1, 1))
