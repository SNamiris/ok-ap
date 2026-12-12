"""Checks for the optional training environment (uv run --locked --group train)."""

import csv
import hashlib
import json
import unittest
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory

import cv2
import numpy as np

from src.yolo.shiny_views import ShinyLayout


@unittest.skipUnless(all(find_spec(name) for name in ("torch", "onnx", "ultralytics")), "Requires the train group")
class TestOriginalTraining(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.dataset = self.root / "minimap"
        self.rows = {}
        for i, split in enumerate(("train", "val", "test")):
            frame = np.full((270, 480, 3), 20 + i, np.uint8)
            view = ShinyLayout(480, 270).minimap_view(frame)
            source = self.root / f"{split}.png"
            image = self.dataset / "images" / split / "one.png"
            image.parent.mkdir(parents=True)
            (self.dataset / "labels" / split).mkdir(parents=True)
            source.write_bytes(cv2.imencode(".png", frame)[1].tobytes())
            image.write_bytes(cv2.imencode(".png", view)[1].tobytes())
            self.rows[split] = {
                "view": "minimap",
                "split": split,
                "group": f"flight-{i}",
                "image": image.relative_to(self.root).as_posix(),
                "source": str(source),
                "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                "pixels": hashlib.sha256(view).hexdigest(),
            }
        (self.dataset / "data.yaml").write_text(
            "train: images/train\nval: images/val\ntest: images/test\nnames: [shiny]\n", encoding="utf-8"
        )
        self.write_labels(0.51)

    def verify(self):
        from tools.train_shiny import verify_originals

        verify_originals(self.root, "minimap")

    def write_labels(self, x):
        for split, row in self.rows.items():
            row["boxes"] = json.dumps([[x, 0.55, 0.1, 0.1]])
            (self.dataset / "labels" / split / "one.txt").write_text(f"0 {x} 0.55 0.1 0.1\n", encoding="utf-8")
        with (self.root / "manifest.csv").open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=self.rows["train"].keys())
            writer.writeheader()
            writer.writerows(self.rows.values())

    def test_held_out_split_is_verified_and_isolated(self):
        self.verify()
        (self.dataset / "labels/test/one.txt").write_text("", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Labels differ"):
            self.verify()
        for a, b in (("train", "val"), ("train", "test"), ("val", "test")):
            for key in ("sha256", "group", "pixels"):
                with self.subTest(a=a, b=b, key=key):
                    original = self.rows[b][key]
                    self.rows[b][key] = self.rows[a][key]
                    self.write_labels(0.51)
                    with self.assertRaisesRegex(ValueError, f"Shared {key}"):
                        self.verify()
                    self.rows[b][key] = original

    def test_reject_unreviewed_test_path_and_unknown_split(self):
        path = self.dataset / "data.yaml"
        data = path.read_text(encoding="utf-8")
        path.write_text(data.replace("images/test", "images/train"), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "images/test"):
            self.verify()
        path.write_text(data, encoding="utf-8")
        self.rows["test"]["split"] = "unknown"
        self.write_labels(0.51)
        with self.assertRaisesRegex(ValueError, "Unknown split"):
            self.verify()

    def test_loader_rereads_equal_length_label_changes_for_both_splits(self):
        from ultralytics.cfg import get_cfg  # ty: ignore[import-not-found]

        from tools.train_shiny import OriginalTrainer

        args = get_cfg()
        args.imgsz = 256
        args.cache = "ram"
        trainer = OriginalTrainer.__new__(OriginalTrainer)
        trainer.args = args
        trainer.data = {"names": {0: "shiny"}}
        for x in (0.51, 0.54):
            self.write_labels(x)
            self.verify()
            for split in ("train", "val"):
                image_dir = str(self.dataset / "images" / split)
                dataset = trainer.build_dataset(image_dir, mode=split, batch=1)
                self.assertAlmostEqual(dataset.labels[0]["bboxes"][0, 0], x)
                self.assertTrue((self.dataset / "labels" / f"{split}.cache").exists())
        self.assertFalse((self.dataset / "labels/test.cache").exists())
