"""奇波好伙伴（连连看）视觉观测：定位牌阵 + 图案分类。

设计要点
--------
* **网格钉在底板（木色面板）上，不钉在牌上**。底板位置固定、轮廓极大、
  颜色鲜明；格距与首格位置用实测比例从底板尺寸推出来。
  这样即使盘面只剩 1 张牌、或者盘外有别的白色 UI（计时条、气泡），
  格点也不会漂：第一次去按「牌的包围盒」拟合时，牌越少越容易把步距算成
  2 倍、把原点算到半格上，结果就是「中间那张牌永远进不了 cells」。
* **格位编号绝对且稳定**：(列, 行) 只在底板坐标系里算，跨帧不变，
  任务层可核实消除和重排。
* **图案用模板匹配**：`assets/kibo_pair/type_XX.png` 是对比度拉高后的灰度小图。
  同一图案可能被拆成两张模板（截图噪点导致），载入时按模板间相似度合并，
  否则同一图案会拿到两个不同的 label，永远配不上对。
* **不给输入**：本模块只读画面，点击由任务层负责。
"""

from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from typing import TypedDict

import cv2
import numpy as np
from PIL import Image

from src.image.team_portraits import valid_frame

ASSETS = Path(__file__).resolve().parents[2] / "assets" / "kibo_pair"

# 模板统一边长；与 tools/make_kibo_templates.py 保持一致
TEMPLATE_SIZE = 48
# 模板是在 1920 宽的参考帧上裁出来的，而采集分辨率可能是 2560x1440 / 3840x2160。
# 格距、图标边长都按比例放大本身没错，但裁剪面里那圈固定 2px 的留白（见 SEARCH）
# 不会跟着放大，缩到 52x52 之后图标相对模板就偏大了。
# 实测同一帧、同一份模板：4K 原生只认出 9/18（分数 0.55~0.66，正好骑在阈值上），
# 缩到 1920 宽后 18/18 全对（0.72~0.85）。所以入口统一缩到参考宽度，
# 让分类器看到的始终是模板制作时的比例 —— 这是「高分辨率下认不全」的根因。
REFERENCE_WIDTH = 1920
# 已经接近参考宽度就不再重采样，免得本来就是 1920 宽的帧白糊一次
REFERENCE_TOLERANCE = 8
# 图标裁剪边长 / 格距：模板与运行时共用同一比例（44 / 78.5）
ICON_RATIO = 0.56
# 匹配时允许的平移像素（裁剪面比模板大 2*SEARCH）
# 2 足够吸收不同关卡间 1~2px 的格点漂移，再大就削弱相似图案的区分度
SEARCH = 2
# 认不准时在格心附近再扫几像素取最高分（0 = 不扫）。
# 卡面图案并不严格居中：4K 帧缩到 1920 后实测偏右 1~2px，而 _detail 是高通滤波，
# 偏 1px 分数就从 0.78 掉到 0.50——正好骑在 0.55 阈值下，于是同一局里那张牌
# 永远判成「认不出」（表现为「剩两张一模一样的牌，却有一张打不出去」）。
# 只在中心分数不够高时才扫，满盘时每格仍是一次匹配，不拖慢。
SWEEP_RADIUS = 2
# 中心分数低于「阈值 + 该值」才启动扫描
SWEEP_TRIGGER = 0.12
# 扫出来的分数要比中心高这么多才采信，避免为了凑分扫出一个错标签
SWEEP_GAIN = 0.06
# 每帧最多给多少格做扫描：消除动画期间整盘都可能认不出，
# 52 格全扫最贵要 0.8s，不如把这预算花在「只差一点点」的那几张上
SWEEP_BUDGET = 12
# 卡片边长 / 格距
CARD_RATIO = 0.90
# 格内「亮而淡」像素占比达到此值即认为有牌
# （实测有牌 0.76~0.88，空格最亮也只有 0.07，中间没有模糊地带）
OCCUPY_RATIO = 0.35
# 卡片判据用 HSV：亮度高、饱和度低。
# 不能用「通道差 < 32」——鼠标停在牌上时游戏会把牌底换成淡青色
# (BGR≈227,252,204，通道差 48)，旧判据直接把这格看成空格，
# 于是「鼠标挡住的那张牌」永远读不出来。
CARD_V_MIN = 195
CARD_S_MAX = 70

