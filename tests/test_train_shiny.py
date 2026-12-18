"""Ensure label integrity and reproducible training-only augmentation."""

import csv
import hashlib
import json
import unittest
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import cv2
import numpy as np

from src.image.shiny_views import ShinyLayout


@unittest.skipUnless(find_spec("yaml"), "Reviewed dataset manifests require the dev or train group")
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

    def test_fresh_reviewed_labels_are_used_even_for_same_length_edits(self):
        from tools.train_shiny import reviewed_views

        for x in (0.51, 0.54):
            self.write_labels(x)
            rows = list(reviewed_views(self.root, "minimap"))
            self.assertEqual(len(rows), 3)
            for row, _ in rows:
                self.assertEqual(json.loads(row["boxes"])[0][0], x)

    def test_manifest_only_uses_checked_originals_without_duplicate_images(self):
        from tools.train_shiny import reviewed_views

        rows = [{k: v for k, v in row.items() if k != "image"} for row in self.rows.values()]
        with (self.root / "manifest.csv").open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
            writer.writeheader()
            writer.writerows(rows)
        for row in self.rows.values():
            (self.root / row["image"]).unlink()
        self.assertEqual(len(list(reviewed_views(self.root, "minimap"))), 3)
        Path(self.rows["test"]["source"]).write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "Source changed"):
            self.verify()


class TestCropTraining(unittest.TestCase):
    def test_shared_classifier_excludes_held_out_groups_across_views(self):
        from src.image.shiny_appearance import Candidate
        from tools.train_shiny import mine

        root = Path(self.enterContext(TemporaryDirectory()))
        rows = [
            {"view": "minimap", "split": "test", "group": "flight", "sha256": "a", "pixels": "1"},
            {"view": "field", "split": "train", "group": "flight", "sha256": "b", "pixels": "2"},
            {"view": "field", "split": "train", "group": "other", "sha256": "c", "pixels": "3"},
            {"view": "minimap", "split": "val", "group": "val", "sha256": "d", "pixels": "4"},
        ]
        with (root / "manifest.csv").open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
            writer.writeheader()
            writer.writerows(rows)

        def reviewed(_, view):
            for row in rows:
                if row["view"] == view:
                    yield dict(row, boxes="[]"), np.full((48, 48, 3), int(row["pixels"]), np.uint8)

        with (
            patch("tools.train_shiny.reviewed_views", side_effect=reviewed),
            patch("tools.train_shiny.colour_peaks", return_value=[Candidate(20, 20, 0.6)]),
        ):
            crops, _, _, splits = mine(root, root)
        self.assertEqual(splits.tolist(), ["train", "val"])
        self.assertEqual(crops[:, 0, 0, 0].tolist(), [3, 4])

    def test_ambiguous_peaks_are_not_mined_as_negatives(self):
        from src.image.shiny_appearance import Candidate
        from tools.train_shiny import target_class

        peak = Candidate(10, 15, 0.52)
        for minimap, inner, outer in ((False, 6, 14), (True, 8, 18)):
            self.assertEqual(target_class(peak, [(10.5 + inner, 15.5)], minimap), 1)
            self.assertIsNone(target_class(peak, [(10.5 + outer, 15.5)], minimap))
            self.assertEqual(target_class(peak, [(10.5 + outer + 1, 15.5)], minimap), 0)
            self.assertEqual(target_class(peak, [], minimap), 0)

    def test_only_one_positive_per_view_and_no_multiple_badge_training(self):
        from src.image.shiny_appearance import Candidate
        from tools.train_shiny import mine

        root = Path(self.enterContext(TemporaryDirectory()))
        (root / "manifest.csv").write_text("view,split,group,sha256,pixels,boxes\n", encoding="utf-8")
        rows = []
        box = [0.5, 0.5, 0.19, 0.21]
        for n in (1, 2):
            rows.append(
                (
                    {
                        "view": "field",
                        "split": "train",
                        "group": "a",
                        "sha256": str(n),
                        "pixels": str(n),
                        "boxes": json.dumps([box] * n),
                    },
                    np.full((100, 100, 3), n, np.uint8),
                )
            )
        peaks = [Candidate(49, 49, 0.85), Candidate(51, 50, 0.90), Candidate(15, 15, 0.68)]
        with (
            patch("tools.train_shiny.reviewed_views", side_effect=[rows, []]),
            patch("tools.train_shiny.colour_peaks", return_value=peaks) as locate,
        ):
            crops, labels, _, _ = mine(root, root)
        locate.assert_called_once()
        self.assertEqual(labels.tolist(), [1, 0])
        self.assertTrue(np.all(crops == 1))

    def test_training_augmentation_is_reproducible_and_validation_is_unchanged(self):
        from tools.train_shiny import samples
        from tools.train_shiny_verifier import augmented

        images = np.random.default_rng(42).integers(256, size=(12, 33, 33, 3), dtype=np.uint8)
        labels = np.array([1, 1, 0, 0, 0, 0] * 2)
        data = (images, labels, np.array([False, True] * 6), np.array(["train"] * 6 + ["val"] * 6))
        original = images.copy()
        positives, negatives = samples(data, "train")
        np.testing.assert_array_equal(positives, images[:2])
        np.testing.assert_array_equal(negatives, images[2:6])
        first = list(augmented(positives))
        images[6:] = 0
        for result, duplicate in zip(first, augmented(samples(data, "train")[0]), strict=True):
            np.testing.assert_array_equal(result, duplicate)
            self.assertFalse(np.array_equal(result, positives))
        np.testing.assert_array_equal(images[:6], original[:6])


