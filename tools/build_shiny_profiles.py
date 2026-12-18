"""Compute aligned median badges using only reviewed single-badge training frames."""

import argparse
from pathlib import Path

import cv2
import numpy as np

from tools.train_shiny import dataset_views


def build(minimap_dataset, field_dataset, output):
    sizes = {"minimap": (25, 27), "field": (19, 21)}
    crops = {region: [] for region in sizes}
    for row, image, boxes in dataset_views(minimap_dataset, field_dataset):
        if row["split"] != "train" or not boxes:
            continue
        region = row["view"]
        x, y, _, _ = boxes[0]
        centre = (x * image.shape[1] - 0.5, y * image.shape[0] - 0.5)
        crops[region].append(cv2.getRectSubPix(image, sizes[region], centre))
    profiles = {}
    for region, chips in crops.items():
        if not chips:
            raise ValueError(f"No single-badge training views for {region}")
        print(f"{region}: {len(chips)} single-badge views")
        profiles[region] = np.median(chips, axis=0).astype(np.uint8)
    output.parent.mkdir(parents=True, exist_ok=True)
    np.savez(output, **profiles)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("minimap_dataset", type=Path)
    parser.add_argument("field_dataset", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    cv2.setNumThreads(1)
    build(args.minimap_dataset, args.field_dataset, args.output)
