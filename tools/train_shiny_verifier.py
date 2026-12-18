"""Fit a linear classifier on complete badges and nearby colour lookalikes."""

import argparse
from itertools import product
from pathlib import Path

import cv2
import numpy as np

from src.image.shiny_appearance import descriptors
from tools.train_shiny import mine


def augmented(positives):
    """Small alignment and capture changes only. Never overlay another icon or hide a part."""
    rng = np.random.default_rng(76)
    for variant in range(3):
        samples = positives.copy()
        for image in samples:
            scale = rng.uniform(0.94, 1.06)
            dx, dy = 16 * (1 - scale) + rng.uniform(-0.8, 0.8, 2)
            transform = np.array([[scale, 0, dx], [0, scale, dy]], dtype=np.float32)
            image[:] = cv2.warpAffine(image, transform, (33, 33))
            if variant == 1:
                image[:] = cv2.GaussianBlur(image, (5, 5), 0.8)
            elif variant == 2:
                image[:] = cv2.imdecode(
                    cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 80])[1], cv2.IMREAD_COLOR
                )
        yield samples


def training_set(data):
    crops, labels, views, splits = data
    training = splits == "train"
    samples, views = crops[training], views[training]
    labels = np.where(labels[training], 1, -1).astype(np.int32)
    pos = labels > 0
    print(f"{pos.sum()} positives, {(~pos).sum()} hard negatives")
    variants = list(augmented(samples[pos]))
    samples = np.concatenate([samples, *variants])
    views = np.concatenate([views, *([views[pos]] * len(variants))])
    labels = np.concatenate([labels, *([labels[pos]] * len(variants))])
    return samples, labels, views


def linear_svm(matrix, labels):
    if not np.any(labels == 1) or not np.any(labels == -1):
        raise ValueError("Each verifier needs both positive and negative training examples")
    svm = cv2.ml.SVM.create()
    svm.setType(cv2.ml.SVM_C_SVC)
    svm.setKernel(cv2.ml.SVM_LINEAR)
    svm.setC(0.023)
    svm.setTermCriteria((cv2.TERM_CRITERIA_MAX_ITER | cv2.TERM_CRITERIA_EPS, 2000, 1e-4))
    svm.train(matrix, cv2.ml.ROW_SAMPLE, labels)
    # OpenCV's raw decision is positive for the first class (-1).
    weights = -svm.getSupportVectors()[0]
    bias = float(svm.getDecisionFunction(0)[0])
    if not np.array_equal(np.where(matrix @ weights + bias > 0, 1, -1), svm.predict(matrix)[1].ravel()):
        raise ValueError("Exported classifier disagrees with OpenCV")
    return weights, bias


def fit_models(samples, labels, views, *, separate):
    """Use identical descriptors and positive augmentations for both comparisons."""
    matrices = [descriptors(samples[views == m], m) for m in (False, True)]
    targets = [labels[views == m] for m in (False, True)]
    shared = linear_svm(np.vstack(matrices), np.concatenate(targets))
    if not separate:
        return shared, None
    # Axis zero is field, then minimap, in both arrays.
    field, minimap = (linear_svm(x, y) for x, y in zip(matrices, targets, strict=True))
    return shared, (np.stack((field[0], minimap[0])), np.array((field[1], minimap[1])))


def mine_variants(negatives, minimap, shared, split):
    """Keep the hardest changed patch per training negative, only inside the SVM margin."""
    if not len(negatives):
        return negatives.copy()
    index = int(minimap)
    weights = np.stack((shared[0], split[0][index]), axis=1)
    bias = np.array((shared[1], split[1][index]))
    best = np.full(len(negatives), -np.inf)
    selected = negatives.copy()
    for scale, dx, dy in product((0.9, 1.0, 1.1), (-0.5, 0.5), (-0.5, 0.5)):
        shift = 16 * (1 - scale)
        transform = np.array([[scale, 0, shift + dx], [0, scale, shift + dy]], dtype=np.float32)
        moved = np.stack([cv2.warpAffine(chip, transform, (33, 33)) for chip in negatives])
        for delta in (-12, 0, 12):
            batch = np.clip(moved.astype(np.int16) + delta, 0, 255).astype(np.uint8)
            scores = (descriptors(batch, minimap) @ weights + bias).max(axis=1)
            harder = (scores > best) & np.any(batch != negatives, axis=(1, 2, 3))
            selected[harder] = batch[harder]
            best[harder] = scores[harder]
    return selected[best > -1.0]


def save_model(path, model):
    path.parent.mkdir(parents=True, exist_ok=True)
    np.savez(path, weights=model[0], bias=model[1])


def fit(data, output, *, compare=False):
    samples, labels, views = training_set(data)
    shared, split = fit_models(samples, labels, views, separate=compare)
    if not compare:
        save_model(output, shared)
        return
    save_model(output / "shared.npz", shared)
    save_model(output / "split.npz", split)
    # Both retrained models see exactly the same hard examples. Never mine on val/test.
    extra = [mine_variants(samples[(views == m) & (labels < 0)], m, shared, split) for m in (False, True)]
    print(f"Mined {len(extra[0])} field and {len(extra[1])} minimap variants")
    hard, split_hard = fit_models(
        np.concatenate((samples, *extra)),
        np.concatenate((labels, -np.ones(sum(map(len, extra)), dtype=np.int32))),
        np.concatenate((views, np.zeros(len(extra[0]), bool), np.ones(len(extra[1]), bool))),
        separate=True,
    )
    save_model(output / "shared_hard.npz", hard)
    save_model(output / "split_hard.npz", split_hard)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("minimap_dataset", type=Path)
    parser.add_argument("field_dataset", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--compare", action="store_true", help="Write the four SVM variants to an experiment directory")
    args = parser.parse_args()
    cv2.setNumThreads(1)
    fit(mine(args.minimap_dataset, args.field_dataset), args.output, compare=args.compare)
