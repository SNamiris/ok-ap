import json
import unittest
from collections import defaultdict
from pathlib import Path

import cv2
import numpy as np
from ok.feature.FeatureSet import FeatureSet, crop_filename
from PIL import Image

from src.config import config
from src.data.feature_list import FeatureList

ROOT = Path(__file__).resolve().parents[1]
SOURCE_DIR = ROOT / "ok_templates"
SOURCE_COCO = SOURCE_DIR / "coco_annotations.json"


class TestTemplateSources(unittest.TestCase):
    def check_region(self, features, frame, region, name):
        height, width = frame.shape[:2]
        x, y, w, h = region["bbox"]
        left, top, right, bottom = round(x), round(y), round(x + w), round(y + h)
        self.assertTrue(0 <= left < right <= width and 0 <= top < bottom <= height)

        box = features.get_box_by_name(frame, name)
        self.assertIsNotNone(box)
        self.assertEqual((box.x, box.y, box.width, box.height), (left, top, right - left, bottom - top))
        crop = frame[top:bottom, left:right]
        if name.startswith("box_"):
            crop = np.full_like(crop, 255)
        else:
            hits = features.find_feature(frame, name, threshold=0.99)
            self.assertIn((left, top), [(hit.x, hit.y) for hit in hits])
        np.testing.assert_array_equal(features.get_feature_by_name(frame, name).mat, crop)

        if name in ("interact_mining", "interact_logging"):
            # 野外提示上方应保留场景，防止把裁片补纯色当作源图。
            scene = frame[: top // 2]
            self.assertTrue(np.any(scene != scene[0, 0]))
        return crop_filename(name, width, height, left, top)

    def test_split_templates_match_the_toolkit_and_all_full_size_source_annotations(self):
        coco = json.loads(SOURCE_COCO.read_text(encoding="utf-8"))
        toolkit = json.loads((ROOT / "ok-script-toolkit.json").read_text(encoding="utf-8"))
        self.assertEqual(ROOT / toolkit["templates"]["directory"], SOURCE_DIR)
        self.assertEqual(toolkit["labelEnum"]["name"], FeatureList.__name__)
        self.assertEqual(toolkit["labelEnum"]["path"], FeatureList.__module__.replace(".", "/") + ".py")
        # 插件用数值 ID 关联整图和类别，跳回编辑器时按标注 ID 聚焦。
        for collection in ("images", "categories", "annotations"):
            with self.subTest(collection=collection):
                ids = [entry["id"] for entry in coco[collection]]
                self.assertTrue(all(type(value) is int for value in ids))
                self.assertEqual(len(ids), len(set(ids)))

        images = {record["id"]: record for record in coco["images"]}
        names = {category["id"]: category["name"] for category in coco["categories"]}
        annotations = coco["annotations"]
        self.assertTrue(images)
        self.assertCountEqual(names.values(), [entry.value for entry in FeatureList])
        self.assertCountEqual([names[a["category_id"]] for a in annotations], names.values())
        by_source = defaultdict(list)
        for annotation in annotations:
            by_source[images[annotation["image_id"]]["file_name"]].append(annotation)

        matching = config["template_matching"]
        export_dir = ROOT / matching["template_folder"]
        self.assertEqual(export_dir, ROOT / "assets" / "templates")
        self.assertFalse((export_dir.parent / "coco_annotations.json").exists(), "插件会自动发现旧运行时图集")
        # ty: ignore[invalid-argument-type]  ok-script 3.0.27 FeatureSet.__init__ 漏标 str | None
        features = FeatureSet(debug=False, coco_json=None, **matching)
        min_width, min_height = config["supported_resolution"]["min_size"]
        sizes = {record["file_name"]: (record["width"], record["height"]) for record in images.values()}
        self.assertEqual(len(sizes), len(images))
        self.assertLessEqual(sizes.keys(), {path.name for path in SOURCE_DIR.iterdir()})

        expected = set()
        for path in SOURCE_DIR.iterdir():
            if path == SOURCE_COCO:
                continue
            with self.subTest(file=path.name):
                self.assertEqual(path.suffix, ".png")
                with Image.open(path) as image:
                    self.assertEqual(image.format, "PNG")
                    self.assertNotIn("ok_compressed", image.info, "源目录混入了框架导出图")
                    self.assertGreaterEqual(image.width, min_width)
                    self.assertGreaterEqual(image.height, min_height)
                    if path.name in sizes:
                        self.assertEqual(image.size, sizes[path.name])
                    image.verify()

                # 一张原图可有多处标注。只为带标注的图片解码一次。
                if path.name in by_source:
                    frame = cv2.imread(str(path))
                    assert frame is not None, path
                    for region in by_source[path.name]:
                        name = names[region["category_id"]]
                        with self.subTest(template=name):
                            expected.add(self.check_region(features, frame, region, name))

        self.assertEqual({path.name for path in export_dir.iterdir()}, expected)