# 底板上的网格比例（1920x1079 实测，多个级别的盘面一致）
# 首列中心 x = 底板左边 + PANEL_X0 * 底板宽；格距 = PANEL_DX * 底板宽（正方形格）
# 首行中心 y 不用底板顶边算 —— 顶部的计时条会把底板顶边吃掉，
# 实测同一副盘面顶边能在 129~152 之间跳 23px，按顶边推会把整列格点整体下移 12px。
# 底边则稳定（三张截图都是 942），所以用「底边 - 8.69 格距」反推首行。
PANEL_X0 = 0.1226
PANEL_DX = 0.0838667
PANEL_BOTTOM = 8.69
DEFAULT_COLS = 10
DEFAULT_ROWS = 8


def _detail(gray):
    """去掉低频亮度（底板反光、镜头亮度），只留图案轮廓，抗光照变化。"""
    gray = gray.astype(np.float32)
    return np.clip(gray - cv2.GaussianBlur(gray, (0, 0), 2), -40, 40)


def _cluster_axis(values, gap):
    """一维聚类：相邻差值小于 gap 归为同一列/行。"""
    groups = []
    for value in sorted(values):
        if groups and value - groups[-1][-1] < gap:
            groups[-1].append(value)
        else:
            groups.append([value])
    return [sum(group) / len(group) for group in groups]


