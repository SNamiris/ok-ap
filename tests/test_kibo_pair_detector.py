"""检测器回归测试：用真实截图锁住「网格钉在底板上」这套逻辑。

覆盖以下情况：
* 盘面满时 52 张要全认出来；
* 残局只剩 8 张时，格点不能靠牌去反推，否则步距被算成 2 倍、原点偏半格，
  中间那张牌永远进不了 cells，就永远点不到它；
* 盘外的白色计时条不能当成牌（会让计数 +1，并把纵向原点顶到半格上）。
"""

import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

import cv2
import numpy as np

from src.image.kibo_pair_detector import KiboPairDetector
from src.image.kibo_pair_solver import best_move
from tools.check_kibo_board import main as check_board
from tools.make_kibo_templates import snap_to_lattice

SAMPLES = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "kibo"


def load(name):
    frame = cv2.imdecode(np.fromfile(SAMPLES / name, np.uint8), cv2.IMREAD_COLOR)
    if frame is None:
        raise AssertionError(f"无法读取样本 {name}")
    return frame


class KiboDetectorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.detector = KiboPairDetector()

    def test_full_board(self):
        board = self.detector.read(load("kibo_full.jpg"))
        self.assertIsNotNone(board)
        self.assertEqual(board.count, 52)
        self.assertEqual((board.cols, board.rows), (10, 8))
        # 满盘时图案必须全部认得，出现 ? 就说明裁剪中心又偏了
        self.assertEqual([cell for cell, label in board.cells.items() if label < 0], [])

    def test_tail_board_keeps_grid(self):
        board = self.detector.read(load("kibo_tail.jpg"))
        self.assertIsNotNone(board)
        self.assertEqual(board.count, 8)
        self.assertEqual((board.cols, board.rows), (10, 8))
        self.assertIsNotNone(board.panel, "残局也必须靠底板拿格点")
        self.assertEqual([cell for cell, label in board.cells.items() if label < 0], [])
        # 8 张牌两两成对，4 对都得能被求解器连上
        move = best_move(board.cells, set(), board.bounds(1))
        self.assertIsNotNone(move)
        self.assertEqual(len(board.cells), 8)

    def test_tail_board_still_active(self):
        # 以前 is_active 要求 ≥10 张，残局会被当成「小游戏已结束」直接退出
        self.assertTrue(self.detector.is_active(load("kibo_tail.jpg")))

    def test_hovered_card_is_detected(self):
        """只剩 2 张、其中一张被鼠标悬停高亮（底色淡青）。

        旧判据是「三通道都高 + 通道差 < 32」，悬停那张通道差 48 → 被当成空格，
        于是盘上只读到 1 张、求解器给不出对子、直接停手收工。
        这就是「最后中间那张一直没点」。
        """
        frame = load("kibo_last2.jpg")
        board = self.detector.read(frame)
        self.assertIsNotNone(board)
        self.assertEqual(board.count, 2, "悬停那张牌必须算进来")
        self.assertEqual([cell for cell, label in board.cells.items() if label < 0], [])
        self.assertEqual(len(set(board.cells.values())), 1, "两张必须是同一图案")
        move = best_move(board.cells, set(), board.bounds(1))
        self.assertIsNotNone(move, "这两张牌必须能被连起来")

    def test_selected_card_stays_in_grid_and_hover_does_not_select(self):
        frame = load("kibo_last2.jpg")
        before = self.detector.read(frame)
        self.assertIsNone(before.selected)
        cell = (8, 2)
        x, y, w, h = before.boxes[cell]
        card = frame[y : y + h, x : x + w]
        # 日服实测选中牌底为青绿条纹，HSV 约 (75, 110, 202)；悬停是淡青色。
        card[card.min(axis=2) > 205] = (158, 202, 115)
        selected = self.detector.read(frame)
        self.assertEqual(selected.selected, cell)
        self.assertEqual(selected.cells, before.cells)
        self.assertEqual(self.detector.read(load("kibo_last2.jpg")).cells, before.cells)

    def test_reset_control_requires_timer_and_green_button(self):
        frame = load("kibo_full.jpg")
        for height in (720, 1080, 1440, 2160):
            resized = cv2.resize(frame, (height * 16 // 9, height))
            self.assertIsNotNone(self.detector.reset_button(resized))
        frame[120:180, 770:1150] = 0
        self.assertIsNone(self.detector.reset_button(frame))
        frame = load("kibo_full.jpg")
        frame[480:600, 1510:1640] = 0
        self.assertIsNone(self.detector.reset_button(frame))

    def test_panel_top_may_be_covered(self):
        """底板顶边被计时条吃掉时（三张样本的顶边 129/150/152 各不同），格点不能跟着下移。"""
        origins = {}
        for name in ("kibo_full.jpg", "kibo_tail.jpg", "kibo_last2.jpg"):
            board = self.detector.read(load(name))
            origins[name] = board.origin
        ys = [origin[1] for origin in origins.values()]
        self.assertLess(max(ys) - min(ys), 3.0, f"纵向首格漂了：{origins}")

    def test_no_board(self):
        frame = load("kibo_full.jpg").copy()
        frame[:] = (200, 200, 215)
        self.assertIsNone(self.detector.read(frame))
        self.assertFalse(self.detector.is_active(frame))

    def test_last_two_same_type_both_recognized(self):
        """4K 帧缩到 1920 后图标偏右 1~2px，旧裁剪会把左边那张判成 ?。

        线上原样（2026-12-11 00:18）：盘上只剩两张一模一样的牌、左右相邻，
        左边那张只拿到 0.50 分 → `?` → 排不出对 → 停手，一局白打。
        卡面图案并不居中，而 _detail 是高通滤波，偏 1px 分数就从 0.78 掉到 0.50；
        扫描（SWEEP_RADIUS）本来就该把这种「差一点点」的救回来。
        """
        frame = load("kibo_last2_4k.jpg")
        strict = KiboPairDetector(sweep=0).read(frame)
        self.assertEqual(strict.count, 2)
        # 关掉扫描时能复现那个 ?（分数贴着阈值）
        self.assertEqual([lab for lab in strict.cells.values() if lab < 0], [-1])

        board = KiboPairDetector(sweep=2).read(frame)
        self.assertEqual(board.count, 2)
        self.assertEqual([lab for lab in board.cells.values() if lab < 0], [])
        # 两张是同一个图案 —— 这正是「能连成一对」的前提
        self.assertEqual(len(set(board.cells.values())), 1)

    def test_grid_is_stable_after_erase(self):
        """擦掉一对牌后，(列,行) 编号必须保持不变 —— 复核和拉黑都依赖它。"""
        frame = load("kibo_tail.jpg")
        board = self.detector.read(frame)
        cell = sorted(board.cells)[0]
        x, y, w, h = board.boxes[cell]
        frame[y : y + h, x : x + w] = (120, 172, 202)  # 涂成底板色
        again = self.detector.read(frame)
        self.assertIsNotNone(again)
        self.assertNotIn(cell, again.cells)
        self.assertEqual(again.count, board.count - 1)
        # 其余牌的编号一个都不能变
        for other in board.cells:
            if other != cell:
                self.assertIn(other, again.cells)
                self.assertEqual(again.cells[other], board.cells[other])


class KiboTemplateToolTest(unittest.TestCase):
    def test_lattice_skips_gaps_and_discards_off_grid_prompt(self):
        cards = [440, 600, 680, 840] * 3
        origin, pitch, kept, dropped = snap_to_lattice([320, *cards], card_size=72)
        self.assertEqual((origin, pitch), (440, 80))
        self.assertEqual(kept, cards)
        self.assertEqual(dropped, [320])

    def test_board_check_handles_missing_empty_and_invalid_files(self):
        with TemporaryDirectory() as folder, redirect_stdout(StringIO()):
            path = Path(folder) / "截图.png"
            for data in (None, b"", b"invalid"):
                with self.subTest(data=data):
                    if data is not None:
                        path.write_bytes(data)
                    self.assertEqual(check_board(["check_kibo_board.py", str(path)]), 2)


if __name__ == "__main__":
    unittest.main()
