"""对一张「奇波好伙伴」截图跑一遍检测，打印未知格与每类张数。

`tests.test_kibo_pair_detector` 只跑 `tests/fixtures/kibo/` 里的固定样本，
用来防止检测器退化；它**不读你新截的图**，也不检查每类张数是否为偶数。
换分辨率、加新图案之后，必须用这个脚本验新截图：

    uv run python tools/check_kibo_board.py <截图.png>

输出：牌数、未知格（坐标与分数）、每类张数。
退出码：0 通过；1 有未知格或某类张数为奇数；2 图读不到/没找到底板。
"""

import sys
from collections import Counter
from pathlib import Path

import cv2
import numpy as np

# 直接 `python tools/xxx.py` 跑时 sys.path[0] 是 tools/，得把项目根补上
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.image.kibo_pair_detector import KiboPairDetector  # noqa: E402


def imread(path):
    """读图：cv2.imread 遇到中文路径会失败，走 imdecode。"""
    try:
        data = np.fromfile(path, dtype=np.uint8)
        return cv2.imdecode(data, cv2.IMREAD_COLOR) if data.size else None
    except (OSError, cv2.error):
        return None


def main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 2
    path = Path(argv[1])
    frame = imread(path)
    if frame is None:
        print(f"读不到图片：{path}")
        return 2
    board = KiboPairDetector().read(frame)
    if board is None:
        print(f"没找到底板：{path}（这张图不是奇波盘面，或界面/分辨率不对）")
        return 2

    unknown = {cell: board.scores.get(cell, 0.0) for cell, label in board.cells.items() if label < 0}
    counts = Counter(label for label in board.cells.values() if label >= 0)
    odd = {label: count for label, count in counts.items() if count % 2}

    print(path)
    print(f"  盘面 {board.count} 张（{board.cols}x{board.rows}）")
    print(f"  未知 {len(unknown)} 张" + (f"：{unknown}" if unknown else ""))
    print("  每类张数：" + " ".join(f"{label}:{count}" for label, count in sorted(counts.items())))
    if unknown:
        print("  结果：有未知格 —— 模板缺这一类，或这张图被遮挡/糊了")
        return 1
    if odd:
        print(f"  结果：张数为奇数的类 {odd} —— 牌是成对出现的，多半认错了一张")
        return 1
    print("  结果：无未知格，每类张数全为偶数")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
