"""Compare the deployed ranked ONNX with all cells of the same PyTorch detection head."""

import argparse
import json
from pathlib import Path

import cv2
import numpy as np
import torch  # ty: ignore[import-not-found]
from ultralytics import YOLO  # ty: ignore[import-not-found]
from ultralytics.models.yolo.detect import DetectionValidator  # ty: ignore[import-not-found]
from ultralytics.utils.metrics import ap_per_class, box_iou  # ty: ignore[import-not-found]
from ultralytics.utils.nms import non_max_suppression  # ty: ignore[import-not-found]

from src.yolo.shiny_detector import _BadgeNetwork
from src.yolo.shiny_views import rect_size
from tools.prepare_shiny_data import read_image, read_json


def metrics(records, validator):
    tp, conf, targets = [], [], []
    for expected, rows in records:
        truth = torch.tensor(expected, dtype=torch.float32).reshape(-1, 4)
        boxes = torch.tensor(rows, dtype=torch.float32).reshape(-1, 5)
        labels, classes = torch.zeros(len(truth)), torch.zeros(len(boxes))
        tp.append(validator.match_predictions(classes, labels, box_iou(truth, boxes[:, :4])).numpy())
        conf.extend(boxes[:, 4].tolist())
        targets.extend(labels.tolist())
    _, _, p, r, f1, ap, *_ = ap_per_class(np.concatenate(tp), np.array(conf), np.zeros(len(conf)), np.array(targets))
    return {
        "precision": float(p[0]),
        "recall": float(r[0]),
        "f1": float(f1[0]),
        "mAP50": float(ap[0, 0]),
        "mAP50-95": float(ap.mean()),
        "images": len(records),
        "targets": len(targets),
    }


@torch.inference_mode()
def validate(dataset, checkpoint, onnx, threshold, output):
    cv2.setNumThreads(1)
    torch.set_num_threads(3)
    model = YOLO(checkpoint).model.float().eval()
    model.end2end = False
    model.fuse()
    nets = {}
    records = {"pytorch": [], "onnx": []}
    changed, observations = [], []
    max_xy, max_conf = 0.0, 0.0
    validator = DetectionValidator(save_dir=output, args={"plots": False})
    for row in read_json(dataset / "samples.json"):
        if row["split"] != "val":
            continue
        image = read_image(dataset / "images/val" / (row["id"] + ".png"))
        h, w = image.shape[:2]
        size = rect_size(w, h)
        if size not in nets:
            nets[size] = _BadgeNetwork(weights=str(onnx), input_size=size, cpu_threads=3)
        net = nets[size]
        blob, (top, left) = net._preprocess(image)
        raw = model(torch.from_numpy(blob))[0]
        reference = non_max_suppression(raw, conf_thres=0.001, iou_thres=0.45, max_det=300)[0][:, :5].numpy()
        reference[:, [0, 2]] = (reference[:, [0, 2]] - left).clip(0, w)
        reference[:, [1, 3]] = (reference[:, [1, 3]] - top).clip(0, h)
        reference = reference[(reference[:, 2] > reference[:, 0]) & (reference[:, 3] > reference[:, 1])]
        deployed = np.array(net.boxes(image, 0.001)).reshape(-1, 5)
        records["pytorch"].append((row["boxes"], reference.tolist()))
        records["onnx"].append((row["boxes"], deployed.tolist()))
        a, b = reference[reference[:, 4] >= threshold], deployed[deployed[:, 4] >= threshold]
        if len(a) != len(b):
            changed.append(row["id"])
        elif len(a):
            # Stable sort spatially for tied confidence values.
            diff = np.abs(a[a[:, 0].argsort()] - b[b[:, 0].argsort()])
            max_xy = max(max_xy, float(diff[:, :4].max()))
            max_conf = max(max_conf, float(diff[:, 4].max()))
            if diff[:, :4].max() > 0.1 or diff[:, 4].max() > 0.001:
                changed.append(row["id"])
        observations.append(
            {"id": row["id"], "truth": row["boxes"], "onnx": deployed.tolist(), "pytorch": reference.tolist()}
        )
    report = {k: metrics(v, validator) for k, v in records.items()}
    report.update(threshold=threshold, changed_images=changed, max_pixel_error=max_xy, max_score_error=max_conf)
    (output / "boxes.json").write_text(json.dumps(observations), encoding="utf-8")
    (output / "metrics.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(report)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("dataset", type=Path)
    p.add_argument("checkpoint", type=Path)
    p.add_argument("onnx", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--threshold", type=float, required=True)
    args = p.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    validate(args.dataset, args.checkpoint, args.onnx, args.threshold, args.output)
