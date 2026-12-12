"""Rebuild the last minimap training set from the retained, reviewed overexposure patches."""

import argparse
import shutil
from pathlib import Path

import cv2
import numpy as np

from tools.prepare_shiny_data import read_image, read_json, write_json, write_sample
from tools.refine_shiny_minimap import link_file


def build(archive, annotations, target):
    cv2.setNumThreads(1)
    rng = np.random.default_rng(20261213)
    base = archive / "minimap_refinement"
    rows = read_json(base / "samples.json")
    reviewed = read_json(annotations)
    ids = {Path(r["source"]).as_posix(): r["id"] for r in read_json(archive / "sources.json") if r["split"] == "train"}
    target.mkdir(parents=True, exist_ok=False)
    source = target / "sources"
    source.mkdir()
    patches, rejected_centres = [], {}
    for mark in reviewed:
        path = annotations.parent / mark["retained"]
        if not (source / path.name).exists():
            link_file(path, source / path.name)
        cx, cy = mark["center"]
        patches.append(cv2.getRectSubPix(read_image(path), (48, 48), (cx, cy)))
        if original := ids.get(Path(mark["source"]).as_posix()):
            rejected_centres.setdefault(original, []).append((cx - 17, cy))
    shutil.copyfile(annotations, source / "annotations.json")
    removed = {
        row["id"]
        for row in rows
        if any(
            ((left + right) / 2 - cx) ** 2 + ((top + bottom) / 2 - cy) ** 2 < 12**2
            for left, top, right, bottom in row["boxes"]
            for cx, cy in rejected_centres.get(row["id"], [])
        )
    }
    for split in ("train", "val"):
        for folder in ("images", "labels"):
            (target / folder / split).mkdir(parents=True)
    ready = []
    for row in rows:
        if row.get("origin") in removed:
            continue
        split, stem = row["split"], row["id"]
        rel_image = Path("images") / split / (stem + ".png")
        rel_label = Path("labels") / split / (stem + ".txt")
        link_file(base / rel_image, target / rel_image)
        if stem in removed:
            row = dict(row, boxes=[], group="reviewed_overexposure")
            (target / rel_label).write_text("", encoding="ascii")
        else:
            link_file(base / rel_label, target / rel_label)
        ready.append(row)
    backgrounds = [
        r
        for r in ready
        if r["split"] == "train"
        and not r["boxes"]
        and r["group"] in ("cloud_route", "route_fix_dec", "map_live", "auditA", "auditB", "auditC")
    ]
    positives = [
        r
        for r in ready
        if r["split"] == "train"
        and r["boxes"]
        and r["group"] in ("native_transition", "legacy_native_minimap", "partial_ring")
    ]
    yy, xx = np.ogrid[-24:24, -24:24]
    alpha = np.clip((24 - np.maximum(abs(xx), abs(yy))) / 6, 0, 1)[:, :, None]
    for i in range(600):
        bg = backgrounds[rng.integers(len(backgrounds))]
        image = read_image(base / "images/train" / (bg["id"] + ".png"))
        parts, boxes = [], []
        for j, (cx, cy) in enumerate(((86, 104), (164, 136))):
            cx += int(rng.integers(-20, 20))
            cy += int(rng.integers(-30, 30))
            if j == 1 and i % 2 == 0:
                donor = positives[rng.integers(len(positives))]
                x, y, right, bottom = donor["boxes"][0]
                px, py = round((x + right) / 2), round((y + bottom) / 2)
                tile = read_image(base / "images/train" / (donor["id"] + ".png"))[py - 24 : py + 24, px - 24 : px + 24]
                boxes.append([x + cx - px, y + cy - py, right + cx - px, bottom + cy - py])
                parts.append(donor["id"])
            else:
                k = rng.integers(len(patches))
                tile = patches[k]
                parts.append(reviewed[k]["id"])
            roi = image[cy - 24 : cy + 24, cx - 24 : cx + 24]
            roi[:] = roi * (1 - alpha) + tile * alpha
        item = write_sample(target, "train", f"reviewed_pulse_{i:04d}", image, boxes)
        ready.append(dict(item, group="paired_pulse", background=bg["id"], parts=parts))
    write_json(target / "samples.json", ready)
    write_json(target / "corrected_ids.json", sorted(removed))
    shutil.copyfile(base / "data.yaml", target / "data.yaml")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("annotations", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    build(args.archive, args.annotations, args.output)
