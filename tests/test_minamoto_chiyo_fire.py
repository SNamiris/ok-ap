import unittest
from pathlib import Path

import cv2
import numpy as np

from src.image.minamoto_chiyo_fire import _SLOT_OFFSETS, _match_slot_arc, read_minamoto_chiyo_fire

FIXTURES = Path(__file__).parent / "fixtures" / "minamoto_chiyo_fire"
COMBAT_FIXTURES = Path(__file__).parent / "fixtures" / "combat"
KIBO_FIXTURES = Path(__file__).parent / "fixtures" / "kibo"

# 实机裁图来自 2560x1440 游戏客户区的 [980:1240, 1430:1650]，按 0/1/2/3/4/5/6 层纵向拼接。
_REAL_COUNTS = (0, 1, 2, 3, 4, 5, 6)
_PATCH_X = 1430
_PATCH_Y = 980


def _load_real_fire_frames() -> list[tuple[int, np.ndarray]]:
    sheet = cv2.imread(str(FIXTURES / "fire_states.png"))
    assert sheet is not None
    patches = np.vsplit(sheet, len(_REAL_COUNTS))
    frames: list[tuple[int, np.ndarray]] = []
    for count, patch in zip(_REAL_COUNTS, patches, strict=True):
        frame = np.zeros((1440, 2560, 3), dtype=np.uint8)
        h, w = patch.shape[:2]
        frame[_PATCH_Y : _PATCH_Y + h, _PATCH_X : _PATCH_X + w] = patch
        frames.append((count, frame))
    return frames


def _load_real_slot_crops() -> tuple[np.ndarray, np.ndarray]:
    """从实机样本提取单个空槽（0 层顶部）与单个充能槽（6 层顶部）用于纯边界测试。"""
    sheet = cv2.imread(str(FIXTURES / "fire_states.png"))
    assert sheet is not None
    patches = np.vsplit(sheet, len(_REAL_COUNTS))
    # 0 层第 0 槽中心在 2560x1440 裁图内约 (126, 49)，6 层第 0 槽中心约 (138, 52)。
    empty_patch = cv2.resize(patches[0][30:70, 106:146], (30, 30), interpolation=cv2.INTER_AREA)
    filled_patch = cv2.resize(patches[6][32:72, 118:158], (30, 30), interpolation=cv2.INTER_AREA)
    return empty_patch, filled_patch


def _paste_synthetic_arc(
    states: tuple[bool, ...],
    *,
    anchor_x: int = 1170,
    anchor_y: int = 775,
    empty_crop: np.ndarray,
    filled_crop: np.ndarray,
) -> np.ndarray:
    frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
    for (ox, oy), is_filled in zip(_SLOT_OFFSETS, states, strict=True):
        crop = filled_crop if is_filled else empty_crop
        cx = anchor_x + ox
        cy = anchor_y + oy
        # 用逐像素最大值合成，避免方形裁片边缘的暗背景覆盖相邻槽位亮边。
        dst = frame[cy - 15 : cy + 15, cx - 15 : cx + 15]
        frame[cy - 15 : cy + 15, cx - 15 : cx + 15] = np.maximum(dst, crop)
    return frame


