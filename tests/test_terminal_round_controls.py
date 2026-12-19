"""Observe real start confirmation, freezes and material debits through a single-account plan."""

from unittest.mock import Mock, patch

from src.data.home_buildings import HomeBuilding
from src.home.production import QUEUE_CAPACITY, ProductionPanel
from src.home.reading import HomeReadError
from src.home.terminal import Rule
from src.home.workshop import Running
from tests.test_terminal_dispatch import BOARD, CHARCOAL, SALT, STONE, WOOD, TerminalQueueFixture, order


class TerminalRoundControls(TerminalQueueFixture):
    def setUp(self):
        super().setUp()
        self.buildings("mill")
        self.live.update({WOOD: 9, STONE: 3})

    def preview_boards(self, *, lost_clicks=0, total=None):
        """Keep the preview visible until a click reaches the game, then read slot totals."""
        worker = self.worker
        submit = worker.enqueue
        self.receipts = []
        self.totals = Mock(return_value=total)

        def enqueue(batch, before_start):
            free = worker.free_slots()
            worker.idle_slot = QUEUE_CAPACITY - free
            task = Mock()
            task.active_time.side_effect = lambda: self.now
            task.sleep.side_effect = self.sleep
            task.loop.side_effect = lambda *a, **kw: iter(range(80))
            task.verify_home_session.side_effect = self.host.verify_home_session

            def click(*position):
                intent = self.home.read().starting
                assert intent is not None
                self.receipts.append(intent.id)
                if len(self.receipts) > lost_clicks:
                    submit(batch, lambda *_: None)

            task.click.side_effect = click
            panel = ProductionPanel(Mock(task=task), worker.building)
            panel.on_building = Mock(return_value=True)
            panel.on_recipe = Mock(return_value=True)
            panel._quantity = Mock(return_value=batch.quantity)
            panel.has_red_ingredient_count = Mock(return_value=False)
            panel.count_idle_slots = Mock(side_effect=lambda _: worker.free_slots())
            panel.slot_quantity = self.totals
            with patch("src.home.production.read_batch_duration", return_value=batch.seconds):
                result = panel.start_batch(batch.recipe, batch.quantity, expected_free=free, before_start=before_start)
            return Running(batch, result.slot, result.started)

        worker.enqueue = enqueue

    def test_lost_inputs_and_delayed_slot_readings_charge_one_batch(self):
        self.preview_boards(lost_clicks=2)
        self.totals.side_effect = [None, None, 3]
        self.finish(order(BOARD, 3), self.round, self.member)
        saved = self.home.read()
        self.assertEqual(self.receipts, [saved.slots[0].id] * 3)
        self.assertEqual(self.totals.call_count, 3)
        self.assertEqual(self.starts, [(BOARD, 3)])
        self.assertEqual(self.live[WOOD], 0)
        self.assertEqual(saved.running, {BOARD: 3})
        self.assertFalse(saved.has_frozen or saved.starting)
        self.child.run.assert_called_once()

    def test_mismatched_slot_freezes_the_original_product_but_allows_other_work(self):
        self.preview_boards(total=4)
        history = self.finish(order(BOARD, 3), order(SALT), self.round, self.member)
        self.assertGreater(self.totals.call_count, 1)
        self.assertEqual(self.starts, [(BOARD, 3), (SALT, 1)])
        self.child.run.assert_called_once()
        saved = self.home.read()
        self.assertFalse(saved.starting or saved.uncertain)
        self.assertTrue(saved.is_frozen(BOARD))
        self.assertEqual(saved.running, {SALT: 1})
        self.assertEqual(saved.frozen[0].inputs, ((WOOD, 3),))
        self.assertEqual(saved.frozen[0].allocations, {saved.requests[0].id: 3})
        self.assertEqual(history[self.round.id].result, "pending")
        self.assertTrue(saved.handoff_blocked)

        self.sleep(60)
        self.live.update({WOOD: 12, STONE: 3})
        with self.home.edit() as state:
            state.set_rules([Rule(BOARD, None), Rule(BOARD, 20), Rule(SALT, None)])
        self.finish(self.round, self.member)
        current = self.home.read()
        self.assertEqual(current.frozen, saved.frozen)
        self.assertEqual(current.stock[BOARD], 3)
        self.assertEqual(current.requests[0].done, 0)
        self.assertEqual([current.results[r.rule_id].status for r in current.rules], ["review", "review", "queued"])
        self.assertEqual(self.starts, [(BOARD, 3), (SALT, 1), (SALT, 1)])
        self.assertEqual(self.child.run.call_count, 2)
        self.assertEqual(len(self.receipts), 1)

    def test_unreadable_workbench_does_not_retry_or_hide_verified_mill_stock(self):
        with self.home.edit() as state:
            state.prepare_inventory = False

        def read_panel(panel, recipe, keys):
            if WOOD in keys:
                raise HomeReadError("workbench preview timed out")
            return self.read(keys)

        self.panel_counts.side_effect = read_panel
        self.finish(order(BOARD), order(SALT), self.round, production=False)
        self.bag_scan.assert_not_called()
        self.assertCountEqual([c.args[2] for c in self.panel_counts.call_args_list], [{WOOD}, {STONE}])
        self.assertEqual(self.starts, [(SALT, 1)])
        saved = self.home.read()
        board = next(req for req in saved.pending if req.item == BOARD)
        self.assertEqual(saved.results[board.id].status, "unknown")

    def test_panel_only_rechecks_shared_wood_after_a_new_recipe_makes_it_visible(self):
        furnace = self.buildings("furnace")[HomeBuilding.FURNACE]
        self.live[WOOD] = 12
        with self.home.edit() as state:
            state.prepare_inventory = False

        # The optional ingredient isn't readable on the charcoal panel. Salt can still start.
        self.finish(order(CHARCOAL, 3), order(SALT), self.round, production=False)
        self.panel_counts.assert_called_once()
        self.assertEqual(self.starts, [(SALT, 1)])
        saved = self.home.read()
        charcoal = next(req for req in saved.pending if req.item == CHARCOAL)
        self.assertEqual(saved.results[charcoal.id].status, "unknown")

        # The board recipe exposes the stack. Re-read it after the uncertain charcoal click.
        furnace.fail_after_start = True
        seen = []

        def panel_counts(panel, recipe, keys):
            if WOOD in keys:
                seen.append(self.live[WOOD])
            return self.read(keys)

        self.panel_counts.side_effect = panel_counts
        self.finish(order(BOARD, 3), self.round, self.member, production=False)
        self.assertEqual(self.starts, [(SALT, 1), (CHARCOAL, 3), (BOARD, 3)])
        self.assertEqual(seen, [12, 9])
        self.assertEqual(self.live[WOOD], 0)
        self.assertTrue(self.home.read().is_frozen(CHARCOAL))
        self.assertEqual(self.home.read().running, {SALT: 1, BOARD: 3})
        self.child.run.assert_called_once()
        self.claim.assert_not_called()
        self.bag_scan.assert_not_called()
