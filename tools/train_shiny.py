"""Train, validate and export a dedicated YOLO26n shiny badge detector."""

import argparse
import csv
import hashlib
import json
import shutil
from pathlib import Path

import cv2
import numpy as np
import onnx  # ty: ignore[import-not-found]
import torch  # ty: ignore[import-not-found]
import yaml
from torch import nn  # ty: ignore[import-not-found]
from ultralytics import YOLO  # ty: ignore[import-not-found]
from ultralytics.data import YOLODataset  # ty: ignore[import-not-found]
from ultralytics.models.yolo.detect import DetectionTrainer, DetectionValidator  # ty: ignore[import-not-found]
from ultralytics.utils import ROOT  # ty: ignore[import-not-found]

from src.yolo.shiny_views import ShinyLayout

DEFAULT_FIELD_HEAD = "p3"
YOLO26N_COCO_SHA256 = "9b09cc8bf347f0fc8a5f7657480587f25db09b34bf33b0652110fb03a8ad4fef"


def validation_dataset(args, data, path, batch):
    # The stock validator adds an extra half stride even on an already aligned dimension.
    # Match batch-one rect inference exactly for each group of equal aspect ratio.
    return YOLODataset(
        img_path=path,
        imgsz=args.imgsz,
        batch_size=batch,
        augment=False,
        hyp=args,
        data=data,
        rect=True,
        stride=32,
        pad=0,
        cache=args.cache,
        task="detect",
    )


class ShinyTrainer(DetectionTrainer):
    def build_dataset(self, img_path, mode="train", batch=None):
        if mode == "val":
            return validation_dataset(self.args, self.data, img_path, batch)
        return super().build_dataset(img_path, mode=mode, batch=batch)


class ShinyValidator(DetectionValidator):
    def build_dataset(self, img_path, mode="val", batch=None):
        return validation_dataset(self.args, self.data, img_path, batch)


class OriginalTrainer(DetectionTrainer):
    """Use only stride padding and tensor formatting, including for training."""

    def build_dataset(self, img_path, mode="train", batch=None):
        # Ultralytics hashes paths and total byte count, so equal-length edits can
        # reuse stale boxes even with cache="ram". Rebuild only this split's index.
        (Path(img_path).parents[1] / "labels" / f"{mode}.cache").unlink(missing_ok=True)
        return validation_dataset(self.args, self.data, img_path, batch)


