import unittest
from concurrent.futures import Future
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

from PIL import Image, ImageChops, ImageOps
from PySide6.QtCore import QPointF
from PySide6.QtWidgets import QApplication

from src.data import map_images
from src.data.game_map import map_catalog
from src.gui.patrol_map import PatrolMap
from src.patrol.progress import map_image, terrain
from src.patrol.store import Patrol, PatrolPoint


def webp(image):
    output = BytesIO()
    image.save(output, "WEBP", quality=55)
    return output.getvalue()


class MapImagesTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(map_images, "_CACHE", self.root))
        self.http = self.enterContext(patch.object(map_images, "urlopen"))
        self.area = map_catalog()[200000]
        self.path = self.root / "200000.webp"
        with Image.open(self.area.reference) as ref:
            self.grey = ref.resize((768, 768))
        self.color = ImageOps.colorize(self.grey, "#11345a", "#e6ca95", "#489757")
        self.data = webp(self.color)
        self.http.side_effect = lambda *args, **kwargs: BytesIO(self.data)

    def test_accepts_resized_recolored_lossy_map_and_reuses_original_webp_offline(self):
        image = map_images.request_map(self.area).result(5)
        assert image is not None
        self.assertEqual(image.size, (768, 768))
        self.assertEqual(image.mode, "RGB")
        self.assertEqual(self.path.read_bytes(), self.data)
        cached = map_images._load(self.area, self.path, download=True)
        assert cached is not None
        self.assertEqual(cached.tobytes(), image.tobytes())
        self.http.assert_called_once()

    def test_wrong_terrain_orientation_offset_aspect_or_missing_color_is_rejected(self):
        other = terrain(map_catalog()[100000]).resize(self.color.size)
        for name, image in [
            ("wrong map", other),
            ("rotated", self.color.rotate(90)),
            ("shifted", ImageChops.offset(self.color, 32, -20)),
            ("cropped", self.color.crop((64, 64, 704, 704))),
            ("stretched", self.color.resize((512, 768))),
            ("grey", self.grey),
            ("blank", Image.new("RGB", self.color.size, "red")),
        ]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                map_images._decode(self.area, webp(image))

    def test_invalid_cache_http_error_and_wrong_map_fall_through_to_next_source(self):
        self.path.write_bytes(b"broken")
        self.assertIsNone(map_images.cached_map(self.area))
        self.http.assert_not_called()
        self.http.side_effect = [TimeoutError(), BytesIO(webp(self.color.rotate(180))), BytesIO(self.data)]
        self.assertIsNotNone(map_images.request_map(self.area).result(5))
        self.assertEqual([c.args[0].full_url for c in self.http.call_args_list], list(map_images._sources(self.area)))
        self.assertEqual(self.path.read_bytes(), self.data)

    def test_offline_failure_preserves_original_tint_and_can_retry(self):
        self.http.side_effect = OSError("offline")
        self.assertIsNone(map_images.request_map(self.area).result(5))
        self.assertFalse(self.path.exists())
        with Image.open(self.area.reference) as ref:
            expected = ImageOps.colorize(ref, "#142d40", "#e7e8bb", "#587d6a")
        self.assertEqual(terrain(self.area).tobytes(), expected.tobytes())
        self.http.side_effect = [BytesIO(self.data)]
        self.assertIsNotNone(map_images.request_map(self.area).result(5))

    def test_pending_download_is_shared_and_report_does_not_wait_for_network(self):
        release = Event()
        self.addCleanup(release.set)

        def download(*args, **kwargs):
            release.wait(5)
            return BytesIO(self.data)

        self.http.side_effect = download
        first = map_images.request_map(self.area)
        self.assertIs(first, map_images.request_map(self.area))
        self.assertIsNone(map_images.cached_map(self.area))
        release.set()
        image = first.result(5)
        self.assertIsNotNone(image)
        self.assertIs(map_images.cached_map(self.area), image)
        self.http.assert_called_once()

    def test_report_uses_local_color_without_fetching(self):
        origin = self.area.waypoint(2000001).spawn_xz
        assert origin is not None
        plan = Patrol(self.root, "test", self.area.id, 2000001, (PatrolPoint(origin[0] + 10, origin[1]),))
        fallback = map_image(plan, size=(320, 240))
        self.path.write_bytes(self.data)
        color = map_image(plan, size=(320, 240))
        self.assertNotEqual(color.tobytes(), fallback.tobytes())
        self.http.assert_not_called()

    def test_editor_ignores_old_result_and_preserves_view(self):
        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        first, second = Future(), Future()
        self.enterContext(patch("src.gui.patrol_map.request_map", side_effect=[first, second]))
        canvas = PatrolMap()
        self.addCleanup(canvas.close)
        canvas.set_area(replace(self.area, id=1))
        canvas.show()
        app.processEvents()
        canvas.set_area(self.area)
        canvas.zoom_by(2, QPointF(150, 150))
        before = canvas.center, canvas.zoom, canvas.native(QPointF(135, 190))
        first.set_result(self.color.rotate(180))
        canvas._check_map()
        self.assertIsNone(canvas._color_map)
        second.set_result(self.color)
        canvas._check_map()
        self.assertIs(canvas._color_map, self.color)
        self.assertEqual((canvas.center, canvas.zoom, canvas.native(QPointF(135, 190))), before)
        self.assertEqual(canvas.base.width(), self.color.width)
        self.assertFalse(canvas.grab().isNull())

    def test_each_map_has_independent_community_sources(self):
        for area in map_catalog().values():
            urls = list(map_images._sources(area))
            self.assertGreaterEqual(len({url.split("/")[2] for url in urls}), 2)
            self.assertTrue(all(url.startswith("https://") and url.endswith(".webp") for url in urls))
