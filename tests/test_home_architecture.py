"""Keep the planner, inventory and game controls independent of Qt task entries."""

import ast
import unittest
from importlib.util import resolve_name
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
HOME = SRC / "home"


def imports(path):
    package = ".".join(path.parent.relative_to(SRC.parent).parts)
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (name.name for name in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = resolve_name("." * node.level + (node.module or ""), package)
            yield from (f"{module}.{name.name}" for name in node.names)


class HomeDependencyTests(unittest.TestCase):
    def test_home_controls_never_depend_on_task_entries_or_calling_policies(self):
        for path in HOME.rglob("*.py"):
            forbidden = ["src.tasks", "src.gui"]
            if path.parent == HOME:
                forbidden.append("src.home.orders")
            if path.name in ("buildings.py", "production.py", "inventory.py", "workshop.py", "harvest.py", "forge.py"):
                forbidden.extend(("src.home.scheduler", "src.home.terminal"))
            for name in imports(path):
                with self.subTest(path=path.name, dependency=name):
                    self.assertFalse(any(name == prefix or name.startswith(prefix + ".") for prefix in forbidden))

    def test_planning_needs_only_recipe_data_and_the_standard_library(self):
        import sys

        for name in imports(HOME / "planner.py"):
            self.assertTrue(name.startswith("src.data.home_") or name.split(".")[0] in sys.stdlib_module_names, name)

    def test_item_browser_does_not_load_game_automation(self):
        for name in imports(SRC / "gui" / "home_item_grid.py"):
            self.assertFalse(name.startswith(("src.home.", "src.tasks.")), name)
