"""Recover native training minimaps and add labelled, partially visible badge animation phases."""

import argparse
import importlib.util
import os
import shutil
import sys
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np

from src.image.shiny_views import ShinyLayout
from tools.prepare_shiny_data import read_image, read_json, write_json, write_sample


def legacy_module(stack, name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load archived module {path}")
    module = importlib.util.module_from_spec(spec)
    stack.enter_context(patch.dict(sys.modules, {name: module}))
    spec.loader.exec_module(module)
    return module


def link_file(source, destination):
    try:
        os.link(source, destination)
    except OSError:
        shutil.copyfile(source, destination)


def ring_augmentation(image, box, rng):
    """Simulate the expanding amber ring, retaining a legible purple body in the centre."""
    x1, y1, x2, y2 = box
    x, y = (x1 + x2) / 2 + rng.uniform(-2, 2), (y1 + y2) / 2 + rng.uniform(-2, 2)
    yy, xx = np.ogrid[: image.shape[0], : image.shape[1]]
    radius = np.hypot(xx - x, yy - y)
    r = rng.uniform(8, 30)
    ring = np.exp(-(((radius - r) / rng.uniform(1.4, 3.6)) ** 2))
    glow = np.exp(-((radius / (r * 0.87)) ** 2))
    opacity = np.minimum(0.95, rng.uniform(0.4, 0.85) * ring + rng.uniform(0.15, 0.48) * glow)[:, :, None]
    color = np.array([rng.uniform(35, 150), rng.uniform(169, 232), 255])
    return np.uint8(image * (1 - opacity) + color * opacity)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("archive", type=Path)
    p.add_argument("--legacy", type=Path, required=True, help="Training-only combined.json, maps/ and frames/")
    p.add_argument("--output", type=Path, help="New dataset directory, defaults to minimap_refinement in the archive")
    args = p.parse_args()
    archive = args.archive.resolve()
    root = args.output or archive / "minimap_refinement"
    rng = np.random.default_rng(20261212)
    cv2.setNumThreads(1)
    base = archive / "minimap"
    rows = read_json(base / "samples.json")
    root.mkdir(parents=True, exist_ok=False)
    for split in ("train", "val"):
        for kind in ("images", "labels"):
            (root / kind / split).mkdir(parents=True)
        for row in rows:
            if row["split"] == split:
                for kind, ext in (("images", ".png"), ("labels", ".txt")):
                    rel = Path(kind) / split / (row["id"] + ext)
                    link_file(base / rel, root / rel)
    prior = {row["id"]: row for row in read_json(archive / "sources.json")}
    cal = {row["sha256"] for row in rows if row["split"] == "val"}
    combined = read_json(args.legacy / "combined.json")
    native = root / "sources"
    native.mkdir()
    names = []
    # Named training encounters from the historical collection. Held-out audits D-H remain separate.
    allowed = (
        "cliff",
        "ridge",
        "valley",
        "pine",
        "hover",
        "probe",
        "travel",
        "approach",
        "near",
        "walk",
        "face",
        "initial",
        "turn",
        "camera",
        "closer",
        "overlap",
    )
    for k in sorted(combined):
        if k.startswith(allowed):
            full, corner = args.legacy / "frames" / (k + ".png"), args.legacy / "maps" / (k + ".png")
            if not corner.is_file():
                # The retained source bundle keeps only donors actually used in training.
                full, corner = args.legacy / (k + "_frame.png"), args.legacy / (k + "_map.png")
            if corner.is_file():
                names.append((k, full, corner))
    # Correct incomplete annotation of the A-C transition frames that the first dataset counted as background.
    for r in rows:
        if r["split"] == "train" and r["group"] in ("auditA", "auditB", "auditC"):
            names.append((r["id"], archive / prior[r["id"]]["path"], None))
    selected = []
    with ExitStack() as stack:
        src = archive / "baseline/src"
        legacy_module(stack, "src.yolo.models", src / "yolo/models.py")
        old = legacy_module(stack, "shiny_map_training_teacher", src / "image/kibo_hunt.py")
        teacher = old._shiny_detector((256, 240))
        by_id = {r["id"]: r for r in rows}
        for name, frame_path, map_path in names:
            frame = read_image(frame_path)
            layout = ShinyLayout(frame.shape[1], frame.shape[0])
            if map_path is None:
                corner = frame[:232, :256]
            elif map_path.is_file():
                corner = read_image(map_path)
            else:
                continue
            boxes = []
            for b in teacher.detect(corner, threshold=0.28):
                cx, cy = b.x + b.width / 2, b.y + b.height / 2
                if (cx - 145) ** 2 + (cy - 123) ** 2 <= 94**2 and old._verify_badge(corner, b, 0.53):
                    # Use the same reference boxes as the reviewed epochs, anchored on the right ear.
                    x, y = b.x + 0.64 * b.width - 17, b.y + 0.30 * b.height
                    boxes.append([x - 16, y - 8, x + 10, y + 21])
            if not boxes:
                continue
            image = layout.minimap_view(frame).copy()
            image[:232, :239] = corner[:, 17:256]
            if name in by_id:
                row = by_id[name]
                if row["boxes"]:
                    continue
                # Break both hard links before saving this variant.
                (root / "labels/train" / (name + ".txt")).unlink()
                (root / "images/train" / (name + ".png")).unlink()
                updated = write_sample(root, "train", name, image, boxes)
                row.update(updated, annotation="teacher", group="native_transition")
                selected.append(name)
            else:
                stem = "native_" + name
                row = write_sample(root, "train", stem, image, boxes)
                if row["sha256"] in cal:
                    raise ValueError(f"Training view duplicates a validation image: {name}")
                for path, kind in ((frame_path, "frame"), (map_path, "map")):
                    dst = native / (name + "_" + kind + ".png")
                    link_file(path, dst)
                rows.append(dict(row, group="legacy_native_minimap", origin=name, annotation="teacher"))
                selected.append(stem)
    write_json(root / "teacher_positive_ids.json", selected)
    write_json(native / "combined.json", {k: combined[k] for k in combined if "native_" + k in selected})
    # Apply pulses only to training positives, including recovered native views.
    donors = [r for r in rows if r["split"] == "train" and r["boxes"] and r["group"] != "composite"]
    for i in range(640):
        r = donors[rng.integers(len(donors))]
        image = read_image(root / "images/train" / (r["id"] + ".png"))
        image = ring_augmentation(image, r["boxes"][0], rng)
        row = write_sample(root, "train", f"ring_{i:04d}", image, r["boxes"])
        rows.append(dict(row, group="partial_ring", origin=r["id"]))
    write_json(root / "samples.json", rows)
    shutil.copyfile(base / "data.yaml", root / "data.yaml")
    print(len(rows), "total;", len(selected), "teacher positives;", len(donors), "ring donors")


if __name__ == "__main__":
    main()
