from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import cv2
import numpy as np

from src.combat import TeamManager
from src.data.char_templates import BUILTIN_CHAR_PORTRAITS_DIR, CharTemplateStore, load_builtin_char_templates
from src.image.team_portraits import PORTRAIT_SIZE


class TestBuiltinWikiPortraits(unittest.TestCase):
    def test_builtin_portraits_load_with_expected_size(self):
        templates = load_builtin_char_templates(BUILTIN_CHAR_PORTRAITS_DIR)
        self.assertEqual(len(templates), 24)
        for template in templates:
            self.assertEqual(template.uuid, "")
            self.assertIsNotNone(template.image)
            assert template.image is not None
            self.assertEqual(template.image.shape, (PORTRAIT_SIZE, PORTRAIT_SIZE, 3))

    def test_team_manager_auto_identifies_from_builtin_and_saves_local_uuid(self):
        portrait = cv2.imdecode(
            np.frombuffer((BUILTIN_CHAR_PORTRAITS_DIR / "TushanXiaoyu.png").read_bytes(), np.uint8),
            cv2.IMREAD_COLOR,
        )
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            manager = TeamManager(CharTemplateStore(folder), builtin_dir=BUILTIN_CHAR_PORTRAITS_DIR)
            with (
                patch("src.combat.team_manager.valid_frame", return_value=True),
                patch("src.combat.team_manager.read_team_hud", return_value=(100.0, 0.0, 0.0)),
                patch("src.combat.team_manager.slot_portrait", return_value=portrait),
            ):
                slots = manager.observe(np.zeros((10, 10, 3), dtype=np.uint8), capture=True)

            self.assertEqual(slots[0].char_name, "TushanXiaoyu")
            self.assertIsNotNone(slots[0].template_id)
            bindings = json.loads((folder / "bindings.json").read_text(encoding="utf-8"))
            self.assertEqual(bindings[slots[0].template_id], "TushanXiaoyu")
            self.assertTrue((folder / f"{slots[0].template_id}.png").is_file())

    def test_builtin_portraits_recognize_existing_ingame_screenshots(self):
        user_bindings_path = Path("user_data/char/bindings.json")
        if not user_bindings_path.is_file():
            self.skipTest("No local user_data/char/bindings.json present")
        bindings = json.loads(user_bindings_path.read_text(encoding="utf-8"))
        candidates = {
            uuid: name
            for uuid, name in bindings.items()
            if name in {"TushanXiaoyu", "Ruby", "Mitty", "Starborn"}
            and (Path("user_data/char") / f"{uuid}.png").is_file()
        }
        if not candidates:
            self.skipTest("No target in-game portraits present in user_data/char")
        with TemporaryDirectory() as tmp:
            manager = TeamManager(CharTemplateStore(Path(tmp)), builtin_dir=BUILTIN_CHAR_PORTRAITS_DIR)
            builtin = manager._builtin()
            for uuid, expected in candidates.items():
                img = cv2.imdecode(
                    np.frombuffer((Path("user_data/char") / f"{uuid}.png").read_bytes(), np.uint8),
                    cv2.IMREAD_COLOR,
                )
                assert img is not None
                matched = manager._match(img, (), capture=False, extra_names=())
                self.assertGreater(len(builtin), 0)
                self.assertEqual(
                    matched.char_name, expected, f"uuid={uuid} matched {matched.char_name} ({matched.similarity})"
                )
                self.assertGreaterEqual(matched.similarity, TeamManager.BUILTIN_MATCH_THRESHOLD)
