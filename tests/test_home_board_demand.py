"""Read repeated order cards and match only the requested quantities."""

import unittest
from unittest.mock import Mock, patch

from src.home.orders.board import BoardScan, OrderBoard
from src.home.planner import Order

BOARD, BRICK = 350000, 351000
CARD = Order(BOARD, 70)


def _card(item, *, ready=False):
    card = Mock(ready=ready, tier=2)
    card.identify.return_value = item
    return card


class BoardQuantityTests(unittest.TestCase):
    def setUp(self):
        self.task = Mock()
        self.board = OrderBoard(self.task)
        self.read = self.enterContext(patch("src.home.orders.board.recognize"))

    def frames(self, *rows):
        self.board._read_count = Mock(side_effect=[len(row) for row in rows])
        self.row = Mock(side_effect=[(object(), row) for row in rows if row])
        self.board._row = self.row

    def test_repeated_cards_share_a_single_observation_and_preserve_zero(self):
        self.frames([_card(BOARD), _card(BOARD), _card(BRICK)])
        self.read.return_value = ["3/70", "3/70", "0/90"]
        scan = self.board.scan()
        self.assertEqual(scan.orders, [CARD, CARD, Order(BRICK, 90)])
        self.assertEqual(scan.counts, {BOARD: 3, BRICK: 0})
        self.assertEqual(self.read.call_count, 1)
        self.assertEqual(2 * CARD.quantity - scan.counts[BOARD], 137)

    def test_recheck_matches_exact_item_quantity_and_duplicate_count(self):
        row = [_card(BOARD), _card(BOARD), _card(BRICK)]
        self.frames(row, row)
        self.read.return_value = ["2/70", "2/90", "0/70"]
        self.assertEqual(self.board.scan(planned=[CARD, CARD], recheck=True), BoardScan([CARD], 0, {BOARD: 2}))
        self.task.click.assert_not_called()
