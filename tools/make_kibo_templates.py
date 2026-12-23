"""从一张「奇波好伙伴」截图生成图案模板库草案。

只用 Pillow，不依赖 numpy / cv2，方便在任意 python 下跑：

    uv run python tools/make_kibo_templates.py <截图.png> [输出目录]
    uv run python tools/make_kibo_templates.py --append <截图.png> [输出目录]

做的事：
  1. 在棋盘 ROI 内按「近白低饱和」阈值找出所有卡片连通域（约 72x72）
  2. 把卡片中心聚成列/行，得到网格与步距
  3. 每张卡裁出中心图标，统一缩放到 48x48 灰度，存进输出目录
  4. 按 16x16 归一化向量余弦相似度聚类，每类只保留一张代表图
  5. 生成 _contact.png 拼图，人工过一眼就能看出漏切/错聚

输出的每张 png 就是一个图案模板，文件名即类别号。

`--append`：不删旧模板，只把「库里还没有」的新图案补进去（与现有模板
相似度 >= SIM 的聚类直接跳过），编号从现有最大号顺延，最后重建拼图。
发现新图案时优先用它，别整库重新生成——重新生成只含这一张截图里的
图案，会把别的截图贡献的类弄丢。
"""

import sys
from collections import deque
from itertools import pairwise
from pathlib import Path
from statistics import median

from PIL import Image, ImageDraw

SIZE = 48  # 模板统一边长
SIM = 0.92  # 同型判定阈值（16x16 归一化向量余弦）


def card_boxes(im, roi):
    """阈值 + 连通域找卡片，返回 [(x, y, w, h)]。"""
    x0, y0, x1, y1 = roi
    crop = im.crop((x0, y0, x1, y1)).convert("RGB")
    w, h = crop.size
    px = crop.load()
    mask = bytearray(w * h)
    for y in range(h):
        base = y * w
        for x in range(w):
            r, g, b = px[x, y]
            if b > 200 and r > 225 and g > 225 and max(r, g, b) - min(r, g, b) < 30:
                mask[base + x] = 1

    seen = bytearray(w * h)
    boxes = []
    for y in range(h):
        for x in range(w):
            idx = y * w + x
            if not mask[idx] or seen[idx]:
                continue
            seen[idx] = 1
            queue = deque([(x, y)])
            n = 0
            mnx = mxx = x
            mny = mxy = y
            while queue:
                cx, cy = queue.popleft()
                n += 1
                if cx < mnx:
                    mnx = cx
                if cx > mxx:
                    mxx = cx
                if cy < mny:
                    mny = cy
                if cy > mxy:
                    mxy = cy
                for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    nx, ny = cx + dx, cy + dy
                    if 0 <= nx < w and 0 <= ny < h:
                        k = ny * w + nx
                        if mask[k] and not seen[k]:
                            seen[k] = 1
                            queue.append((nx, ny))
            bw, bh = mxx - mnx + 1, mxy - mny + 1
            if n > 1500 and 40 < bw < 110 and 40 < bh < 110:
                boxes.append((mnx + x0, mny + y0, bw, bh))
    return boxes


def cluster_axis(values, gap=20):
    """一维聚类（相邻差值小于 gap 视为同一列/行）。"""
    groups = []
    for value in sorted(values):
        if groups and value - groups[-1][-1] < gap:
            groups[-1].append(value)
        else:
            groups.append([value])
    return [sum(g) / len(g) for g in groups]


