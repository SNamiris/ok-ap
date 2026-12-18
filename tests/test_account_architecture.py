"""账号能力可独立复用，具体业务的互斥和调度由调用方负责。"""

import ast
import unittest
from dataclasses import asdict, fields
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

    def test_scheduler_uses_runtime_data_only(self):
        from src.super_queue.model import Member, Plan
        from src.super_queue.scheduler import Scheduler, State

        source = Plan((Member("route", "R"), Member("patrol", "P")), production=False)
        state = Scheduler(State(source)).state
        self.assertEqual(state.plan, source)
        self.assertIsNot(state.plan.members[0].options, source.members[0].options)
        for model in (Plan, Member):
            self.assertTrue({"account", "account_id", "username"}.isdisjoint(f.name for f in fields(model)))
        with self.assertRaises((TypeError, ValueError)):
            Plan.parse({**asdict(source), "account": "other"})
        tree = ast.parse((ROOT / "src/super_queue/scheduler.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                self.assertFalse((node.module or "").startswith(("src.account", "src.tasks", "src.gui")))
            if isinstance(node, ast.Attribute):
                self.assertNotIn(node.attr, {"account", "account_id", "username", "current_user"})

    def test_single_execution_and_members_never_choose_or_switch_accounts(self):
        forbidden = {
            "account_key",
            "resolve_account_id",
            "resolve_registered_account",
            "read_account_snapshot",
            "load_overrides",
            "get_account_list",
            "prepare_account_switch",
            "login_account",
            "login_flow",
            "_multi_account",
            "support_multi_account",
            "legacy_daily_enabled",
            "has_legacy_batch",
            "run_batch",
        }
        targets = {
            "tasks/onetime/super_queue_task.py": {
                "_run_plan",
                "_load",
                "_dispatch",
                "_skip_token",
                "_run_member",
                "_check_home",
                "_produce",
                "_execute",
            },
            "tasks/queue_members.py": {"task", "bind_task"},
            "tasks/onetime/daily_task.py": {"run", "should_ensure_main_on_start"},
            "tasks/daily/queue_adapter.py": {"_expand", "expand_daily", "execute_daily_step", "_commission"},
            "route/queue_adapter.py": {"execute_route", "_prepare_difficulties"},
            "patrol/queue_adapter.py": {"execute_patrol"},
        }
        for filename, names in targets.items():
            tree = ast.parse((ROOT / "src" / filename).read_text(encoding="utf-8"))
            methods = {node.name: node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}
            for name in names:
                with self.subTest(filename=filename, method=name):
                    for node in ast.walk(methods[name]):
                        if isinstance(node, (ast.Name, ast.Attribute)):
                            self.assertNotIn(node.id if isinstance(node, ast.Name) else node.attr, forbidden)
                        if isinstance(node, ast.Constant) and isinstance(node.value, str):
                            self.assertNotIn(node.value, {"多账户模式", "多账户独立配置", "账号列表"})
                        if isinstance(node, ast.Attribute) and node.attr == "account":
                            self.assertFalse(isinstance(node.value, ast.Attribute) and node.value.attr == "plan")
