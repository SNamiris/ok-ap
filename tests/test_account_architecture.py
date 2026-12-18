"""账号能力可独立复用，具体业务的互斥和调度由调用方负责。"""

import ast
import unittest
from importlib.util import resolve_name
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class AccountDependencyTests(unittest.TestCase):
    def test_account_does_not_import_its_callers(self):
        forbidden = {"src.tasks", "src.gui", "src.home", "src.super_queue"}
        for path in (ROOT / "src/account").rglob("*.py"):
            package = ".".join(path.parent.relative_to(ROOT).parts)
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.ImportFrom):
                    module = resolve_name("." * node.level + (node.module or ""), package)
                    names = [f"{module}.{item.name}" for item in node.names]
                elif isinstance(node, ast.Import):
                    names = [item.name for item in node.names]
                else:
                    continue
                for name in names:
                    with self.subTest(path=path.name, line=node.lineno, dependency=name):
                        self.assertNotIn(".".join(name.split(".")[:2]), forbidden)
