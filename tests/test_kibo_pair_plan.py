"""验证整局配对计划中的每一步在模拟消除后仍然连通。"""

import unittest
from pathlib import Path

import cv2
import numpy as np

from src.image.kibo_pair_detector import KiboPairDetector
from src.image.kibo_pair_solver import (
    grid_bounds,
    plan_all,
    replay_check,
)

SAMPLES = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "kibo"


def load_board(name):
    frame = cv2.imdecode(np.fromfile(SAMPLES / name, np.uint8), cv2.IMREAD_COLOR)
    if frame is None:
        raise AssertionError(f"无法读取样本 {name}")
    board = KiboPairDetector().read(frame)
    if board is None:
        raise AssertionError(f"{name} 没识别出盘面")
    return board


class PlanTest(unittest.TestCase):
    def test_full_board_one_pass(self):
        """满盘 52 张要能一次排成 26 对，且每一步都可连通。"""
        board = load_board("kibo_full.jpg")
        bounds = board.bounds(1)
        plan, left = plan_all(board.cells, bounds)
        self.assertEqual(len(plan), board.count // 2)
        self.assertEqual(left, {})
        self.assertEqual(replay_check(board.cells, plan, bounds), -1)

    def test_tail_board_one_pass(self):
        board = load_board("kibo_tail.jpg")
        bounds = board.bounds(1)
        plan, left = plan_all(board.cells, bounds)
        self.assertEqual(len(plan), 4)
        self.assertEqual(left, {})
        self.assertEqual(replay_check(board.cells, plan, bounds), -1)

    def test_blocked_pair_is_skipped(self):
        """拉黑一对后不能再排进计划，但其余照旧。"""
        board = load_board("kibo_tail.jpg")
        bounds = board.bounds(1)
        first, second, _ = plan_all(board.cells, bounds)[0][0]
        plan, _ = plan_all(board.cells, bounds, blocked={(first, second)})
        self.assertNotIn((first, second), [(a, b) for a, b, _ in plan])
        # 8 张 = 4 对，拉黑 1 对之后必须真的把剩下 3 对排出来。
        # 只写 assertLessEqual 是空断言：plan_all 一旦坏了返回空计划也能过。
        self.assertEqual(len(plan), 3)
        self.assertEqual(replay_check(board.cells, plan, bounds), -1)

    def test_partial_plan_when_stranded(self):
        """落单的牌排不进计划：要如实交出来，不能假装整局能清完。"""
        # 单行棋盘，绕不过去：两张 1 被两张 2 隔开，2 消掉后又落单一张
        cells = {(0, 0): 1, (1, 0): 2, (2, 0): 2, (3, 0): 2, (4, 0): 1}
        bounds = grid_bounds(5, 1, 0)
        plan, left = plan_all(cells, bounds)
        self.assertEqual(len(plan), 1)
        self.assertEqual(set(left), {(0, 0), (3, 0), (4, 0)})

    def test_replay_check_catches_bad_order(self):
        """顺序错了（先点被挡住的那对）要被检出来。"""
        cells = {(0, 0): 1, (1, 0): 2, (2, 0): 1, (3, 0): 2}
        bounds = grid_bounds(4, 1, 0)
        self.assertEqual(replay_check(cells, [((0, 0), (2, 0), 2)], bounds), 0)
        self.assertEqual(replay_check(cells, [], bounds), -1)

        # 同一盘面换个顺序：先消掉中间的墙，剩下两张就通了
        cells = {(0, 0): 1, (1, 0): 2, (2, 0): 2, (3, 0): 1}
        good = [((1, 0), (2, 0), 0), ((0, 0), (3, 0), 0)]
        self.assertEqual(replay_check(cells, good, bounds), -1)

    def test_unknown_card_blocks_path(self):
        """未知牌（label<0）不参与配对，但必须继续挡路。

        回归：plan_all/replay_check 曾把未知牌从盘面里滤掉，它就「消失」成
        空格，0 折路径直接从它身上穿过去 —— 游戏里那对点不掉，复核报
        「N 对没消」（2026-12-09 实测日志 (2,2)↔(2,6)·0折 穿过 (2,3) 未知牌）。
        """
        cells = {(0, 0): 1, (1, 0): -1, (2, 0): 1}
        bounds = grid_bounds(3, 1, 0)  # 不许绕外圈，直线是唯一通路
        plan, left = plan_all(cells, bounds)
        self.assertEqual(plan, [])  # 不能穿过去 → 排不出对
        self.assertEqual(set(left), {(0, 0), (1, 0), (2, 0)})
        # 就算硬把这对塞进计划，复核也必须检出来
        self.assertEqual(replay_check(cells, [((0, 0), (2, 0), 0)], bounds), 0)

    def test_unknown_card_only_blocks_its_own_cell(self):
        """未知牌只挡自己那格：绕外圈仍要能排进计划，别矫枉过正。"""
        cells = {(0, 0): 1, (1, 0): -1, (2, 0): 1}
        bounds = grid_bounds(3, 1, 1)  # 允许绕外圈一行
        plan, left = plan_all(cells, bounds)
        self.assertEqual(len(plan), 1)
        first, second, turns = plan[0]
        self.assertEqual({first, second}, {(0, 0), (2, 0)})
        self.assertEqual(turns, 2)  # 上去—横走—下来，正好 2 折
        self.assertEqual(set(left), {(1, 0)})  # 未知牌还在盘上
        self.assertEqual(replay_check(cells, plan, bounds), -1)


if __name__ == "__main__":
    unittest.main()