def _fit_axis(centers, size):
    """从牌心坐标拟合等距格点，返回 (相位, 步距) 或 None。

    只在一维上找「最小相邻间距」当步距、再用两端校准，
    相位取所有中心的残差中位数 —— 这样即使最外侧那列刚好是空的，
    或者盘外有个白块（例如计时条）混进来，也不会把原点推翻半格。
    """
    clusters = _cluster_axis(centers, gap=0.5 * size)
    if len(clusters) < 2:
        return None
    diffs = [b - a for a, b in pairwise(clusters)]
    single = [d for d in diffs if 0.6 * size <= d <= 1.6 * size]
    if not single:
        return None
    pitch = sorted(single)[0]
    span = round((clusters[-1] - clusters[0]) / pitch)
    if span > 0:
        pitch = (clusters[-1] - clusters[0]) / span
    residuals = [v - round(v / pitch) * pitch for v in clusters]
    phase = sorted(residuals)[len(residuals) // 2]
    return phase, pitch


@dataclass
class KiboBoard:
    """一次观测的盘面。坐标全部是帧内像素。"""

    cells: dict = field(default_factory=dict)  # {(col,row): label}
    boxes: dict = field(default_factory=dict)  # {(col,row): (x,y,w,h)}
    scores: dict = field(default_factory=dict)  # {(col,row): 相似度}
    selected: tuple[int, int] | None = None
    cols: int = 0
    rows: int = 0
    col0: int = 0  # 坐标系最左列的格点号（按牌拟合时可能不是 0）
    row0: int = 0
    origin: tuple = (0.0, 0.0)  # 首格中心
    pitch: tuple = (0.0, 0.0)
    size: tuple = (0, 0)  # 帧尺寸，用于比例换算
    panel: tuple[float, ...] | None = None  # 底板包围盒 (x,y,w,h)，按牌拟合时为 None

    @property
    def count(self):
        return len(self.cells)

    def bounds(self, padding=1):
        """求解器用的外边界，含棋盘外一圈（padding>0 时允许绕外圈）。

        有底板时按底板网格尺寸算；没有底板、按牌拟合时**必须用实际牌的范围**：
        兜底模式的格点号是绝对格点（见 `_fallback_board` 不再把最小行列挪到 0），
        用 `(0, 0, cols-1, rows-1)` 会把起始号不是 0 的格子判成盘外。
        """
        if not self.cells:
            return (0, 0, 0, 0)
        if self.panel is not None:
            return (-padding, -padding, self.cols - 1 + padding, self.rows - 1 + padding)
        cols = [col for col, _ in self.cells]
        rows = [row for _, row in self.cells]
        return (
            min(cols) - padding,
            min(rows) - padding,
            max(cols) + padding,
            max(rows) + padding,
        )


class _TemplateGroup(TypedDict):
    names: list[str]
    samples: list[np.ndarray]
    template: np.ndarray


class KiboPairDetector:
    def __init__(
        self,
        threshold=0.55,
        margin=0.04,
        merge=0.30,
        min_cards=6,
        cols=DEFAULT_COLS,
        rows=DEFAULT_ROWS,
        sweep=SWEEP_RADIUS,
    ):
        self.threshold = threshold
        self.margin = margin
        self.merge = merge
        self.min_cards = min_cards  # 只在「看不到底板、退回按牌拟合」时用作门槛
        self.cols = cols
        self.rows = rows
        self.sweep = max(0, int(sweep))
        self._sweep_left = 0  # 本帧还剩几次扫描额度，read() 开头重置
        self.templates = []  # [(label, np.ndarray)]
        self.groups = []  # 合并后的分组，便于日志排查
        self._last_icons: dict[tuple[int, int], tuple[bytes, int, float]] = {}
        self._load_templates()

    # ── 模板 ────────────────────────────────────────────────

    def _load_templates(self):
        raw = []
        for path in sorted(ASSETS.glob("type_*.png")):
            # Pillow 支持中文安装路径，也不会把灰度 PNG 携带的 RGB 色彩配置传给 libpng。
            with Image.open(path) as image:
                gray = np.asarray(image.convert("L"))
            if gray.shape[:2] != (TEMPLATE_SIZE, TEMPLATE_SIZE):
                gray = cv2.resize(gray, (TEMPLATE_SIZE, TEMPLATE_SIZE), interpolation=cv2.INTER_LANCZOS4)
            raw.append((path.stem, _detail(gray)))
        if not raw:
            raise FileNotFoundError(f"缺少奇波好伙伴图案模板：{ASSETS}")
        self._merge_templates(raw)

    def _merge_templates(self, raw):
        """把同一图案的重复模板并成一组：模板之间相似度超阈值即同类。

        分组只决定 label；打分仍然用组内每一张原始模板取最大，
        均值模板会把像素风的细节糊掉，反而拉低分数。
        """
        groups: list[_TemplateGroup] = []
        for name, detail in raw:
            target = None
            for group in groups:
                score = float(cv2.matchTemplate(detail, group["template"], cv2.TM_CCOEFF_NORMED).max())
                if score >= self.merge:
                    target = group
                    break
            if target is None:
                groups.append({"names": [name], "samples": [detail], "template": detail})
            else:
                target["names"].append(name)
                target["samples"].append(detail)
                target["template"] = np.mean(target["samples"], axis=0).astype(np.float32)

        self.templates = []
        for index, group in enumerate(groups):
            for detail in group["samples"]:
                self.templates.append((index, detail))
        self.groups = [list(group["names"]) for group in groups]

    # ── 对外接口 ────────────────────────────────────────────

    @staticmethod
    def reset_button(frame: np.ndarray) -> tuple[int, int] | None:
        """定位棋盘右侧带白色回转箭头的青色按钮，同时检查顶部计时条。返回客户区像素。"""
        if not valid_frame(frame):
            return None
        h, w = frame.shape[:2]
        scale = h / 1080
        cx, cy = w // 2 + round(614 * scale), round(535 * scale)
        radius = round(50 * scale)
        if cx + radius > w or radius < 5:
            return None
        crop = frame[cy - radius : cy + radius, cx - radius : cx + radius, :3]
        hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
        teal = cv2.inRange(hsv, np.array([65, 65, 135]), np.array([98, 195, 255]))
        points = cv2.findNonZero(teal)
        if points is None or not 0.25 < len(points) / teal.size < 0.65:
            return None
        x, y, bw, bh = cv2.boundingRect(points)
        if not (1.35 * radius < bw < 1.8 * radius and 1.35 * radius < bh < 2 * radius):
            return None
        white = cv2.inRange(hsv[y : y + bh, x : x + bw], np.array([0, 0, 225]), np.array([179, 60, 255]))
        if not 0.10 < cv2.countNonZero(white) / white.size < 0.45:
            return None
        half = round(120 * scale)
        timer = frame[round(132 * scale) : round(165 * scale), w // 2 - half : w // 2 + half, :3]
        timer_hsv = cv2.cvtColor(timer, cv2.COLOR_BGR2HSV)
        if (
            cv2.countNonZero(cv2.inRange(timer_hsv, np.array([0, 0, 218]), np.array([179, 65, 255])))
            < 0.12 * timer_hsv.shape[0] * timer_hsv.shape[1]
        ):
            return None
        return cx - radius + x + bw // 2, cy - radius + y + bh // 2

    def is_active(self, frame):
        """画面里是否正摆着一副牌。

        有底板时只要盘上还有牌就算在局内（残局只剩 1 张也不能判成「已结束」，
        以前固定要求 ≥10 张，导致剩下最后几对时直接被当成小游戏结束了）。
        看不到底板时才要求牌足够多，避免在别的界面误触发。
        """
        board = self.read(frame, classify=False)
        if board is None:
            return False
        return board.count >= 1 if board.panel is not None else board.count >= self.min_cards

    def read(self, frame, classify=True):
        """识别一帧：优先找底板算格点，找不到才退回按牌阵拟合。

        **坐标空间**：返回的盘面坐标一律在「缩放后的参考帧」里，
        任务层按 `board.size` 将点击位置、调试框和存档区域换算回原始帧。
        """
        if not valid_frame(frame):
            return None
        rgb = self._normalize_scale(frame[:, :, :3])
        # 扫描额度每帧重置：一帧里能「多扫几像素」救回来的格子有限，
        # 动画期整盘糊掉时不做无谓的 52 格 x 25 次匹配
        self._sweep_left = SWEEP_BUDGET

        panel = self._find_panel(rgb)
        if panel is not None:
            origin, pitch = self._grid_from_panel(panel)
            board = self._read_grid(rgb, origin, pitch, self.cols, self.rows, panel, classify)
            return self._shift_retry(rgb, board, origin, pitch, panel, classify) if classify else board

        return self._read_by_cards(rgb, classify)

    @staticmethod
    def _normalize_scale(rgb):
        """把帧缩到模板制作时的参考宽度，保证分类看到的图标比例一致。

        上采样用 INTER_CUBIC、下采样用 INTER_AREA：下采样必须抗锯齿，
        否则 4K 的高频噪点会在 52x52 画布里糊成模板没见过的纹理。
        """
        height, width = rgb.shape[:2]
        if abs(width - REFERENCE_WIDTH) <= REFERENCE_TOLERANCE:
            return rgb
        new_height = max(1, round(height * REFERENCE_WIDTH / width))
        interpolation = cv2.INTER_AREA if width > REFERENCE_WIDTH else cv2.INTER_CUBIC
        return cv2.resize(rgb, (REFERENCE_WIDTH, new_height), interpolation=interpolation)

    # ── 网格读数 ────────────────────────────────────────────

    @staticmethod
    def _find_panel(rgb):
        """找木色底板：三通道差明显偏暖、面积占全屏 15% 以上的最大连通块。"""
        blue, green, red = cv2.split(rgb)
        red = red.astype(np.int16)
        green = green.astype(np.int16)
        blue = blue.astype(np.int16)
        tan = ((green - blue > 30) & (red - green > 15) & (red < 235) & (green < 215) & (blue < 190)).astype(np.uint8)
        tan = cv2.morphologyEx(tan, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
        count, _, stats, _ = cv2.connectedComponentsWithStats(tan, connectivity=4)
        height, width = rgb.shape[:2]
        best = None
        for index in range(1, count):
            x, y, w, h, area = stats[index]
            if area < 0.15 * width * height:
                continue
            if not 0.9 <= w / max(h, 1) <= 1.8:
                continue
            if best is None or area > best[4]:
                best = (int(x), int(y), int(w), int(h), area)
        return None if best is None else best[:4]

    @staticmethod
    def _grid_from_panel(panel):
        """从底板包围盒推网格：x 用左边，y 用底边（顶边会被计时条吃掉）。"""
        px, py, pw, ph = panel
        pitch = PANEL_DX * pw
        origin = (px + PANEL_X0 * pw, py + ph - PANEL_BOTTOM * pitch)
        return origin, (pitch, pitch)

    def _shift_retry(self, rgb, board, origin, pitch, panel, classify):
        """认不出图案的牌太多时，把整套格点上下左右挪几像素再试一遍。

        格点位置几乎全靠底板推，万一某个界面遮挡了底板底边（跟顶部计时条
        吃掉顶边同理），整盘会整体偏移几个像素，图案分数掉到阈值以下，
        表现就是「一堆 ?，一张也配不上」。这时不是调阈值，而是挪格点 ——
        取「认得出来的牌最多」的那个位置。正常运行走不到这里。
        """
        if board.count < 2:
            return board
        unknown = sum(1 for label in board.cells.values() if label < 0)
        if unknown <= max(1, int(0.5 * board.count)):
            return board

        best = board
        best_score = board.count - unknown
        for dx, dy in ((0, -3), (0, 3), (-3, 0), (3, 0), (0, -6), (0, 6)):
            candidate = self._read_grid(
                rgb,
                (origin[0] + dx, origin[1] + dy),
                pitch,
                self.cols,
                self.rows,
                panel,
                classify,
            )
            score = candidate.count - sum(1 for v in candidate.cells.values() if v < 0)
            if score > best_score:
                best, best_score = candidate, score
        return best

    def _read_grid(self, rgb, origin, pitch, cols, rows, panel, classify):
        mask = self._card_mask(rgb)
        height, width = mask.shape[:2]
        card = max(8, round(CARD_RATIO * min(pitch)))
        icon = round(ICON_RATIO * min(pitch))

        board = KiboBoard(
            origin=(float(origin[0]), float(origin[1])),
            pitch=(float(pitch[0]), float(pitch[1])),
            cols=cols,
            rows=rows,
            size=(width, height),
            panel=None if panel is None else tuple(float(v) for v in panel),
        )
        icons = {}
        for col in range(cols):
            for row in range(rows):
                center_x = origin[0] + col * pitch[0]
                center_y = origin[1] + row * pitch[1]
                x = round(center_x - card / 2)
                y = round(center_y - card / 2)
                if x < 0 or y < 0 or x + card > width or y + card > height:
                    continue
                region = mask[y : y + card, x : x + card]
                if region.size == 0:
                    continue
                if region.mean() < OCCUPY_RATIO:
                    # 选中牌由白色改为较深的青绿色条纹，仍占据原格并保留图案。
                    hsv = cv2.cvtColor(rgb[y : y + card, x : x + card], cv2.COLOR_BGR2HSV)
                    green = cv2.inRange(hsv, np.array([65, 70, 160]), np.array([92, 180, 255]))
                    if cv2.countNonZero(green) < region.size * OCCUPY_RATIO:
                        continue
                    board.selected = (col, row)
                box = (x, y, card, card)
                board.cells[(col, row)] = -1
                board.boxes[(col, row)] = box
                if classify:
                    # WGC 下未动的牌往往逐像素相同。每帧重新找框，只复用上一帧完全相同的图案分数。
                    pixels = rgb[y : y + card, x : x + card].tobytes()
                    cached = self._last_icons.get((col, row))
                    if cached and cached[0] == pixels:
                        _, label, score = cached
                    else:
                        label, score = self._classify(rgb, box, icon)
                    if label >= 0:
                        icons[col, row] = (pixels, label, score)
                    board.cells[(col, row)] = label
                    board.scores[(col, row)] = score
        self._last_icons = icons
        return board

    def _read_by_cards(self, rgb, classify):
        """兜底：看不到底板时按牌阵反推格点（旧逻辑，已加尺寸过滤与相位拟合）。"""
        height, width = rgb.shape[:2]
        mask = self._card_mask(rgb)
        boxes = self._card_boxes(mask, width, height)
        if len(boxes) < self.min_cards:
            return None

        sides = [max(box[2], box[3]) for box in boxes]
        card = sorted(sides)[len(sides) // 2]
        xs = [box[0] + box[2] / 2 for box in boxes]
        ys = [box[1] + box[3] / 2 for box in boxes]
        fit_x = _fit_axis(xs, card)
        fit_y = _fit_axis(ys, card)
        if fit_x is None or fit_y is None:
            return None
        (phase_x, pitch_x), (phase_y, pitch_y) = fit_x, fit_y
        if pitch_x <= 0 or pitch_y <= 0:
            return None

        icon = round(ICON_RATIO * min(pitch_x, pitch_y))
        board = KiboBoard(pitch=(pitch_x, pitch_y), size=(width, height))
        columns, rows = [], []
        for box in boxes:
            center_x = box[0] + box[2] / 2
            center_y = box[1] + box[3] / 2
            col = round((center_x - phase_x) / pitch_x)
            row = round((center_y - phase_y) / pitch_y)
            columns.append(col)
            rows.append(row)
            board.cells[(col, row)] = -1
            board.boxes[(col, row)] = box
            if classify:
                label, score = self._classify(rgb, box, icon)
                board.cells[(col, row)] = label
                board.scores[(col, row)] = score
        if not columns:
            return None
        # **不**把最小行列挪到 0：兜底模式每帧按当帧可见牌重新拟合相位，
        # 一旦消掉最左列或最上行，平移会让剩下的牌整体换号 —— 复核时
        # 「刚消掉的那一对」就会撞上别处的牌，误判成没消；反向则是把
        # 别的牌当成目标去点。保留绝对格点号（相位取残差中位数，与
        # 最外侧那列是否为空无关），同一物理格子的编号跨帧才稳定。
        board.col0 = min(columns)
        board.row0 = min(rows)
        board.cols = max(columns) + 1
        board.rows = max(rows) + 1
        board.origin = (phase_x + board.col0 * pitch_x, phase_y + board.row0 * pitch_y)
        return board

    # ── 视觉细节 ────────────────────────────────────────────

    @staticmethod
    def _card_mask(rgb):
        """卡片掩码：亮度高 + 饱和度低（白卡、以及鼠标悬停时的淡青高亮卡）。

        木色底板 V≈190 / S≈108，明显过不了这两条；空格子最亮也只有 7% 面积达标，
        而有牌时是 76% 以上，阈值放在 0.35 处留足余量。
        """
        hsv = cv2.cvtColor(rgb, cv2.COLOR_BGR2HSV)
        value = hsv[:, :, 2]
        saturation = hsv[:, :, 1]
        mask = ((value > CARD_V_MIN) & (saturation < CARD_S_MAX)).astype(np.uint8)
        return cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))

    @staticmethod
    def _card_boxes(mask, width, height):
        """按连通域取卡片包围盒，尺寸按帧宽自适应（72px @1920），并按众数尺寸过滤。"""
        count, _, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=4)
        card_min = 0.025 * width
        card_max = 0.075 * width
        raw = []
        for index in range(1, count):
            x, y, w, h, area = stats[index]
            if not (card_min <= w <= card_max and card_min <= h <= card_max):
                continue
            if not 0.75 <= w / max(h, 1) <= 1.3:
                continue
            # 图案本身是彩色的，白色像素只占卡片一部分；占空比低到 0.35 也算卡片
            if area < 0.35 * w * h:
                continue
            raw.append((int(x), int(y), int(w), int(h)))
        if not raw:
            return []
        # 计时条、气泡之类的白块尺寸和牌不一致，按中位尺寸再筛一遍
        widths = sorted(box[2] for box in raw)
        heights = sorted(box[3] for box in raw)
        median_w = widths[len(widths) // 2]
        median_h = heights[len(heights) // 2]
        return [
            box
            for box in raw
            if abs(box[2] - median_w) <= 0.18 * median_w and abs(box[3] - median_h) <= 0.18 * median_h
        ]

    def _classify(self, rgb, box, icon_side):
        """裁出卡内图标，与模板库比对，返回 (label, score)。

        label 为 -1 表示拿不准 —— 这种牌不参与配对，但仍挡住路径。

        裁剪用「框中心 + 固定边长（按格距推算）」而不是「框内缩一圈」：
        连通域包围盒在宽高各有 1~2px 抖动，按包围盒内缩会让图标整体偏移，
        分数从 0.8 掉到 0.5。固定边长后再允许 ±1px 平移（模板 48 放在 50 画布上），
        实测同一张图稳定在 0.7 以上。

        但「固定边长」还有一层没盖住：**图案本身在卡面里并不居中**。
        4K 帧缩到 1920 后实测偏右 1~2px，而 `_detail` 是高通滤波，1px 就能让
        分数从 0.78 掉到 0.50，于是一整局里那张牌永远是 `?`
        （线上表现：剩最后两张一模一样的牌，却有一张怎么也不点）。
        所以中心分数不够高时，再在格心周围扫 `SWEEP_RADIUS` 像素取最高分；
        满盘认得很准时不走这条路，每格仍是一次匹配。
        """
        if not self.templates:
            return -1, 0.0
        x, y, w, h = box
        side = max(8, int(icon_side) + 2 * SEARCH)
        base_x = round(x + w / 2 - side / 2)
        base_y = round(y + h / 2 - side / 2)
        canvas = TEMPLATE_SIZE + 2 * SEARCH

        def scored(dx, dy):
            """按偏移裁一格，返回 [(分数, label)]；越界返回 None。"""
            x1, y1 = base_x + dx, base_y + dy
            icon = rgb[y1 : y1 + side, x1 : x1 + side]
            if icon.shape[0] != side or icon.shape[1] != side:
                return None
            gray = cv2.cvtColor(icon, cv2.COLOR_BGR2GRAY)
            gray = cv2.resize(gray, (canvas, canvas), interpolation=cv2.INTER_AREA)
            detail = _detail(gray)
            return [
                (float(cv2.matchTemplate(detail, template, cv2.TM_CCOEFF_NORMED).max()), label)
                for label, template in self.templates
            ]

        center = scored(0, 0)
        if center is None:
            return -1, 0.0
        best_score, best_label = max(center)
        # 领先幅度要和「其它图案」比，同图案的其它模板分数不算竞争者
        other_score = max((score for score, label in center if label != best_label), default=-1.0)

        # 认得很准就直接返回；只有「分数贴着阈值」或「两类咬得很近」才值得扫
        decided = best_score >= self.threshold + SWEEP_TRIGGER and best_score - other_score >= self.margin * 2
        if not decided and self.sweep and self._sweep_left > 0:
            self._sweep_left -= 1
            floor = self.threshold + SWEEP_TRIGGER
            for dy in range(-self.sweep, self.sweep + 1):
                for dx in range(-self.sweep, self.sweep + 1):
                    if dx == 0 and dy == 0:
                        continue
                    got = scored(dx, dy)
                    if got is None:
                        continue
                    score, label = max(got)
                    # 只采信「明显更好、且自己就够格」的偏移，别为凑分扫出错标签
                    if score <= best_score + SWEEP_GAIN or score < floor:
                        continue
                    other = max((s for s, lbl in got if lbl != label), default=-1.0)
                    if score - other < self.margin:
                        continue
                    best_score, best_label, other_score = score, label, other

        if best_score < self.threshold or best_score - other_score < self.margin:
            return -1, best_score
        return best_label, best_score
