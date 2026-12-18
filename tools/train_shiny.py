"""Train an optional single-badge classifier for field and minimap badge candidates."""

import argparse
import csv
import hashlib
import json
import math
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from itertools import batched
from pathlib import Path

import cv2
import numpy as np

from src.image.shiny_appearance import chip_at, colour_peaks
from src.image.shiny_views import ShinyLayout


def _check_layout(archive, region):
    import yaml

    data = yaml.safe_load((archive / region / "data.yaml").read_text(encoding="utf-8"))
    if data.get("path") or data["train"] != "images/train" or data["val"] != "images/val":
        raise ValueError("Dataset paths must refer to the reviewed images/train and images/val folders")
    if "test" in data and data["test"] != "images/test":
        raise ValueError("Test data must refer to the reviewed images/test folder")


def reviewed_views(archive, region):
    """Verify original frames and runtime pixels. Also verify exported labels when supplied."""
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
    exported = bool(rows and "image" in rows[0])
    if exported:
        _check_layout(archive, region)

    def decode(row):
        boxes = json.loads(row["boxes"])
        for box in boxes:
            if len(box) != 4 or any(not 0 < v <= 1 for v in box):
                raise ValueError(f"Invalid badge box: {box}")
        source = Path(row["source"]).read_bytes()
        if hashlib.sha256(source).hexdigest() != row["sha256"]:
            raise ValueError(f"Source changed: {row['source']}")
        frame = cv2.imdecode(np.frombuffer(source, np.uint8), cv2.IMREAD_COLOR)
        if frame is None:
            raise ValueError(f"Cannot decode screenshot: {row['source']}")
        layout = ShinyLayout(frame.shape[1], frame.shape[0])
        view = layout.minimap_view(frame) if region == "minimap" else layout.field_view(frame)
        if hashlib.sha256(view.tobytes()).hexdigest() != row["pixels"]:
            raise ValueError(f"View differs from runtime preprocessing: {row['source']}")
        return row, view

    seen = set()
    with ThreadPoolExecutor(max_workers=4) as workers:
        for batch in batched((r for r in rows if r["view"] == region), 16):
            for row, view in workers.map(decode, batch):
                if not exported:
                    if row["pixels"] in seen:
                        raise ValueError(f"Duplicate training view: {row['source']}")
                    seen.add(row["pixels"])
                    yield row, view
                    continue
                image = archive / row["image"]
                if image.parent != archive / region / "images" / row["split"] or image in seen:
                    raise ValueError(f"Invalid or duplicate view: {image}")
                seen.add(image)
                actual = cv2.imdecode(np.frombuffer(image.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
                if actual is None:
                    raise ValueError(f"Cannot decode training view: {image}")
                if not np.array_equal(view, actual):
                    raise ValueError(f"View differs from runtime preprocessing: {image}")
                label = archive / region / "labels" / row["split"] / image.with_suffix(".txt").name
                expected = [[0, *box] for box in json.loads(row["boxes"])]
                labels = [list(map(float, line.split())) for line in label.read_text().splitlines() if line.strip()]
                if len(labels) != len(expected) or not np.allclose(labels, expected, atol=1e-9, rtol=0):
                    raise ValueError(f"Labels differ from review: {label}")
                yield row, actual
    if not exported:
        if not seen:
            raise ValueError(f"No {region} views in manifest")
        return
    files = {path for path in (archive / region / "images").rglob("*") if path.is_file()}
    if not seen or seen != files:
        raise ValueError("Image inventory differs from review manifest")


def verify_originals(archive, region):
    for _ in reviewed_views(archive, region):
        pass


def target_class(peak, centres, minimap):
    """Do not label an ambiguous second peak on the edge of a real badge as background."""
    distance = min((math.dist((peak.x + 0.5, peak.y + 0.5), p) for p in centres), default=math.inf)
    if distance <= (8 if minimap else 6):
        return 1
    if distance > (18 if minimap else 14):
        return 0
    return None


def dataset_views(minimap_dataset: Path, field_dataset: Path):
    """Isolate held-out sources across both views, even for separate manifests."""
    datasets = (("field", field_dataset), ("minimap", minimap_dataset))
    held_out = []
    for region, archive in datasets:
        with (archive / "manifest.csv").open(encoding="utf-8-sig", newline="") as stream:
            held_out.extend(r for r in csv.DictReader(stream) if r["view"] == region and r["split"] != "train")
    groups = {r["group"] for r in held_out}
    pixels = {r["pixels"] for r in held_out}
    sources = {r["sha256"] for r in held_out}
    for region, archive in datasets:
        for row, image in reviewed_views(archive, region):
            if row["split"] == "test":
                continue
            if row["split"] == "train":
                if row["pixels"] in pixels:
                    raise ValueError("Shared training and evaluation pixels")
                if row["group"] in groups or row["sha256"] in sources:
                    continue
            boxes = json.loads(row["boxes"])
            # An unlabelled neighbour must never become a hard negative.
            if len(boxes) <= 1:
                yield row, image, boxes


def mine(minimap_dataset: Path, field_dataset: Path):
    crops, labels, views, splits = [], [], [], []
    for row, image, boxes in dataset_views(minimap_dataset, field_dataset):
        minimap = row["view"] == "minimap"
        h, w = image.shape[:2]
        centres = [(x * w, y * h) for x, y, _, _ in boxes]
        # Sample below the runtime correlation cutoff. Only the best aligned
        # peak can be positive. Ignore weaker peaks on the same badge.
        peaks = sorted(colour_peaks(image, minimap, cutoff=0.55), key=lambda p: -p.similarity)
        positive = False
        negatives = 0
        for peak in peaks:
            label = target_class(peak, centres, minimap)
            if label == 1:
                if positive:
                    continue
                positive = True
            elif label == 0 and negatives < 12:
                negatives += 1
            else:
                continue
            crops.append(chip_at(image, peak))
            labels.append(label)
            views.append(minimap)
            splits.append(row["split"])
    print("Candidates", Counter(zip(splits, views, labels, strict=True)))
    return np.stack(crops), np.asarray(labels), np.asarray(views), np.asarray(splits)


def samples(data, split):
    crops, labels, _, splits = data
    positives = crops[(splits == split) & (labels == 1)]
    negatives = crops[(splits == split) & (labels == 0)]
    if not len(positives) or not len(negatives):
        raise ValueError(f"Not enough positive or negative samples for {split}")
    return positives, negatives


def make_model():
    from torch import cat, nn  # ty: ignore[import-not-found]

    class BadgeClassifier(nn.Module):
        def __init__(self):
            super().__init__()
            layers = []
            channels = 3
            for width, stride in ((12, 1), (16, 2), (24, 2), (32, 2), (32, 1)):
                layers.extend(
                    (
                        nn.Conv2d(channels, width, 3, stride, 1, bias=False),
                        nn.BatchNorm2d(width),
                        nn.ReLU(),
                    )
                )
                channels = width
            self.body = nn.Sequential(
                *layers, nn.AvgPool2d(2, stride=1), nn.Flatten(), nn.Dropout(0.1), nn.Linear(128, 1)
            )

        def forward(self, image):
            # Ignore distance text, adjacent HUD and the scene outside the badge.
            image = image[:, :, 5:28, 5:28]
            b, g, r = image[:, 0:1], image[:, 1:2], image[:, 2:3]
            colours = cat(((b - g) * 0.016, (b - r) * 0.016, (b - 165) * 0.012), 1)
            # Keep one logit per crop in the exported [N, 1] output.
            return self.body(colours)

    return BadgeClassifier()


def train(data, output: Path, seed=946, epochs=24, device=None):
    import torch  # ty: ignore[import-not-found]
    import torch.nn.functional as functional  # ty: ignore[import-not-found]

    from tools.validate_shiny_export import validate

    if device is None:
        device = "cuda" if torch.cuda.is_available() else "cpu"
    torch.manual_seed(seed)
    torch.set_num_threads(4)
    torch.backends.cudnn.allow_tf32 = True
    model = make_model().to(device=device, memory_format=torch.channels_last)

    def tensor(crops):
        return torch.from_numpy(crops).to(device).permute(0, 3, 1, 2).float()

    positives, negatives = (tensor(x) for x in samples(data, "train"))
    val_pos, val_neg = samples(data, "val")
    validation = tensor(np.concatenate([val_pos, val_neg]))
    steps = 36
    optimizer = torch.optim.AdamW(model.parameters(), lr=0.002, weight_decay=0.01)
    scheduler = torch.optim.lr_scheduler.OneCycleLR(
        optimizer, 0.0025, epochs=epochs, steps_per_epoch=steps, pct_start=0.13
    )
    targets = torch.tensor([1.0] * 80 + [0.0] * 176, device=device)
    for epoch in range(epochs):
        model.train()
        for _ in range(steps):
            x = torch.cat(
                [
                    positives[torch.randint(len(positives), (80,), device=device)],
                    negatives[torch.randint(len(negatives), (176,), device=device)],
                ]
            )
            # Registration, exposure and colour jitter on both classes.
            jitter = torch.rand(256, 5, device=device)
            transform = torch.zeros(256, 2, 3, device=device)
            transform[:, 0, 0] = transform[:, 1, 1] = 0.94 + 0.12 * jitter[:, 0]
            transform[:, :, 2] = (jitter[:, 1:3] - 0.5) * 0.10
            grid = functional.affine_grid(transform, list(x.shape), align_corners=False)
            x = functional.grid_sample(x, grid, padding_mode="border", align_corners=False)
            x = x * (0.86 + 0.27 * jitter[:, 3, None, None, None]) + (jitter[:, 4, None, None, None] - 0.4) * 38
            x = x + (torch.rand(256, 3, 1, 1, device=device) - 0.5) * 12
            x = x.clamp_(0, 255).contiguous(memory_format=torch.channels_last)
            optimizer.zero_grad(set_to_none=True)
            loss = functional.binary_cross_entropy_with_logits(model(x).flatten(), targets)
            loss.backward()
            optimizer.step()
            scheduler.step()
        if (epoch + 1) % 4 == 0 or epoch + 1 == epochs:
            model.eval()
            with torch.no_grad():
                scores = torch.cat([model(batch) for batch in validation.split(256)]).sigmoid()
            hits = scores >= 0.99
            print(
                f"Epoch {epoch + 1}, TP {int(hits[: len(val_pos)].sum())}/{len(val_pos)}, FP {int(hits[len(val_pos) :].sum())}/{len(val_neg)}"
            )

    model = model.eval().cpu()
    output.parent.mkdir(parents=True, exist_ok=True)
    torch.onnx.export(
        model,
        (torch.zeros(1, 3, 33, 33),),
        str(output),
        dynamo=False,
        opset_version=17,
        input_names=["image"],
        output_names=["logit"],
        dynamic_axes={"image": {0: "batch"}, "logit": {0: "batch"}},
    )
    validate(output, np.concatenate([val_pos, val_neg]), model)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("minimap_dataset", type=Path)
    parser.add_argument("field_dataset", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--seed", type=int, default=946)
    parser.add_argument("--epochs", type=int, default=24)
    parser.add_argument("--device", choices=("cpu", "cuda"))
    args = parser.parse_args()
    cv2.setNumThreads(1)
    data = mine(args.minimap_dataset, args.field_dataset)
    train(data, args.output, args.seed, args.epochs, args.device)


if __name__ == "__main__":
    main()
