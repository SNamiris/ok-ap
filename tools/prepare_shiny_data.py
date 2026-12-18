"""Archive the reviewed captures and build the two single-class shiny detection datasets."""

import argparse
import hashlib
import json
import shutil
from pathlib import Path

import cv2
import numpy as np

from src.image.shiny_views import PAD_COLOR, ShinyLayout

VIEWS = ("minimap", "field")
SEED = 20261211


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def is_map_point(x, y):
    return (x - 72.5) ** 2 + (y - 61.5) ** 2 <= 47**2


def archive_sources(source, output):
    """Keep the original bytes once, including every scored replay and its ignore labels."""
    (output / "raw").mkdir(parents=True, exist_ok=False)
    lookup = {}

    def archive(name):
        if name not in lookup:
            path = Path(name)
            with path.open("rb") as stream:
                sha = hashlib.file_digest(stream, "sha256").hexdigest()
            rel = f"raw/{sha}{path.suffix.lower()}"
            if not (output / rel).exists():
                shutil.copyfile(path, output / rel)
            lookup[name] = rel
        return lookup[name]

    eval_sets = read_json(source / "evaluation.json")
    live_labels = source.parent / "live_reviewed_points.json"
    live_policy = source.parent / "live_minimap_policy.json"
    if live_labels.exists() and live_policy.exists():
        eval_sets["live_remaining"] = live_replay(read_json(live_labels), read_json(live_policy))
    replay = {}
    for group, rows in eval_sets.items():
        replay[group] = [dict(row, source=row["path"], path=archive(row["path"])) for row in rows]
    write_json(output / "replay.json", replay)
    reserved = {Path(r["path"]).stem for rows in replay.values() for r in rows}
    recent_dates = {
        Path(r["source"]).name[:10] for r in replay["validation"] if Path(r["source"]).parent.name == "recent"
    }
    val_by_source = {r["source"]: r for r in replay["validation"]}
    records = []
    for split in ("val", "train"):
        for index, row in enumerate(read_json(source / f"{split}_sources.json")):
            path = Path(row["source"])
            raw = archive(row["source"])
            key = Path(raw).stem
            group = row["group"]
            if group in ("native", "validation"):
                group = (
                    path.parent.name
                    if path.parent.name.startswith("audit")
                    else next(
                        (
                            s
                            for s in (
                                "combat_api_1130",
                                "route_live",
                                "commission_auto_live",
                                "patrol-live",
                                "flight_check",
                                "kibo_live",
                                "recent",
                            )
                            if s in path.parts
                        ),
                        path.parent.name,
                    )
                )
            elif group == "curated":
                group = "recent" if path.parent.name == "recent" else "cloud_route"
            exclude = None
            if split == "train" and key in reserved:
                exclude = "identical source in validation or replay"
            elif split == "train" and group == "recent" and path.name[:10] in recent_dates:
                exclude = "same notification capture date as validation"
            if split == "val":
                reserved.add(key)
            boxes = {region: [] for region in VIEWS}
            for x, y, right, bottom in row["boxes"]:
                region = "minimap" if is_map_point((x + right) / 2, (y + bottom) / 2) else "field"
                boxes[region].append([x, y, right, bottom])
            ignored = val_by_source.get(row["source"], {}).get("ignore", [])
            records.append(
                {
                    "id": f"{split}_{index:04d}",
                    "path": raw,
                    "source": row["source"],
                    "group": group,
                    "split": split,
                    "boxes": boxes,
                    "ignored": ignored,
                    "exclude": exclude,
                }
            )
    write_json(output / "sources.json", records)


def live_replay(points, policies):
    """Keep the 39 additional frames of this encounter disjoint from its 21 overexposure checks."""
    rows = []
    for path, anchors in points.items():
        phase = policies[path]
        if phase == "absent_or_overexposed":
            continue
        truth = {"field": [p for p in anchors if not is_map_point(*p)]}
        if phase != "ambiguous":
            truth["map"] = [p for p in anchors if is_map_point(*p)]
        rows.append({"path": path, "truth": truth, "ignore": [], "phase": phase})
    return rows


