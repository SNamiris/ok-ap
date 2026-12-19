import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import UUID

import cv2
import numpy as np

from src.char.starborn import Starborn
from src.combat.combat import Combat, CombatTeamError
from src.combat.meta import META
from src.combat.team_manager import TeamManager
from src.core.base_game_task import BaseGameTask
from src.data.char_templates import CharTemplateStore

ROOT = Path(__file__).resolve().parents[1]


def game_frame(name):
    path = ROOT / "ok_templates" / f"screenshot_{name}.png"
    return cv2.imdecode(np.frombuffer(path.read_bytes(), np.uint8), cv2.IMREAD_COLOR)


class TestCharacterManagement(unittest.TestCase):
    def test_saved_portrait_follows_the_character_after_a_slot_change_and_restart(self):
        folder = Path(self.enterContext(TemporaryDirectory())) / "角色模板"
        manager = TeamManager(CharTemplateStore(folder))
        captured = manager.observe(game_frame("20260918_224930"), capture=True)
        self.assertEqual([slot.char_name for slot in captured], ["BaseChar"] * 3)
        self.assertEqual([slot.confidence for slot in captured], [0.0] * 3)
        key = captured[0].template_id
        assert key is not None
        self.assertEqual(UUID(key).version, 4)
        self.assertTrue((folder / f"{key}.png").is_file())
        manager.bind(key, "Starborn")
        self.assertEqual(json.loads((folder / "bindings.json").read_bytes())[key], "Starborn")

        # The portrait has moved from slot 1 in the CN screenshot to slot 2 in JP.
        frame = game_frame("20261127_005435")
        task = BaseGameTask(SimpleNamespace(frame=frame, scene=None, debug=False), SimpleNamespace(tr=str))
        restored = TeamManager(CharTemplateStore(folder))
        combat = Combat(task, META, team_manager=restored)
        for size in ((1920, 1080), (2560, 1440), (1280, 720)):
            with self.subTest(size=size):
                task.executor.frame = cv2.resize(frame, size)
                self.assertTrue(combat.load_chars())
                self.assertEqual([c.char_name for c in combat.chars], ["BaseChar", "Starborn", "BaseChar"])
                self.assertIsInstance(combat.chars[1], Starborn)
                self.assertGreaterEqual(combat.chars[1].confidence, manager.MATCH_THRESHOLD)
        self.assertEqual(len(restored.store.templates()), 3)
        restored.delete(key)
        with self.assertRaisesRegex(CombatTeamError, "默认"):
            combat.load_chars()
        self.assertEqual(restored.current_team[1].confidence, 0)
