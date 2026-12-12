"""Derive native-scale core statistics from reviewed, single-badge training views."""

import argparse
import csv
import hashlib
import json
from pathlib import Path

import cv2
import numpy as np

from src.yolo.shiny_views import ShinyLayout


def profile(dataset: Path, view: str, size: tuple[int, int]) -> np.ndarray:
    with (dataset / "manifest.csv").open(encoding="utf-8-sig", newline="") as stream:
        rows = [r for r in csv.DictReader(stream) if r["view"] == view]
    held_out = {r["sha256"] for r in rows if r["split"] != "train"}
    cores = []
    seen = set()
    for row in rows:
        if row["split"] != "train":
            continue
        boxes = json.loads(row["boxes"])
        if len(boxes) != 1:
            continue
        source = Path(row["source"]).read_bytes()
        digest = hashlib.sha256(source).hexdigest()
        if digest != row["sha256"] or digest in held_out or row["pixels"] in seen:
            raise ValueError(f"Invalid or repeated training view: {row['image']}")
        frame = cv2.imdecode(np.frombuffer(source, np.uint8), cv2.IMREAD_COLOR)
        if frame is None:
            raise ValueError(f"Cannot decode screenshot: {row['source']}")
        layout = ShinyLayout(frame.shape[1], frame.shape[0])
        image = layout.minimap_view(frame) if view == "minimap" else layout.field_view(frame)
        if hashlib.sha256(image.tobytes()).hexdigest() != row["pixels"]:
            raise ValueError(f"Training pixels differ from runtime: {row['image']}")
        seen.add(row["pixels"])
        x, y, _, _ = boxes[0]
        centre = (x * image.shape[1] - 0.5, y * image.shape[0] - 0.5)
        cores.append(cv2.getRectSubPix(image, size, centre))
    if not cores:
        raise ValueError(f"No single-badge training views for {view}")
    print(f"{view}: {len(cores)} single-badge views")
    return np.median(np.asarray(cores, dtype=np.uint8), axis=0).astype(np.uint8)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("minimap_dataset", type=Path)
    parser.add_argument("field_dataset", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    np.savez(
        args.output,
        minimap=profile(args.minimap_dataset, "minimap", (15, 19)),
        field=profile(args.field_dataset, "field", (11, 15)),
    )


if __name__ == "__main__":
    main()