def snap_to_lattice(values, tolerance=0.3, *, card_size):
    """把中心吸附到等距网格上，返回 (网格起点, 步距, 被保留的值, 被丢弃的值)。

    棋盘外还有别的白色圆角块（例如「重置」的提示气泡），它们不在格点上。
    根据牌宽估算相邻间距，跨过空列、空行的间距按整格数折算。
    """
    centers = cluster_axis(values)
    if len(centers) < 2:
        return (centers[0] if centers else 0.0), 0.0, centers, []
    gaps = [b - a for a, b in pairwise(centers)]
    expected = card_size / 0.90
    pitches = [gap / max(1, round(gap / expected)) for gap in gaps]
    pitch = median([step for step in pitches if abs(step - expected) < 0.15 * expected] or [expected])
    if pitch <= 0:
        return centers[0], 0.0, centers, []
    # 原点不能直接取最左侧那个聚类：棋盘左边可能还漂着一块白色 UI
    # （提示气泡、按钮），拿它当原点，真牌全都偏半格，会被当成
    # 「不在格点上」整批剔掉 —— 追加模式补不进图案，重建模式更会把
    # 旧模板清空、只留那块 UI。逐个候选相位试一遍，取能留下最多块的那个；
    # 同分取最靠左的，保证结果可复现。
    best = None
    for origin in centers:
        kept, dropped = [], []
        for value in values:
            index = round((value - origin) / pitch)
            if abs(value - (origin + index * pitch)) <= tolerance * pitch:
                kept.append(value)
            else:
                dropped.append(value)
        rank = (len(kept), -origin)
        if best is None or rank > best[0]:
            best = (rank, origin, kept, dropped)
    assert best is not None
    _, origin, kept, dropped = best
    return origin, pitch, kept, dropped


def fingerprint(card_img):
    """16x16 灰度、均值归零后归一化，用于同型判定。"""
    small = card_img.resize((16, 16), Image.Resampling.BOX)
    values = list(small.tobytes())
    mean = sum(values) / len(values)
    centered = [v - mean for v in values]
    norm = sum(v * v for v in centered) ** 0.5 or 1.0
    return [v / norm for v in centered]


def cosine(a, b):
    """真余弦相似度。聚类质心是成员均值、模长 < 1，不归一会把分数系统性压低。"""
    norm_a = sum(x * x for x in a) ** 0.5 or 1.0
    norm_b = sum(x * x for x in b) ** 0.5 or 1.0
    return sum(x * y for x, y in zip(a, b, strict=True)) / (norm_a * norm_b)


