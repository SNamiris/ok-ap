"""本机待机期间不创建键盘钩子、轮询线程或闪光监控。"""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ok import TriggerTask
from ok.util.handler import ExitEvent

from src.combat import flash_defense
from src.interaction.game_interaction import GameInteraction
from src.patches import native_background
from src.tasks.trigger import auto_combat_task as combat
from src.tasks.trigger import auto_sprint_task as sprint
from src.tasks.trigger import star_link_assist_task as star
from src.tasks.trigger.auto_flash_defense_task import AutoFlashDefenseTask
from src.tasks.trigger.auto_minigame_task import AutoMinigameTask
from src.tasks.trigger.auto_pickup_task import AutoPickupTask
from src.tasks.trigger.star_link_state import is_star_link_visible, set_star_link_visible


class NativeBackgroundTest(unittest.TestCase):
    def setUp(self):
        for name in ("enable", "disable"):
            self.enterContext(patch.object(TriggerTask, name, getattr(TriggerTask, name)))
        self.enterContext(patch.object(native_background, "_PATCH_INSTALLED", native_background._PATCH_INSTALLED))
        self.enterContext(patch.object(native_background, "communicate"))
        self.enterContext(patch("ok.task.task.communicate"))
        native_background.install_native_background_patch()
        self.listeners = self.enterContext(patch.object(combat.keyboard, "Listener", side_effect=lambda **kw: Mock()))
        self.enterContext(patch.object(sprint, "Controller"))
        self.handlers = [
            self.enterContext(patch.object(module, "Handler", side_effect=lambda *a, **kw: Mock()))
            for module in (combat, sprint, star)
        ]
        self.monitors = self.enterContext(patch.object(flash_defense, "FlashDefenseMonitor"))
        self.dm = SimpleNamespace(native_background_paused=True, hwnd_window=None, interaction=None)
        self.executor = Mock(
            device_manager=self.dm,
            exit_event=ExitEvent(),
            current_task=None,
            trigger_tasks=[],
            interaction=None,
            paused=True,
            _frame=None,
        )

    def task(self, cls, enabled=True, options=None):
        task = cls(self.executor, SimpleNamespace(tr=str))
        task.config = {**task.default_config, "_enabled": enabled, **(options or {})}
        self.executor.trigger_tasks.append(task)
        self.addCleanup(task.on_destroy)
        task.on_create()
        return task

    def sync(self, paused):
        self.dm.native_background_paused = paused
        native_background.sync_native_background(self.executor)

    def test_cold_start_and_ui_changes_only_save_switches(self):
        for cls in (
            AutoPickupTask,
            AutoFlashDefenseTask,
            combat.AutoCombatTask,
            sprint.AutoSprintTask,
            star.StarLinkAssistTask,
            AutoMinigameTask,
        ):
            with self.subTest(cls=cls):
                task = self.task(cls)
                task.ensure_capture = Mock()
                task.disable()
                self.assertFalse(task.config["_enabled"])
                task.enable()
                self.assertTrue(task.enabled)
                self.assertTrue(task.config["_enabled"])
                task.ensure_capture.assert_not_called()
        self.sync(True)
        self.listeners.assert_not_called()
        for handler in self.handlers:
            handler.assert_not_called()
        self.monitors.assert_not_called()
        self.executor.enqueue_onetime_task.assert_not_called()
        self.executor.can_capture.assert_not_called()

    def test_explicit_wake_restores_listeners_once_and_drops_old_hotkeys(self):
        combat_task = self.task(combat.AutoCombatTask, enabled=False, options={combat.FORCE_ON_KEY: True})
        sprint_task = self.task(sprint.AutoSprintTask)
        star_task = self.task(star.StarLinkAssistTask)
        flash_task = self.task(AutoFlashDefenseTask)
        self.dm.interaction = Mock(spec=GameInteraction)
        self.sync(False)
        self.sync(False)
        self.assertEqual(self.listeners.call_count, 3)
        self.monitors.return_value.start.assert_called_once()
        old = (combat_task._listener, sprint_task._input, star_task._e_input)
        combat_task.mark_skill_key()
        combat_task.set_sprint_suppression(True)
        star_task.arm()
        set_star_link_visible(True)
        self.sync(True)
        self.assertIsNone(flash_task._monitor)
        self.monitors.return_value.stop.assert_called_once()
        self.dm.interaction.release_inputs.assert_called_once()
        self.assertFalse(combat_task._skill_key_pressed)
        self.assertFalse(combat_task._suppressed_by_sprint)
        self.assertFalse(star_task._armed)
        self.assertFalse(is_star_link_visible())
        self.assertFalse(combat_task.enabled)
        self.assertTrue(all(task.enabled for task in (sprint_task, star_task, flash_task)))
        for source in old:
            source._handler.stop.assert_called_once()
            source.listener.stop.assert_called_once()
        sprint_task.disable()
        self.sync(False)
        self.assertEqual(self.listeners.call_count, 5)
        self.assertIsNone(sprint_task._input)
        old[0]._pump()
        old[2]._poll()
        self.executor.can_capture.assert_not_called()
        self.assertFalse(combat_task.enabled)

    def test_exit_during_star_link_detection_discards_late_frame(self):
        task = self.task(star.StarLinkAssistTask)
        self.sync(False)
        source = task._e_input
        self.executor._frame = object()
        source._handler.post.reset_mock()

        def close_during_detection(**kwargs):
            self.sync(True)
            return True

        task.find_feature = close_during_detection
        source._poll()
        self.assertFalse(is_star_link_visible())
        self.assertIsNone(source._scene_frame)
        source._handler.post.assert_not_called()

    def test_trigger_error_during_exit_does_not_override_user_preference(self):
        task = self.task(AutoPickupTask)
        self.executor.current_task = task
        self.executor.is_executor_thread.return_value = True
        task.disable()
        self.assertTrue(task.enabled)
        self.assertTrue(task.config["_enabled"])
        self.executor.is_executor_thread.return_value = False
        task.disable()
        self.assertFalse(task.enabled)
        self.assertFalse(task.config["_enabled"])

    def test_normal_device_keeps_original_enable_behavior(self):
        task = self.task(AutoPickupTask, enabled=False)
        self.executor.interaction = Mock()
        self.sync(False)
        task.enable()
        self.executor.interaction.on_run.assert_called_once()
        self.executor.enqueue_onetime_task.assert_called_once_with(task)