def verify_originals(archive, region):
    """Check the reviewed labels and pixels against the source screenshots before training."""
    data = yaml.safe_load((archive / region / "data.yaml").read_text(encoding="utf-8"))
    if data.get("path") or data["train"] != "images/train" or data["val"] != "images/val":
        raise ValueError("Dataset paths must refer to the reviewed images/train and images/val folders")
    if "test" in data and data["test"] != "images/test":
        raise ValueError("Test data must refer to the reviewed images/test folder")
    with (archive / "manifest.csv").open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    for row in rows:
        if row["split"] not in ("train", "val", "test"):
            raise ValueError(f"Unknown split: {row['split']}")
    for key in ("sha256", "group", "pixels"):
        owners = {}
        for row in rows:
            split = owners.setdefault(row[key], row["split"])
            if split != row["split"]:
                raise ValueError(f"Shared {key} across {split} and {row['split']}")
    seen = set()
    for row in rows:
        if row["view"] != region:
            continue
        image = archive / row["image"]
        if image.parent != archive / region / "images" / row["split"] or image in seen:
            raise ValueError(f"Invalid or duplicate view: {image}")
        seen.add(image)
        source = Path(row["source"]).read_bytes()
        if hashlib.sha256(source).hexdigest() != row["sha256"]:
            raise ValueError(f"Source changed: {row['source']}")
        frame = cv2.imdecode(np.frombuffer(source, np.uint8), cv2.IMREAD_COLOR)
        if frame is None:
            raise ValueError(f"Cannot decode screenshot: {row['source']}")
        layout = ShinyLayout(frame.shape[1], frame.shape[0])
        view = layout.minimap_view(frame) if region == "minimap" else layout.field_view(frame)
        actual = cv2.imdecode(np.frombuffer(image.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
        if actual is None:
            raise ValueError(f"Cannot decode training view: {image}")
        if not np.array_equal(view, actual) or hashlib.sha256(actual).hexdigest() != row["pixels"]:
            raise ValueError(f"View differs from runtime preprocessing: {image}")
        label = archive / region / "labels" / row["split"] / image.with_suffix(".txt").name
        expected = [[0, *box] for box in json.loads(row["boxes"])]
        labels = [list(map(float, line.split())) for line in label.read_text().splitlines() if line.strip()]
        if len(labels) != len(expected) or not np.allclose(labels, expected, atol=1e-9, rtol=0):
            raise ValueError(f"Labels differ from review: {label}")
    files = {path for path in (archive / region / "images").rglob("*") if path.is_file()}
    if not seen or seen != files:
        raise ValueError("Image inventory differs from review manifest")


def train_originals(args):
    region = args.region
    archive = args.archive.resolve()
    output = archive / "runs" / (args.name or f"{region}_full")
    if hashlib.sha256(args.weights.read_bytes()).hexdigest() != YOLO26N_COCO_SHA256:
        raise ValueError("Use the original yolo26n.pt checkpoint recorded for this dataset")
    model = YOLO(args.weights.resolve(), task="detect")
    if model.model.stride.tolist() != [8, 16, 32] or not model.model.end2end or len(model.names) != 80:
        raise ValueError("Expected the original YOLO26n COCO checkpoint")
    verify_originals(archive, region)
    output.mkdir(parents=True, exist_ok=False)
    size, batch, epochs = (256, 32, 55) if region == "minimap" else (960, 6, 40)
    model.train(
        trainer=OriginalTrainer,
        data=str(archive / region / "data.yaml"),
        imgsz=size,
        rect=True,
        epochs=args.epochs or epochs,
        batch=args.batch or batch,
        device=args.device,
        workers=0,
        cache="ram",
        optimizer="AdamW",
        lr0=args.lr if args.lr is not None else 0.001,
        nbs=32,
        warmup_epochs=2,
        warmup_bias_lr=0,
        seed=args.seed if args.seed is not None else 1212,
        amp=args.device != "cpu",
        mosaic=0,
        close_mosaic=0,
        fliplr=0,
        translate=0,
        scale=0,
        hsv_h=0,
        hsv_s=0,
        hsv_v=0,
        erasing=0,
        auto_augment=None,
        patience=args.patience or 13,
        project=str(output.parent),
        name=output.name,
        exist_ok=True,
    )
    export(output / "weights/best.pt", region, output / "end2end.onnx", max_det=300)


def build_model(region, output, weights, field_head=DEFAULT_FIELD_HEAD):
    base = yaml.safe_load((ROOT / "cfg/models/26/yolo26.yaml").read_text(encoding="utf-8"))
    head: list[list] = [[-1, 1, "Conv", [64, 1, 1]]]
    if region == "field" and field_head == "p2":
        head += [[-1, 1, "nn.Upsample", [None, 2, "nearest"]], [[-1, 2], 1, "Concat", [1]], [-1, 1, "Conv", [64, 1, 1]]]
    # Retain the official nano P1-P3 feature extractor. Predict at just one spatial scale.
    config = {
        "nc": 1,
        "scales": {"n": base["scales"]["n"]},
        "end2end": True,
        "reg_max": base["reg_max"],
        "backbone": base["backbone"][:5],
        "head": [*head, [[-1], 1, "Detect", ["nc"]]],
    }
    path = output / f"yolo26n-{region}.yaml"
    path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return YOLO(path, task="detect").load(str(weights))


class RankedBadges(nn.Module):
    """YOLO26 single-class, single-stride head; decode only the highest-scoring cells."""

    def __init__(self, head, end2end):
        super().__init__()
        if head.nc != 1 or head.nl != 1 or head.reg_max != 1:
            raise ValueError("Ranked badge export needs a single class, stride and regression bin")
        self.i, self.f, self.type = head.i, head.f, head.type
        self.box = (head.one2one_cv2 if end2end else head.cv2)[0]
        self.score = (head.one2one_cv3 if end2end else head.cv3)[0]
        self.stride = float(head.stride[0])
        self.count = 16 if end2end else 64

    def forward(self, features):
        x = features[0]
        logits, cells = self.score(x).flatten(2).topk(self.count, dim=2)
        left, top, right, bottom = self.box(x).flatten(2).gather(2, cells.expand(-1, 4, -1)).unbind(1)
        index = cells[:, 0]
        cx, cy = (index % x.shape[3]).float() + 0.5, (index // x.shape[3]).float() + 0.5
        return torch.stack(
            (
                (cx - left) * self.stride,
                (cy - top) * self.stride,
                (cx + right) * self.stride,
                (cy + bottom) * self.stride,
                logits[:, 0].sigmoid(),
                torch.zeros_like(left),
            ),
            dim=-1,
        )


def export(checkpoint, region, destination, end2end=True, ranked=False, *, expected_stride=None, max_det=16):
    # The minimap is always square. Keep field spatial dimensions open for non-16:9 clients.
    model = checkpoint if isinstance(checkpoint, YOLO) else YOLO(checkpoint, task="detect")
    if expected_stride is not None and list(model.model.stride) != [expected_stride]:
        raise ValueError(f"Requested stride {expected_stride}, checkpoint has {model.model.stride.tolist()}")
    if ranked:
        model.model.end2end = end2end
        net = model.model.float().eval().fuse()
        net.model[-1] = RankedBadges(net.model[-1], end2end)
        size = (544, 960) if region == "field" else (256, 256)
        torch.onnx.export(
            net,
            torch.zeros(1, 3, *size),
            str(destination),
            input_names=["images"],
            output_names=["detections"],
            opset_version=17,
            dynamo=False,
            dynamic_axes={"images": {2: "height", 3: "width"}} if region == "field" else None,
        )
        onnx.checker.check_model(str(destination))
        return
    file = model.export(
        format="onnx",
        imgsz=(544, 960) if region == "field" else 256,
        device="cpu",
        dynamic=region == "field",
        end2end=end2end,
        max_det=max_det,
        nms=False,
        simplify=False,
        opset=17,
    )
    graph = onnx.load(file)
    onnx.checker.check_model(graph)
    shutil.copyfile(file, destination)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("archive", type=Path)
    p.add_argument("region", choices=("minimap", "field"))
    p.add_argument("--weights", type=Path, required=True, help="YOLO26n COCO weights, or a specialized checkpoint")
    p.add_argument(
        "--field-head",
        choices=("p2", "p3"),
        help=f"Field detection level (new training: {DEFAULT_FIELD_HEAD}; fine-tuning and export: checkpoint level)",
    )
    p.add_argument("--name", help="New run directory name")
    p.add_argument("--dataset", type=Path, help="Alternative data.yaml for a refinement run")
    p.add_argument("--epochs", type=int)
    p.add_argument("--batch", type=int)
    p.add_argument("--lr", type=float)
    p.add_argument("--seed", type=int)
    p.add_argument("--patience", type=int)
    p.add_argument("--full", action="store_true", help="Full YOLO26n on reviewed original screenshots only")
    p.add_argument("--device", default="0" if torch.cuda.is_available() else "cpu")
    p.add_argument("--finetune", action="store_true", help="Start from a trained model with the same architecture")
    p.add_argument("--export-only", action="store_true")
    p.add_argument("--one-to-many", action="store_true", help="Export the dense head for accuracy comparison")
    p.add_argument("--ranked", action="store_true", help="Select scores before decoding box coordinates")
    args = p.parse_args()
    if args.full:
        if any((args.finetune, args.export_only, args.ranked, args.one_to_many, args.field_head, args.dataset)):
            p.error("--full takes a reviewed archive and the original COCO checkpoint")
        return train_originals(args)
    region = args.region
    if args.field_head is not None and region != "field":
        p.error("--field-head applies only to the field model")
    checkpoint = args.weights.resolve()
    model = YOLO(checkpoint, task="detect") if args.finetune or args.export_only else None
    field_head = args.field_head or DEFAULT_FIELD_HEAD
    if region == "field" and args.field_head is None and model is not None:
        field_head = "p2" if model.model.stride.tolist() == [4] else "p3"
    stride = 4 if region == "field" and field_head == "p2" else 8
    archive = args.archive.resolve()
    default_name = "field_p3" if region == "field" and field_head == "p3" else region
    output = archive / "runs" / (args.name or default_name)
    output.mkdir(parents=True, exist_ok=args.export_only)
    size = 256 if region == "minimap" else 960
    batch = args.batch or (32 if region == "minimap" else 8)
    data = str(args.dataset.resolve() if args.dataset else archive / region / "data.yaml")
    if not args.export_only:
        if model is None:
            model = build_model(region, output, checkpoint, field_head)
        end2end = bool(model.model.end2end)
        if not end2end or list(model.model.stride) != [stride]:
            raise ValueError(f"Unexpected detection architecture: {model.model.stride}")
        model.train(
            trainer=ShinyTrainer,
            data=data,
            imgsz=size,
            rect=False,
            epochs=args.epochs or 36,
            batch=batch,
            device=args.device,
            workers=0,
            cache="ram",
            optimizer="AdamW",
            lr0=args.lr if args.lr is not None else 0.0015,
            nbs=16,
            warmup_epochs=1.5,
            cos_lr=True,
            seed=args.seed if args.seed is not None else 20261211,
            deterministic=True,
            amp=args.device != "cpu",
            mosaic=0,
            close_mosaic=0,
            fliplr=0,
            translate=0.08,
            scale=0.12,
            hsv_h=0.012,
            hsv_s=0.22,
            hsv_v=0.25,
            patience=args.patience or 12,
            plots=False,
            project=str(output.parent),
            name=output.name,
            exist_ok=True,
            end2end=True,
            max_det=16,
        )
        checkpoint = output / "weights/best.pt"
        scores = YOLO(checkpoint).val(
            validator=ShinyValidator,
            data=data,
            imgsz=size,
            rect=True,
            batch=batch,
            device=args.device,
            workers=0,
            end2end=True,
            max_det=16,
            plots=True,
            project=str(output),
            name="validation",
        )
        (output / "validation.json").write_text(
            json.dumps({"metrics": scores.results_dict, "speed": scores.speed}, indent=2), encoding="utf-8"
        )
    suffix = "dense" if args.one_to_many else "end2end"
    export(
        model if args.export_only else checkpoint,
        region,
        output / (("ranked_" if args.ranked else "") + suffix + ".onnx"),
        not args.one_to_many,
        args.ranked,
        expected_stride=stride,
    )


if __name__ == "__main__":
    main()