class TestMinamotoChiyoFireRealSamples(unittest.TestCase):
    """基于实机客户区裁图的回归测试（覆盖 0～6 全部层数）。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.real_frames = _load_real_fire_frames()

    def test_reads_all_captured_stacks_across_resolutions_and_bgra(self) -> None:
        sizes = ((1280, 720), (1600, 900), (1920, 1080), (2560, 1440))
        for expected, base_frame in self.real_frames:
            for size in sizes:
                with self.subTest(expected=expected, size=size, channels=3):
                    sample = base_frame if size == (2560, 1440) else cv2.resize(base_frame, size)
                    result = read_minamoto_chiyo_fire(sample)
                    self.assertIs(type(result), int)
                    self.assertEqual(result, expected)
                with self.subTest(expected=expected, size=size, channels=4):
                    sample_bgra = cv2.cvtColor(
                        base_frame if size == (2560, 1440) else cv2.resize(base_frame, size),
                        cv2.COLOR_BGR2BGRA,
                    )
                    result = read_minamoto_chiyo_fire(sample_bgra)
                    self.assertIs(type(result), int)
                    self.assertEqual(result, expected)

    def test_distinguishes_zero_from_six_and_missing_hud(self) -> None:
        by_count = dict(self.real_frames)
        self.assertEqual(read_minamoto_chiyo_fire(by_count[0]), 0)
        self.assertEqual(read_minamoto_chiyo_fire(by_count[6]), 6)
        self.assertIsNone(read_minamoto_chiyo_fire(np.zeros((1080, 1920, 3), dtype=np.uint8)))
        self.assertIsNone(read_minamoto_chiyo_fire(np.zeros((1440, 2560, 3), dtype=np.uint8)))

    def test_rejects_xiaoyu_pink_slash_and_purple_combat_vfx(self) -> None:
        xiaoyu_patch = cv2.imread(str(FIXTURES / "xiaoyu_slash_negative.png"))
        assert xiaoyu_patch is not None
        xiaoyu_frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        xiaoyu_frame[620:960, 1080:1340] = xiaoyu_patch
        self.assertIsNone(read_minamoto_chiyo_fire(xiaoyu_frame))

        purple_patch = cv2.imread(str(FIXTURES / "purple_vfx_negative.png"))
        assert purple_patch is not None
        purple_frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        purple_frame[640:980, 1000:1340] = purple_patch
        self.assertIsNone(read_minamoto_chiyo_fire(purple_frame))

    def test_rejects_other_combat_and_non_chiyo_fixtures(self) -> None:
        for path in (
            COMBAT_FIXTURES / "fan_states.png",
            COMBAT_FIXTURES / "xiaoyu_attacks.webp",
            COMBAT_FIXTURES / "element_marks.png",
            KIBO_FIXTURES / "combat_glow.webp",
            KIBO_FIXTURES / "xiaoyu_after_combat.webp",
        ):
            with self.subTest(path=path.name):
                image = cv2.imread(str(path))
                if image is None or min(image.shape[:2]) < 90:
                    continue
                self.assertIsNone(read_minamoto_chiyo_fire(image))

    def test_occluded_single_slot_returns_none_not_zero(self) -> None:
        by_count = dict(self.real_frames)
        # 遮挡 0 层帧中的一个槽位后，不得误报为 0。
        occluded_zero = by_count[0].copy()
        occluded_zero[1055:1110, 1525:1580] = 0
        self.assertIsNone(read_minamoto_chiyo_fire(occluded_zero))

        # 遮挡 6 层帧底部槽位后，不得误报为 5 或 6。
        occluded_six = by_count[6].copy()
        occluded_six[1155:1215, 1490:1550] = 0
        self.assertIsNone(read_minamoto_chiyo_fire(occluded_six))

    def test_does_not_mutate_input_and_is_stateless_and_repeatable(self) -> None:
        by_count = dict(self.real_frames)
        frame_0 = by_count[0].copy()
        frame_6 = by_count[6].copy()
        snap_0 = frame_0.copy()
        snap_6 = frame_6.copy()

        self.assertEqual(read_minamoto_chiyo_fire(frame_6), 6)
        self.assertEqual(read_minamoto_chiyo_fire(frame_0), 0)
        self.assertIsNone(read_minamoto_chiyo_fire(np.zeros((1080, 1920, 3), dtype=np.uint8)))
        self.assertEqual(read_minamoto_chiyo_fire(frame_0), 0)
        self.assertEqual(read_minamoto_chiyo_fire(frame_6), 6)

        np.testing.assert_array_equal(frame_0, snap_0)
        np.testing.assert_array_equal(frame_6, snap_6)


class TestMinamotoChiyoFireBoundaries(unittest.TestCase):
    """算法边界测试（异常输入、非连续前缀、模糊槽位、弧形平移与多弧分歧）。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.empty_crop, cls.filled_crop = _load_real_slot_crops()

    def test_invalid_inputs_return_none(self) -> None:
        invalid_frames = (
            np.empty((0, 0, 3), dtype=np.uint8),
            np.zeros((80, 80, 3), dtype=np.uint8),
            np.zeros((1080, 1920), dtype=np.uint8),
            np.zeros((1080, 1920, 1), dtype=np.uint8),
            np.zeros((1080, 1920, 2), dtype=np.uint8),
            np.zeros((1080, 1920, 3), dtype=np.float32),
            np.zeros((1080, 1920, 3), dtype=np.uint16),
        )
        for frame in invalid_frames:
            with self.subTest(shape=frame.shape, dtype=frame.dtype):
                self.assertIsNone(read_minamoto_chiyo_fire(frame))

    def test_rejects_non_prefix_slot_sequence(self) -> None:
        # 过渡/异常状态：充能槽未形成自上而下的连续前缀。
        for pattern in (
            (False, True, False, False, False, False),
            (True, False, True, False, False, False),
            (False, False, False, False, False, True),
        ):
            with self.subTest(pattern=pattern):
                frame = _paste_synthetic_arc(
                    pattern,
                    empty_crop=self.empty_crop,
                    filled_crop=self.filled_crop,
                )
                self.assertIsNone(read_minamoto_chiyo_fire(frame))

    def test_rejects_conflicting_candidates_on_same_slot(self) -> None:
        # 模拟同一槽位附近同时命中充能候选与空槽候选，必须判定为模糊并返回 None。
        base = [(170 + ox, 135 + oy) for ox, oy in _SLOT_OFFSETS]
        filled = base[:2]
        empty = [base[1][0] + 3, base[1][1]], *base[2:]
        empty_pts = [(int(pt[0]), int(pt[1])) for pt in empty]
        self.assertIsNone(_match_slot_arc(filled, empty_pts))

    def test_synthetic_position_shift(self) -> None:
        # 验证 ROI 内不同位置平移下仍可正确识别。
        for anchor_x, anchor_y in ((1140, 750), (1170, 775), (1210, 800)):
            with self.subTest(anchor=(anchor_x, anchor_y)):
                frame = _paste_synthetic_arc(
                    (True, True, True, True, False, False),
                    anchor_x=anchor_x,
                    anchor_y=anchor_y,
                    empty_crop=self.empty_crop,
                    filled_crop=self.filled_crop,
                )
                self.assertEqual(read_minamoto_chiyo_fire(frame), 4)

    def test_handles_disagreeing_duplicate_arcs(self) -> None:
        frame = _paste_synthetic_arc(
            (True, True, False, False, False, False),
            anchor_x=1120,
            anchor_y=760,
            empty_crop=self.empty_crop,
            filled_crop=self.filled_crop,
        )
        second = _paste_synthetic_arc(
            (True, True, True, True, True, False),
            anchor_x=1240,
            anchor_y=760,
            empty_crop=self.empty_crop,
            filled_crop=self.filled_crop,
        )
        combined = np.maximum(frame, second)
        self.assertIsNone(read_minamoto_chiyo_fire(combined))


if __name__ == "__main__":
    unittest.main()
