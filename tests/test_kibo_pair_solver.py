"""奇波好伙伴求解器单测（纯逻辑，不依赖 cv2 / ok 框架）。

uv run python -m unittest tests.test_kibo_pair_solver -v
"""

import unittest

from src.image.kibo_pair_solver import (
    best_move,
    connect_turns,
    find_moves,
    grid_bounds,
    outer_bounds,
    pairable_types,
    replay_check,
    type_counts,
)


def board(rows):
    """用字符画构造盘面：'.' 空、数字是图案编号。"""
    cells = {}
    for y, line in enumerate(rows):
        for x, char in enumerate(line):
            if char != ".":
                cells[(x, y)] = int(char)
    return cells


class ConnectTurnsTest(unittest.TestCase):
    def test_straight_line(self):
        cells = board(["11"])
        self.assertEqual(connect_turns(cells, (0, 0), (1, 0), outer_bounds(cells)), 0)

    def test_unknown_cards_are_not_endpoints(self):
        """两个未知格 label 都是 -1，不能因为「彼此相等」就被当成一对。

        未知牌只能留在盘上当障碍；让它当端点，`replay_check` 会把一份
        「按两张根本没认出来的牌去点」的计划判成合法。
        """
        cells = {(0, 0): -1, (1, 0): -1}
        self.assertIsNone(connect_turns(cells, (0, 0), (1, 0), (0, 0, 1, 0)))
        # 复核同样要拦住（返回首个失败下标，而不是 -1 = 通过）
        self.assertEqual(replay_check(cells, [((0, 0), (1, 0), 0)]), 0)

    def test_blocked_straight_without_outer_ring(self):
        cells = board(["121"])
        # 中间夹着别的牌，且不允许绕外圈 → 无解
        self.assertIsNone(connect_turns(cells, (0, 0), (2, 0), outer_bounds(cells, 0)))

    def test_blocked_straight_via_outer_ring(self):
        cells = board(["121"])
        # 允许绕外圈 → 绕过去要 2 折
        self.assertEqual(connect_turns(cells, (0, 0), (2, 0), outer_bounds(cells, 1)), 2)

    def test_single_turn(self):
        cells = board(
            [
                "1.",
                ".1",
            ]
        )
        self.assertEqual(connect_turns(cells, (0, 0), (1, 1), outer_bounds(cells)), 1)

    def test_two_turns(self):
        cells = board(
            [
                "...",
                "121",
            ]
        )
        # 上方空一排，可以「上去—横走—下来」，正好 2 折
        self.assertEqual(connect_turns(cells, (0, 1), (2, 1), grid_bounds(3, 2, 0)), 2)

    def test_enclosed_pair_is_unreachable(self):
        cells = board(
            [
                "2222",
                "2122",
                "2222",
                "2221",
            ]
        )
        # 两张 1 都被 2 围死，任何折数都连不通
        self.assertIsNone(connect_turns(cells, (1, 1), (3, 3), grid_bounds(4, 4, 0)))

    def test_same_cell_is_none(self):
        cells = board(["1"])
        self.assertIsNone(connect_turns(cells, (0, 0), (0, 0), outer_bounds(cells)))

    def test_different_label_is_none(self):
        cells = board(["12"])
        self.assertIsNone(connect_turns(cells, (0, 0), (1, 0), outer_bounds(cells)))

    def test_unknown_card_blocks_straight_line(self):
        """未知牌（label<0）是占格的真牌：挡路，但绕外圈仍可通。"""
        cells = {(0, 0): 1, (1, 0): -1, (2, 0): 1}
        self.assertIsNone(connect_turns(cells, (0, 0), (2, 0), outer_bounds(cells, 0)))
        self.assertEqual(connect_turns(cells, (0, 0), (2, 0), outer_bounds(cells, 1)), 2)


class MoveOrderTest(unittest.TestCase):
    def test_prefers_fewer_turns(self):
        cells = board(
            [
                "111",
                "222",
                "333",
            ]
        )
        moves = find_moves(cells)
        self.assertTrue(moves)
        self.assertEqual(moves[0][2], min(move[2] for move in moves))

    def test_unknown_label_never_pairs(self):
        cells = {(0, 0): -1, (2, 0): -1}
        self.assertEqual(pairable_types(cells), 0)
        self.assertEqual(find_moves(cells), [])

    def test_blocked_pair_is_skipped(self):
        cells = board(["11"])
        first = best_move(cells)
        self.assertIsNotNone(first)
        self.assertIsNone(best_move(cells, {(first[0], first[1]): 2}))

    def test_counts(self):
        cells = board(
            [
                "112",
                "1.2",
            ]
        )
        self.assertEqual(type_counts(cells), {1: 3, 2: 2})
        self.assertEqual(pairable_types(cells), 2)


if __name__ == "__main__":
    unittest.main()
