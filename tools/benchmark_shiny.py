"""Calibrate on reviewed validation frames, score held-out replays and time the game entry point."""

import argparse
import importlib.util
import json
import math
import sys
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from time import perf_counter_ns
from unittest.mock import patch

import cv2
import numpy as np

from src.yolo.shiny_detector import FIELD_CONFIDENCE, MINIMAP_CONFIDENCE, ShinyDetector
from src.yolo.shiny_views import ShinyLayout
from tools.evaluate_shiny import compare


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def legacy_module(stack, name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load archived module {path}")
    module = importlib.util.module_from_spec(spec)
    stack.enter_context(patch.dict(sys.modules, {name: module}))
    spec.loader.exec_module(module)
    return module


def detector(args, stack):
    if args.baseline:
        root = args.archive / "baseline/src"
        legacy_module(stack, "src.yolo.models", root / "yolo/models.py")
        legacy = legacy_module(stack, "shiny_worktree_baseline", root / "image/kibo_hunt.py")
        return lambda frame, _m, _f: legacy.special_kibo_badges(frame)
    if args.square_field:
        stack.enter_context(patch("src.yolo.shiny_detector.rect_size", return_value=(960, 960)))
    model = ShinyDetector(args.minimap, args.field)
    stack.callback(model.release)
    if args.time_view:
        minimap = args.time_view == "minimap"

        def run_view(frame, map_conf, field_conf):
            layout = ShinyLayout(frame.shape[1], frame.shape[0])
            image = layout.minimap_view(frame) if minimap else layout.field_view(frame)
            return model._scan(layout, image, minimap, map_conf if minimap else field_conf)

        return run_view
    return model.badges


def frame_at(archive, name):
    image = cv2.imdecode(np.fromfile(archive / name, np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise OSError(name)
    return image


def score(rows, predictions, thresholds):
    total = Counter()
    errors = []
    for row in rows:
        counts = Counter()
        misses, extras = {}, {}
        expected_all, found_all = [], []
        for region, points in row["truth"].items():
            found = [(x, y) for x, y, conf in predictions[row["path"]][region] if conf >= thresholds[region]]
            expected_all.extend(points)
            found_all.extend(found)
            hits, missed, extra = compare(points, found)
            extra = [p for p in extra if all(math.dist(p, ign) > 6 for ign in row["ignore"])]
            counts.update({region + "_tp": hits, region + "_fn": len(missed), region + "_fp": len(extra)})
            if missed:
                misses[region] = missed
            if extra:
                extras[region] = extra
        hits, missed, extra = compare(expected_all, found_all)
        counts.update(
            any_tp=hits,
            any_fn=len(missed),
            any_fp=sum(all(math.dist(p, ign) > 6 for ign in row["ignore"]) for p in extra),
        )
        clear = any(row["truth"].values())
        counts.update(
            frames=1,
            positives=int(clear),
            negatives=int(not clear),
            negative_alerts=int(not clear and bool(extras)),
            detected_positive_frames=int(bool(counts["map_tp"] or counts["field_tp"])),
        )
        total.update(counts)
        if misses or extras:
            errors.append({"source": row["source"], "path": row["path"], "missed": misses, "extra": extras})
    return dict(total), errors


def calibrate(rows, predictions):
    curve = {}
    for i in range(1, 100):
        threshold = i / 100
        curve[threshold] = score(rows, predictions, {"map": threshold, "field": threshold})[0]
    selected = {}
    for region in ("map", "field"):
        # Prefer no false pauses, then the most detections. Centre the tied plateau.
        rank = {t: (v[region + "_fp"], -v[region + "_tp"]) for t, v in curve.items()}
        best = min(rank.values())
        choices = [t for t, key in rank.items() if key == best]
        selected[region] = choices[(len(choices) - 1) // 2]
    return selected, curve


def disjoint_views(sets, integrity):
    """Remove an exactly repeated training view while keeping the other view of the same frame."""
    result = {}
    for group, rows in sets.items():
        duplicates = {(r["path"], r["view"]) for r in integrity["identical_replay_views"].get(group, [])}
        unique = []
        for row in rows:
            truth = {kind: pts for kind, pts in row["truth"].items() if (row["path"], kind) not in duplicates}
            if truth:
                unique.append(dict(row, truth=truth))
        result[group] = unique
    return result


def benchmark(archive, sets, run, thresholds, rounds, channels):
    # Sample the same ordered frames for each detector.
    samples = []
    for group in ("validation", "external", "historical", "arrows", "patrol"):
        rows = sets[group]
        for i in np.linspace(0, len(rows) - 1, 10, dtype=int):
            raw = frame_at(archive, rows[i]["path"])
            frame = cv2.resize(raw, (1920, 1080), interpolation=cv2.INTER_LINEAR)
            samples.append(cv2.cvtColor(frame, cv2.COLOR_BGR2BGRA) if channels == 4 else frame)
    elapsed = []
    m, f = thresholds["map"], thresholds["field"]
    for image in samples[:10]:
        list(run(image, m, f))
    for _ in range(rounds):
        for image in samples:
            start = perf_counter_ns()
            list(run(image, m, f))
            elapsed.append((perf_counter_ns() - start) / 1e6)
    return {
        "samples": len(elapsed),
        "median_ms": float(np.median(elapsed)),
        "p95_ms": float(np.percentile(elapsed, 95)),
        "mean_ms": float(np.mean(elapsed)),
        "raw_ms": elapsed,
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("archive", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--baseline", action="store_true", help="Run the archived detector and weights with OpenVINO")
    p.add_argument("--minimap", type=Path, default=Path("assets/models/yolo/shiny_minimap.onnx"))
    p.add_argument("--field", type=Path, default=Path("assets/models/yolo/shiny_field.onnx"))
    p.add_argument("--groups", nargs="+", help="Replay groups to score")
    selection = p.add_mutually_exclusive_group()
    selection.add_argument("--thresholds", type=float, nargs=2, metavar=("MAP", "FIELD"))
    selection.add_argument(
        "--calibrate", action="store_true", help="Sweep labelled validation frames instead of using release thresholds"
    )
    p.add_argument("--timing", type=int, default=0, help="Time this many 50-frame passes without running calibration")
    p.add_argument("--channels", type=int, choices=(3, 4), default=3)
    p.add_argument("--time-view", choices=("minimap", "field"), help="Measure just one specialist from the full frame")
    p.add_argument("--square-field", action="store_true", help="Pad to 960 square for a same-weights ablation")
    p.add_argument("--predictions", type=Path, help="Rescore saved detections without running the detector")
    args = p.parse_args()
    if args.time_view and (not args.timing or args.baseline):
        p.error("--time-view needs --timing for the dual-model detector")
    args.output.mkdir(parents=True, exist_ok=True)
    sets = read(args.archive / "replay.json")
    if args.groups:
        sets = {g: sets[g] for g in args.groups}
    cv2.setNumThreads(1)
    thresholds = (
        None
        if args.calibrate
        else dict(zip(("map", "field"), args.thresholds or (MINIMAP_CONFIDENCE, FIELD_CONFIDENCE), strict=True))
    )
    if args.calibrate and "validation" not in sets:
        p.error("--calibrate requires the validation group")
    with ExitStack() as stack:
        run = detector(args, stack) if not args.predictions else None
        if args.timing:
            if thresholds is None or run is None:
                p.error("--timing requires fixed thresholds and a detector")
            speed = benchmark(args.archive, sets, run, thresholds, args.timing, args.channels)
            write(args.output / "latency.json", speed)
            print({k: v for k, v in speed.items() if k != "raw_ms"})
            return
        predictions = read(args.predictions) if args.predictions else {}
        # Keep the usual sweep range, including explicitly requested lower cutoffs.
        floor = min(0.005, *thresholds.values()) if thresholds else 0.005
        for group, rows in sets.items():
            for row in rows:
                name = row["path"]
                if name not in predictions:
                    if run is None:
                        raise ValueError(f"Missing saved prediction for {name}")
                    frame = frame_at(args.archive, name)
                    hits = {"field": [], "map": []}
                    for badge in run(frame, floor, floor):
                        hits["map" if badge.minimap else "field"].append([*badge.right_ear(), badge.confidence])
                    predictions[name] = hits
            print(group, len(rows), flush=True)
    if not args.predictions:
        write(args.output / "predictions.json", predictions)
    if args.baseline:
        thresholds = {"map": 0, "field": 0}
    audit = args.archive / "integrity.json"
    unique_sets = disjoint_views(sets, read(audit)) if audit.exists() else sets
    if thresholds is None:
        thresholds, curve = calibrate(unique_sets["validation"], predictions)
        write(args.output / "threshold_sweep.json", curve)
    summary, errors = {}, {}
    for group, rows in sets.items():
        summary[group], errors[group] = score(rows, predictions, thresholds)
    write(args.output / "scores.json", {"thresholds": thresholds, "groups": summary})
    if audit.exists():
        write(
            args.output / "disjoint_scores.json",
            {g: score(r, predictions, thresholds)[0] for g, r in unique_sets.items()},
        )
    write(args.output / "errors.json", errors)
    print(thresholds, summary, flush=True)


if __name__ == "__main__":
    main()
