"""Replay labelled frames or score saved detections in the same 960 x 540 coordinates."""

import argparse
import json
import math
from collections import Counter, defaultdict
from pathlib import Path
from time import perf_counter

import cv2
import numpy as np

from src.image.kibo_hunt import special_kibo_markers


def compare(expected, found, radius=6):
    """Match nearest pairs once so duplicate detections also count as false positives."""
    pairs = sorted((math.dist(a, b), i, j) for i, a in enumerate(expected) for j, b in enumerate(found))
    matched, used = set(), set()
    for distance, i, j in pairs:
        if distance <= radius and i not in matched and j not in used:
            matched.add(i)
            used.add(j)
    return (
        len(matched),
        [p for i, p in enumerate(expected) if i not in matched],
        [p for j, p in enumerate(found) if j not in used],
    )


def evaluate(
    labels: Path,
    predictions: Path | None,
    image_root: Path | None = None,
    save_predictions: Path | None = None,
):
    truth = json.loads(labels.read_text(encoding="utf-8"))
    saved = json.loads(predictions.read_text(encoding="utf-8")) if predictions else None
    totals = defaultdict(Counter)
    recorded = {}
    elapsed = []
    for name, expected in truth.items():
        if saved is None:
            path = (image_root or labels.parent) / name
            frame = cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_COLOR)
            if frame is None:
                raise ValueError(f"Cannot decode {path}")
            start = perf_counter()
            found = list(special_kibo_markers(frame))
            elapsed.append((perf_counter() - start) * 1000)
        else:
            found = saved[name]
        if save_predictions is not None:
            recorded[name] = found
        hits, missed, extra = compare(expected, found)
        if missed or extra:
            print(name, "missed", missed, "extra", extra)
        totals[Path(name).parent].update(
            frames=1,
            hits=hits,
            missed=len(missed),
            extra=len(extra),
            positive_frames=bool(expected),
            detected_frames=bool(hits),
            false_alarm_frames=bool(extra),
            negative_frames=not expected,
            negative_alarm_frames=not expected and bool(extra),
        )
    for group, counts in totals.items():
        print(group, dict(counts))
    total = Counter()
    for counts in totals.values():
        total.update(counts)
    print("Total", dict(total))
    if len(elapsed) > 1:
        print("Warm CPU inference in ms (median, p95)", np.percentile(elapsed[1:], [50, 95]).round(2))
    if save_predictions is not None:
        save_predictions.write_text(json.dumps(recorded, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("labels", type=Path)
    parser.add_argument("--image-root", type=Path, help="Base directory for relative paths in the manifest")
    parser.add_argument("--predictions", type=Path, help="Score saved predictions instead of loading the model")
    parser.add_argument("--save-predictions", type=Path, help="Write the per-image detections for comparison")
    args = parser.parse_args()
    evaluate(args.labels, args.predictions, args.image_root, args.save_predictions)