class TestVerifierComparison(unittest.TestCase):
    def test_experiment_exports_do_not_learn_from_validation_or_test(self):
        from tools.train_shiny_verifier import fit

        root = Path(self.enterContext(TemporaryDirectory()))
        chips = np.random.default_rng(30).integers(256, size=(16, 33, 33, 3), dtype=np.uint8)
        labels = np.array([0, 1, 0, 1] * 4)
        views = np.array([False, False, True, True] * 4)
        splits = np.array(["train"] * 8 + ["val"] * 4 + ["test"] * 4)
        data = chips, labels, views, splits
        fit(data, root / "default.npz")
        fit(data, root / "first", compare=True)
        chips[8:] = 0
        labels[8:] = 1
        fit(data, root / "second", compare=True)
        for name in ("shared", "split", "shared_hard", "split_hard"):
            with np.load(root / "first" / f"{name}.npz") as a, np.load(root / "second" / f"{name}.npz") as b:
                self.assertEqual(a["bias"].shape, (2,) if name.startswith("split") else ())
                for key in ("weights", "bias"):
                    np.testing.assert_array_equal(a[key], b[key])
                    if name == "shared":
                        with np.load(root / "default.npz") as default:
                            np.testing.assert_array_equal(a[key], default[key])

    def test_mining_uses_either_verifier_but_only_the_matching_view(self):
        from src.image.shiny_appearance import descriptors
        from tools.train_shiny_verifier import mine_variants

        chips = np.random.default_rng(42).integers(256, size=(4, 33, 33, 3), dtype=np.uint8)
        original = chips.copy()
        weights = np.zeros(descriptors(chips, False).shape[1], np.float32)
        split = (np.stack((weights, weights)), np.array([-2.0, 1.0]))
        self.assertEqual(len(mine_variants(chips, False, (weights, -2), split)), 0)
        field = mine_variants(chips, False, (weights, 1), split)
        minimap = mine_variants(chips, True, (weights, -2), split)
        self.assertEqual(len(field), len(chips))
        self.assertEqual(len(minimap), len(chips))
        self.assertFalse(np.array_equal(field, chips))
        np.testing.assert_array_equal(chips, original)

    def test_split_inference_keeps_field_and_minimap_in_order_and_release_unchanged(self):
        from src.image.shiny_appearance import VERIFIER
        from src.image.shiny_detector import ShinyDetector
        from tools.benchmark_shiny import SvmDetector

        root = Path(self.enterContext(TemporaryDirectory()))
        frame = cv2.imread(str(Path(__file__).parent / "fixtures/kibo/shiny_flight.png"))
        baseline = list(ShinyDetector().badges(frame))
        self.assertEqual([hit.minimap for hit in baseline], [True, False])
        self.assertEqual(list(SvmDetector(VERIFIER).badges(frame)), baseline)
        with np.load(VERIFIER) as data:
            weights = np.zeros((2, data["weights"].size), np.float32)
        for i in (0, 1):
            bias = np.full(2, -1.0)
            bias[i] = 1.0
            np.savez(root / "split.npz", weights=weights, bias=bias)
            self.assertEqual([b.minimap for b in SvmDetector(root / "split.npz").badges(frame)], [bool(i)])
        self.assertEqual(list(ShinyDetector().badges(frame)), baseline)
        for bias in (np.array([np.nan, 1.0]), np.array([1.0])):
            np.savez(root / "invalid.npz", weights=weights, bias=bias)
            with self.assertRaises(ValueError):
                SvmDetector(root / "invalid.npz")


class TestOfflineReview(unittest.TestCase):
    def test_review_can_only_veto_existing_detections(self):
        from src.image.shiny_appearance import Candidate
        from tools.benchmark_shiny import REVIEW_LOGIT, ReviewedDetector

        image = np.zeros((120, 200, 3), np.uint8)
        peaks = [Candidate(30, 50, 0.90), Candidate(70, 50, 0.87), Candidate(110, 50, 0.85)]
        with (
            patch("src.image.shiny_detector.candidates", return_value=peaks),
            patch("tools.benchmark_shiny.ShinyReviewModel") as network,
        ):
            detector = ReviewedDetector(Path("unused.onnx"))
            network.return_value.predict.return_value = [float("nan"), REVIEW_LOGIT, REVIEW_LOGIT - 0.01]
            (hit,) = detector.boxes(image, False)
            self.assertEqual(hit, (*peaks[1].bounds(False), peaks[1].similarity))
            network.return_value.predict.return_value = [10.0]
            with self.assertRaises(ValueError):
                detector.boxes(image, False)

    @patch("openvino.Core")
    def test_offline_batch_ignores_padded_slots_and_keeps_order(self, core):
        from tools.validate_shiny_export import ShinyReviewModel

        request = core.return_value.compile_model.return_value.create_infer_request.return_value
        inputs = np.full((4, 3, 33, 33), -1, np.float32)
        request.get_input_tensor.return_value.data = inputs
        request.infer.side_effect = [[np.array([[1], [2], [3], [4]])], [np.array([[5], [10], [10], [10]])]]
        path = Path(self.enterContext(TemporaryDirectory())) / "model.onnx"
        path.write_bytes(b"test")
        model = ShinyReviewModel(path)
        scores = model.predict(np.full((5, 33, 33, 3), (9, 127, 210), np.uint8))
        self.assertEqual(scores, [1, 2, 3, 4, 5])
        np.testing.assert_array_equal(inputs[0, :, 16, 16], [9, 127, 210])
        self.assertFalse(inputs[1:].any())