def main():
    append = "--append" in sys.argv[1:]
    args = [a for a in sys.argv[1:] if a != "--append"]
    if not args:
        print(__doc__)
        return 1
    shot = Path(args[0])
    out = Path(args[1]) if len(args) > 1 else Path(__file__).resolve().parents[1] / "assets" / "kibo_pair"
    out.mkdir(parents=True, exist_ok=True)

    im = Image.open(shot).convert("RGB")
    w, h = im.size
    roi = (int(w * 0.2), int(h * 0.10), int(w * 0.80), int(h * 0.95))
    boxes = card_boxes(im, roi)
    if not boxes:
        print("[FAIL] 没找到卡片，检查截图分辨率或 ROI")
        return 1

    centers_x = cluster_axis([b[0] + b[2] / 2 for b in boxes])
    centers_y = cluster_axis([b[1] + b[3] / 2 for b in boxes])
    print(f"[OK] 卡片 {len(boxes)} 张，网格 {len(centers_x)} 列 × {len(centers_y)} 行")

    # 棋盘外还有别的白色圆角块（「重置」提示气泡等），不在格点上，先剔掉
    side = median(max(b[2], b[3]) for b in boxes)
    ox, px, _, drop_x = snap_to_lattice([b[0] + b[2] / 2 for b in boxes], card_size=side)
    oy, py, _, drop_y = snap_to_lattice([b[1] + b[3] / 2 for b in boxes], card_size=side)
    if drop_x or drop_y:

        def on_lattice(value, origin, pitch):
            return abs(value - (origin + round((value - origin) / pitch) * pitch)) <= 0.3 * pitch

        # 单行或单列的截图里，缺格点信息的那一轴步距是 0；拿它做除法会直接
        # ZeroDivisionError 把脚本打崩。那一轴没有网格可言，跳过就是了，
        # 只按有步距的轴剔除非格点块。
        kept_boxes = []
        for box in boxes:
            cx = box[0] + box[2] / 2
            cy = box[1] + box[3] / 2
            if px > 0 and not on_lattice(cx, ox, px):
                continue
            if py > 0 and not on_lattice(cy, oy, py):
                continue
            kept_boxes.append(box)
        boxes = kept_boxes
        print(f"[OK] 剔除非格点块 {len(drop_x) + len(drop_y)} 个，剩 {len(boxes)} 张")
        centers_x = cluster_axis([b[0] + b[2] / 2 for b in boxes])
        centers_y = cluster_axis([b[1] + b[3] / 2 for b in boxes])
        print(f"[OK] 清理后网格 {len(centers_x)} 列 × {len(centers_y)} 行，步距 {px:.1f} × {py:.1f}")

    if not boxes:
        print("[FAIL] 未找到网格中的卡片，保留现有模板")
        return 1

    crops = []
    for box in boxes:
        x, y, bw, bh = box
        # 与运行时一致：按「框中心 + 0.61x 卡宽」裁正方形，避免包围盒宽高抖动带偏移
        side = round(0.61 * max(bw, bh))
        cx = round(x + bw / 2 - side / 2)
        cy = round(y + bh / 2 - side / 2)
        icon = im.crop((cx, cy, cx + side, cy + side))
        icon = icon.convert("L").resize((SIZE, SIZE), Image.Resampling.LANCZOS)
        crops.append((box, icon))

    clusters = []
    for box, icon in crops:
        print_ = fingerprint(icon)
        best = None
        best_sim = 0.0
        for cluster in clusters:
            sim = cosine(print_, cluster["fp"])
            if sim > best_sim:
                best, best_sim = cluster, sim
        if best is not None and best_sim >= SIM:
            best["items"].append((box, icon))
            # 质心是成员均值：新成员已经 append 进去了，旧均值该乘的是
            # 「旧成员数」= len - 1，不是 len。写错会让前两个指纹的均值
            # 变成 (2a+b)/3，后续分簇跟着漂，SIM 阈值附近就会错拆。
            count = len(best["items"])
            best["fp"] = [(a * (count - 1) + b) / count for a, b in zip(best["fp"], print_, strict=True)]
        else:
            clusters.append({"fp": print_, "items": [(box, icon)]})

    # 追加模式：先记下现有模板的指纹与最大编号，跑出来的聚类跟库里同型的跳过
    existing_fp = []
    next_index = 0
    for path in sorted(out.glob("type_*.png")):
        try:
            index = int(path.stem.split("_", 1)[1])
        except ValueError:
            continue
        next_index = max(next_index, index + 1)
        if append:
            existing_fp.append(fingerprint(Image.open(path).convert("L")))

    if not append:
        for old in out.glob("type_*.png"):
            old.unlink()

    labels = []  # [(名字, 本截图张数, 首张位置)]
    skipped = 0
    for index, cluster in enumerate(clusters):
        items = cluster["items"]
        # 取聚类中最接近质心的一张做代表，避免选到残缺/遮挡的那张
        best = max(items, key=lambda item: cosine(fingerprint(item[1]), cluster["fp"]))
        if append:
            if any(cosine(cluster["fp"], fp) >= SIM for fp in existing_fp):
                skipped += 1
                continue
            name = f"type_{next_index:02d}"
            next_index += 1
        else:
            name = f"type_{index:02d}"
        best[1].save(out / f"{name}.png", icc_profile=None)
        labels.append((name, len(items), best[0]))

    if append:
        print(f"[OK] 追加新图案 {len(labels)} 个（跳过与现有同型 {skipped} 个）-> {out}")
    else:
        print(f"[OK] 图案模板 {len(clusters)} 个 -> {out}")
    for name, count, box in sorted(labels, key=lambda t: -t[1]):
        print(f"  {name}  x{count:<2}  首张位置 {box[0]},{box[1]}")

    # 拼图：从输出目录现读（追加模式下新旧模板都在里面），每行 8 个
    icons = []
    for path in sorted(out.glob("type_*.png")):
        count = next((c for n, c, _ in labels if n == path.stem), None)
        icons.append((path.stem, count, Image.open(path).convert("L")))
    cell = 72
    cols = 8
    rows = (len(icons) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * cell, rows * (cell + 18)), (255, 255, 255))
    draw = ImageDraw.Draw(sheet)
    for index, (name, count, icon) in enumerate(icons):
        cx, cy = (index % cols) * cell, (index // cols) * (cell + 18)
        sheet.paste(icon.convert("RGB"), (cx + 12, cy + 2))
        caption = name[-2:] if count is None else f"{name[-2:]} x{count}"
        draw.text((cx + 8, cy + 54), caption, fill=(20, 20, 20))
    sheet.save(out / "_contact.png")
    print(f"[OK] 拼图 -> {out / '_contact.png'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
