"""Train the dense shiny badge detector on reviewed BGR patches. See docs/dev/shiny.md."""

import argparse
from pathlib import Path

import numpy as np

# Only the optional train group installs PyTorch.
import torch  # ty: ignore[import-not-found]
from torch import nn  # ty: ignore[import-not-found]
from torch.nn import functional as F  # ty: ignore[import-not-found]


def detector():
    layers = []
    channels = 3
    # Dilated stages expand the receptive field to 55 x 55 px at stride 4 so
    # each prediction sees the full badge silhouette and its immediate surround.
    for width, stride, dilation in (
        (16, 2, 1),
        (24, 2, 1),
        (32, 1, 1),
        (40, 1, 1),
        (40, 1, 2),
        (48, 1, 2),
    ):
        layers.extend(
            (
                nn.Conv2d(channels, width, 3, stride, dilation, dilation=dilation, bias=False),
                nn.BatchNorm2d(width),
                nn.ReLU(),
            )
        )
        channels = width
    return nn.Sequential(*layers, nn.Conv2d(channels, 1, 1))


def sample(patches, count):
    indices = torch.randint(len(patches), (count,), device=patches.device)
    return patches[indices].permute(0, 3, 1, 2).float() / 127.5 - 1


def batch(positive, negative, count, hard_negative=None):
    device = positive.device
    patch_size = positive.shape[1]
    half = patch_size / 2.0
    crop = 72 if patch_size >= 96 else 64
    margin = (crop - 16) / 2.0
    pos_count = count // 4
    neg_count = count - pos_count
    if hard_negative is not None and len(hard_negative):
        hard_count = neg_count // 3
        neg_images = torch.cat((sample(negative, neg_count - hard_count), sample(hard_negative, hard_count)))
    else:
        neg_images = sample(negative, neg_count)
    images = torch.cat((sample(positive, pos_count), neg_images))
    # Keep the badge upright. Its right ear sits at the patch centre before resampling.
    center = torch.rand(count, 2, 1, 1, device=device) * 16 + margin
    scale = torch.rand(count, 1, 1, 1, device=device) * 0.67 + 0.78
    # Preserve native pixel edges on part of each batch. Interpolation alone makes
    # sharp HUD lettering look anomalous at inference time.
    native = torch.rand(count, 1, 1, 1, device=device) < 0.45
    scale = torch.where(native, 1.0, scale)
    center = torch.where(native, center.round(), center)
    axis = torch.arange(crop, device=device)
    xy = torch.stack(torch.meshgrid(axis, axis, indexing="xy"))
    grid = ((xy - center) / scale + 0.5) / half
    images = F.grid_sample(images, grid.permute(0, 2, 3, 1), padding_mode="border", align_corners=False)
    # Vary brightness, mild colour cast, compression noise and resampling softness.
    blur = torch.rand(count, 1, 1, 1, device=device).square() * 0.50 * (~native)
    images = images.lerp(F.avg_pool2d(images, 3, 1, 1), blur)
    images *= 0.85 + torch.rand(count, 1, 1, 1, device=device) * 0.33
    images += torch.randn(count, 3, 1, 1, device=device) * 0.035 + torch.randn_like(images) * 0.016
    distance = (xy[:, ::4, ::4] - center).square().sum(1)
    distance[pos_count:] = 1e6
    return images.clamp(-1, 1), distance


def loss(logits, distance, neg_weight=2.0):
    # Ignore the shoulder of the peak. Asymmetric focal weighting penalises false
    # positives strongly so full-frame inference stays quiet on dense backgrounds.
    score = logits.sigmoid()
    positive = F.softplus(-logits) * (1 - score).square() * (distance <= 8.1)
    negative = F.softplus(logits) * score.square() * (distance >= 27) * neg_weight
    return (positive + negative).sum() / len(logits)


def train(data: Path, output: Path, steps: int, seed: int, neg_weight: float = 2.0):
    torch.manual_seed(seed)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    with np.load(data) as patches:
        positive = torch.as_tensor(patches["positive"], device=device)
        negative = torch.as_tensor(patches["negative"], device=device)
        hard_negative = (
            torch.as_tensor(patches["hard_negative"], device=device) if "hard_negative" in patches.files else None
        )
    hard_note = f", {len(hard_negative)} hard negatives" if hard_negative is not None else ""
    print(f"{device}, {len(positive)} positives, {len(negative)} negatives{hard_note}", flush=True)
    model = detector().to(device)
    optimizer = torch.optim.AdamW(model.parameters(), weight_decay=0.003)
    schedule = torch.optim.lr_scheduler.OneCycleLR(optimizer, max_lr=0.003, total_steps=steps, pct_start=0.08)
    for step in range(steps):
        images, distance = batch(positive, negative, 128, hard_negative=hard_negative)
        value = loss(model(images)[:, 0], distance, neg_weight=neg_weight)
        optimizer.zero_grad(set_to_none=True)
        value.backward()
        optimizer.step()
        schedule.step()
        if step % 250 == 0 or step == steps - 1:
            print(step, float(value.detach()), flush=True)
    output.parent.mkdir(parents=True, exist_ok=True)
    crop = 72 if positive.shape[1] >= 96 else 64
    torch.onnx.export(
        model.cpu().eval(),
        (torch.zeros(1, 3, crop, crop),),
        str(output),
        dynamo=False,
        opset_version=17,
        input_names=["bgr"],
        output_names=["logits"],
        dynamic_axes={"bgr": {2: "height", 3: "width"}, "logits": {2: "rows", 3: "columns"}},
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--steps", type=int, default=8000)
    parser.add_argument("--seed", type=int, default=20261209)
    parser.add_argument("--neg-weight", type=float, default=2.0)
    args = parser.parse_args()
    train(args.data, args.output, args.steps, args.seed, neg_weight=args.neg_weight)
