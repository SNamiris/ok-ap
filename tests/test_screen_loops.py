"""Project regression checks for game input and frame polling."""

import ast
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from src.core.base_game_task import BaseGameTask
from src.interaction.key import InputReleaseError, move_keys

GAME_INPUTS = {
    "click",
    "click_box",
    "click_at",
    "click_at_box",
    "click_relative",
    "click_with_alt",
    "middle_click",
    "back",
    "send_key",
    "send_key_down",
    "press_key",
    "scroll",
    "scroll_relative",
    "swipe",
    "smooth_drag",
}


def _method(statement):
    if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call):
        return getattr(statement.value.func, "attr", None)
    return None


def _screen_loop(node):
    return (
        isinstance(node, ast.For)
        and isinstance(node.iter, ast.Call)
        and getattr(node.iter.func, "attr", None) == "loop"
    )


def _single_input_exits(tree):
    """Catch the former example of breaking as soon as a click is dispatched."""
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Expr) or _method(node) not in GAME_INPUTS:
            continue
        block = parents[node]
        for field in ("body", "orelse"):
            statements = getattr(block, field, None)
            if not isinstance(statements, list) or node not in statements:
                continue
            after = statements[statements.index(node) + 1 :]
            following = next((line for line in after if _method(line) != "sleep"), None)
            if _screen_loop(following):
                yield node.lineno
            if isinstance(following, (ast.Break, ast.Return)):
                parent = block
                while parent in parents and not isinstance(parent, (ast.For, ast.While, ast.FunctionDef)):
                    parent = parents[parent]
                if _screen_loop(parent):
                    yield node.lineno


class ScreenLoopTests(unittest.TestCase):
    def test_no_legacy_game_waits_or_action_callbacks(self):
        forbidden = {
            "wait_until",
            "wait_feature",
            "wait_click",
            "wait_click_feature",
            "wait_click_ocr",
            "wait_ocr",
            "wait_button",
            "wait_ui_stable",
            "_invoke_action",
            "wait_action_result",
            "wait_expectation",
            "wait_view",
            "wait_queue",
            "wait_for_feature",
            "wait_for_ocr",
        }
        for source in (
            "for frame in self.loop():\n if target(frame):\n  self.click(hit)\n  break",
            "self.send_key('f')\nself.sleep(1)\nfor frame in self.loop():\n pass",
        ):
            self.assertEqual(len(list(_single_input_exits(ast.parse(source)))), 1)

        bad = []
        root = Path(__file__).resolve().parents[1]
        for path in (*root.joinpath("src").rglob("*.py"), *root.joinpath("cloud").rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8-sig"))
            for lineno in _single_input_exits(tree):
                bad.append(f"{path.relative_to(root)}:{lineno} single input before exit or polling")
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    name = node.name
                elif isinstance(node, ast.Attribute):
                    name = node.attr
                elif isinstance(node, ast.Name):
                    name = node.id
                else:
                    continue
                if name in forbidden:
                    bad.append(f"{path.relative_to(root)}:{node.lineno} {name}")
        self.assertEqual(bad, [], "Game transitions must use fresh screenshots in task.loop")

    def test_movement_releases_only_accepted_keys_in_reverse_order(self):
        # 组合键按到一半被吞，或移动被取消，都必须释放已按下的键。
        for pressed, released, error, expected in (
            ([True, False], [True], None, "w"),
            ([True, True], [True, True], InterruptedError, "dw"),
            ([True, True], [False, False, True], InputReleaseError, "ddw"),
        ):
            with self.subTest(pressed=pressed, released=released):
                task = BaseGameTask(Mock(), Mock())
                device = task.executor.interaction
                device.send_key_down.side_effect = pressed
                device.send_key_up.side_effect = released
                interruption = InterruptedError if error is InterruptedError else None
                with patch("src.interaction.key.time.sleep", side_effect=interruption) as hold:
                    if error is None:
                        self.assertFalse(move_keys(task, "wd", 1))
                        hold.assert_not_called()
                    else:
                        with self.assertRaises(error):
                            move_keys(task, "wd", 1)
                        hold.assert_called_once_with(1)
                self.assertEqual(device.send_key_down.call_args_list, [call("w"), call("d")])
                self.assertEqual(device.send_key_up.call_args_list, [call(key) for key in expected])