def read_image(path):
    image = cv2.imdecode(np.fromfile(path, np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError(f"Cannot decode {path}")
    return image


def write_sample(root, split, name, image, boxes):
    height, width = image.shape[:2]
    ok, encoded = cv2.imencode(".png", image, [cv2.IMWRITE_PNG_COMPRESSION, 2])
    if not ok:
        raise OSError(f"Cannot encode {name}")
    encoded.tofile(root / "images" / split / f"{name}.png")
    labels = []
    for x1, y1, x2, y2 in boxes:
        if not (0 <= x1 < x2 <= width and 0 <= y1 < y2 <= height):
            raise ValueError(f"{name}: invalid box {x1, y1, x2, y2} in {width, height}")
        values = ((x1 + x2) / (2 * width), (y1 + y2) / (2 * height), (x2 - x1) / width, (y2 - y1) / height)
        labels.append("0 " + " ".join(f"{v:.8f}" for v in values) + "\n")
    (root / "labels" / split / f"{name}.txt").write_text("".join(labels), encoding="ascii")
    return {
        "id": name,
        "split": split,
        "width": width,
        "height": height,
        "boxes": [list(b) for b in boxes],
        "sha256": hashlib.sha256(encoded).hexdigest(),
    }


def donor_mask(tile):
    """Only transfer visible badge ink. Keep background, distance text and outer halo off the cutout."""
    hue, sat, val = cv2.cvtColor(tile, cv2.COLOR_BGR2HSV).transpose(2, 0, 1)
    body = (hue >= 94) & (hue <= 169) & (sat > 42) & (val > 112)
    if body.mean() < 0.15:
        return None
    ink = body | ((hue >= 8) & (hue <= 41) & (sat > 70) & (val > 150)) | ((sat < 55) & (val > 200))
    kernel = np.ones((3, 3), np.uint8)
    mask = cv2.dilate(cv2.morphologyEx(ink.astype(np.uint8), cv2.MORPH_CLOSE, kernel), kernel)
    return cv2.GaussianBlur(mask.astype(np.float32), (3, 3), 0.55)[:, :, None]


def augment(root, region, records, donors, arrows, count, rng):
    negatives = [r for r in records if r["split"] == "train" and not r["boxes"]]
    if not negatives or not donors:
        raise ValueError(f"{region} needs negative frames and positive donors in the training split")
    bg_ids = rng.choice(len(negatives), count, replace=True)
    synthetic = []
    for i, bg_index in enumerate(bg_ids):
        bg = negatives[bg_index]
        image = read_image(root / "images" / "train" / (bg["id"] + ".png"))
        h, w = image.shape[:2]
        if i % 6 == 0:
            image[:] = rng.integers(0, 28, size=3)
        elif i % 6 == 1:
            image[:] = cv2.addWeighted(image, 0.5, np.full_like(image, (185, 113, 184)), 0.5, 0)
        if region == "field":
            mx, my, mr, mb = bg["mask"]
            image[my:mb, mx:mr] = PAD_COLOR
        boxes, parts = [], []
        for j in range(2 if region == "minimap" else 5):
            source, tile, mask = donors[rng.integers(len(donors))]
            scale = rng.uniform(0.84, 1.12)
            bw, bh = (max(1, round(n * scale)) for n in tile.shape[1::-1])
            if region == "minimap":
                angle = rng.uniform(-np.pi, np.pi)
                radius = rng.uniform(0, 85)
                x, y = round(128 + radius * np.cos(angle) - bw / 2), round(123 + radius * np.sin(angle) - bh / 2)
            else:
                if w <= bw or h <= bh:
                    continue
                x, y = int(rng.integers(w - bw)), int(rng.integers(h - bh))
                if x < mr and x + bw > mx and y < mb and y + bh > my:
                    continue
            if any(x < right and x + bw > left and y < bottom and y + bh > top for left, top, right, bottom in boxes):
                continue
            ink = cv2.resize(tile, (bw, bh))
            alpha = cv2.resize(mask, (bw, bh))[:, :, None] * rng.uniform(0.69, 1)
            target = image[y : y + bh, x : x + bw]
            arrow_id = None
            if region == "field" and j == 0 and i % 3 == 0:
                alpha[round(0.74 * bh) :] = 0  # Base hidden behind terrain or an effect.
            target[:] = target * (1 - alpha) + ink * alpha
            if region == "minimap" and j == 0 and arrows and i % 2 == 0:
                arrow_id, arrow, opacity = arrows[rng.integers(len(arrows))]
                ax, ay = x + bw // 2 - int(rng.integers(6, 23)), y + bh // 2 - int(rng.integers(6, 23))
                patch = image[ay : ay + 30, ax : ax + 30]
                patch[:] = patch * (1 - opacity) + arrow * opacity
            parts.append({"donor": source, "arrow": arrow_id})
            boxes.append([x, y, x + bw, y + bh])
        sample = write_sample(root, "train", f"composite_{i:04d}", image, boxes)
        synthetic.append(dict(sample, group="composite", background=bg["id"], parts=parts))
    return synthetic


def build(output, count, seed):
    cv2.setNumThreads(1)
    source_records = read_json(output / "sources.json")
    for region in VIEWS:
        root = output / region
        for split in ("train", "val"):
            for kind in ("images", "labels"):
                (root / kind / split).mkdir(parents=True, exist_ok=False)
        records, exclusions, donors, arrows = [], [], [], []
        seen = {}
        for r in sorted(source_records, key=lambda r: r["split"] != "val"):
            excluded = r["exclude"]
            if any(is_map_point(x, y) == (region == "minimap") for x, y in r["ignored"]):
                excluded = "ambiguous label in this view"
            if excluded:
                exclusions.append([r["id"], excluded])
                continue
            frame = read_image(output / r["path"])
            layout = ShinyLayout(frame.shape[1], frame.shape[0])
            is_map = region == "minimap"
            image = layout.minimap_view(frame) if is_map else layout.field_view(frame)
            digest = hashlib.sha256(np.ascontiguousarray(image)).hexdigest()
            if digest in seen:
                exclusions.append([r["id"], "identical view to " + seen[digest]])
                continue
            seen[digest] = r["id"]
            sx, sy, ox, oy = layout.to_reference(is_map)
            boxes = [
                [(x - ox) / sx, (y - oy) / sy, (rr - ox) / sx, (bb - oy) / sy] for x, y, rr, bb in r["boxes"][region]
            ]
            sample = write_sample(root, r["split"], r["id"], image, boxes)
            if not is_map:
                a, b, c, d = layout.minimap_rect
                w, h = layout.field_size
                sample["mask"] = [
                    round(a * w / layout.width),
                    round(b * h / layout.height),
                    round(c * w / layout.width),
                    round(d * h / layout.height),
                ]
            records.append(dict(sample, group=r["group"]))
            if r["split"] != "train":
                continue
            for box in boxes:
                x, y, right, bottom = map(round, box)
                tile = image[y:bottom, x:right].copy()
                alpha = donor_mask(tile)
                if alpha is not None:
                    donors.append((r["id"], tile, alpha))
            if is_map and r["group"] in ("auditA", "auditB", "auditC"):
                arrow = image[108:138, 113:143].copy()
                blue, _, red = arrow.astype(np.int16).transpose(2, 0, 1)
                yy, xx = np.ogrid[-15:15, -15:15]
                mask = ((red > 165) & (red > blue + 25) & (xx**2 + yy**2 < 12**2)).astype(np.uint8)
                if 45 <= mask.sum() <= 230:
                    arrows.append((r["id"], arrow, cv2.GaussianBlur(mask.astype(np.float32), (3, 3), 0.5)[:, :, None]))
        rng = np.random.default_rng(seed)
        records += augment(root, region, records, donors, arrows, count, rng)
        write_json(root / "samples.json", records)
        write_json(root / "excluded.json", exclusions)
        (root / "data.yaml").write_text("train: images/train\nval: images/val\nnames: [shiny]\n", encoding="utf-8")
        print(region, len(records), "examples;", len(donors), "training cutouts;", len(arrows), "arrows", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--from-fullframe", type=Path, help="Archive train_sources, val_sources and evaluation JSON plus source images"
    )
    parser.add_argument("--composites", type=int, default=480, help="Additional training views per model")
    parser.add_argument("--seed", type=int, default=SEED)
    args = parser.parse_args()
    if args.from_fullframe:
        archive_sources(args.from_fullframe, args.output)
    build(args.output, args.composites, args.seed)
