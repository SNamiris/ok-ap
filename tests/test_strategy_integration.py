"""Exercise strategy selection through real workshop releases and the queue executor."""

import hashlib
from contextlib import chdir
from pathlib import Path
from unittest.mock import Mock, patch

from src.account.session import bind_session
from src.account.store import resolve_account_id
from src.data.game_map import map_catalog
from src.patrol import PatrolPoint, PatrolScheduler, PatrolStore
from src.remote.plans import PlanService
from src.route.collect_scheduler import CollectScheduler
from src.route.store import RoutePose, RouteStore
from src.super_queue.model import Member, Plan
from src.super_queue.shiny import shiny_guard
from src.super_queue.store import load_plan, save_plan
from src.workshop import installer, package
from tests.test_super_queue_host import QueueFixture


class StrategyIntegration(QueueFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(chdir(self.root))
        self.uid = resolve_account_id("sample", create_if_missing=True)
        bind_session(self.host, self.uid)
        self.host.logger = Mock()
        self.host.loop = Mock(return_value=range(12))
        self.host._can_drive = Mock(return_value=True)
        self.host._set_mounted = Mock(return_value=True)
        self.host.teleport_to = Mock()
        self.host.replay_segment = Mock()
        self.host.custom_step = Mock()
        self.collect = self.enterContext(patch.object(CollectScheduler, "_collect", autospec=True))
        self.enterContext(patch("src.patrol.scheduler.request_map", return_value=None))
        self.enterContext(patch("src.patrol.scheduler.save_report", return_value=Path("report")))
        self.enterContext(patch.object(PatrolScheduler, "go_to_start", autospec=True))
        self.fly = self.enterContext(patch.object(PatrolScheduler, "go_to_point", autospec=True))

    @staticmethod
    def make_source(kind):
        if kind == "route":
            store = RouteStore()
            area = map_catalog()[100000]
            waypoint = area.waypoint(1000003)
            route = store.create("河岸", area, waypoint, waypoint.spawn_xz, type_id="collect")
            x, z = route.origin
            return store.save_segment(route, 0, [RoutePose((x, z), False), RoutePose((x + 15, z), False)]).directory
        store = PatrolStore()
        patrol = store.create("山谷", 200000, 2000001)
        x, z = patrol.origin
        return store.update(
            patrol, points=(PatrolPoint(x + 18, z),), options={"cruise_speed": 15, "switch_interval": 0}
        ).directory

    @staticmethod
    def release(folder, kind, version):
        manifest = {**package.suggest_manifest(folder, kind), "version": f"{version}.0.0"}
        data = package.build_package(folder, manifest)
        return data, {
            "work_id": 1 if kind == "route" else 2,
            "version_id": version,
            "version": manifest["version"],
            "type": kind,
            "sha256": hashlib.sha256(data).hexdigest(),
            "file_size": len(data),
        }

    @staticmethod
    def add_script(folder, kind):
        # A script may present exactly the same label and identifier as the built-in strategy.
        base = "DefaultScheduler" if kind == "route" else "PatrolScheduler"
        declaration = (
            "{'collect': {'name': '收集', 'scheduler': Custom}}"
            if kind == "route"
            else "{'name': '巡游', 'scheduler': Custom}"
        )
        (folder / "meta.py").write_text(
            f"from src.{kind} import {base}\n"
            "from pathlib import Path\n"
            "Path('script-loaded').touch()\n"
            f"class Custom({base}):\n"
            "    def run(self):\n"
            "        from .helper import step\n"
            "        self.task.custom_step(step)\n"
            f"META = {declaration}\n",
            encoding="utf-8",
        )
        (folder / "helper.py").write_text(f"step = {kind!r}\n", encoding="utf-8")

    def dispatch(self, plan, result="done"):
        self.host.pending_plan = plan
        outcome = self.host.run()
        self.assertEqual(outcome.status, "completed" if result == "done" else "partial")
        for row in plan.members:
            self.assertEqual(self.host.snapshot.history[row.id].result, result, self.host.snapshot.events)

    def assert_rejected_before_input(self, plan):
        self.dispatch(plan, "failed")
        self.host.ensure_main.assert_not_called()
        self.host.teleport_to.assert_not_called()
        self.host.replay_segment.assert_not_called()
        self.fly.assert_not_called()
        self.host.custom_step.assert_not_called()
        self.assertFalse(Path("script-loaded").exists())

    def test_local_and_installed_plain_members_share_one_queue_under_a_partial_hold(self):
        with patch("src.core.local_meta._load", side_effect=AssertionError("unexpected Python import")) as load:
            members = []
            for kind in ("route", "patrol"):
                source = self.make_source(kind)
                self.assertFalse((source / "meta.py").exists())
                data, _ = self.release(source, kind, 1)
                self.assertFalse(package.inspect_package(data)["sources"])
                row = installer.install(data)
                self.assertFalse(row["scripted"])
                for folder in (source, row["path"]):
                    members.append(Member(kind, folder.name, retries=0))
            plan = Plan(tuple(members), repeat=False, production=False)
            self.assertTrue(save_plan("混排", plan))
            preview = PlanService(executor=self.executor).detail(plan.id)
            self.assertEqual([row["name"] for row in preview["members"]], ["河岸", "河岸", "山谷", "山谷"])
            self.assertEqual([r["risks"] for r in preview["members"]], [["收集"], ["收集"], ["巡游"], ["巡游"]])
            shiny_guard.protect(self.uid, "map", 100000)
            self.assertFalse(shiny_guard.frozen(self.uid, plan.members))
            self.dispatch(load_plan("混排"))
            self.assertEqual(self.collect.call_count, 2)
            self.assertEqual(self.fly.call_count, 2)
            self.assertEqual([call.args[0].plan.options["cruise_speed"] for call in self.fly.call_args_list], [15, 15])
            self.assertFalse(list(Path("user_data").rglob("*.py")))
            load.assert_not_called()

    def test_saved_queue_does_not_run_a_new_script_before_its_own_release_is_approved(self):
        for kind in ("route", "patrol"):
            with self.subTest(kind=kind):
                source = self.make_source(kind)
                row = installer.install(*self.release(source, kind, 1))
                member = Member(kind, row["directory"], retries=0)
                plan = Plan((member,), repeat=False, production=False)
                self.assertTrue(save_plan(kind, plan))
                self.add_script(source, kind)
                update = installer.install(*self.release(source, kind, 2))
                self.assertEqual(update["directory"], member.target)
                self.assertTrue(update["scripted"])
                preview = PlanService(executor=self.executor).detail(plan.id)["members"][0]
                self.assertIn("自定义", preview["risks"][0])
                self.assert_rejected_before_input(load_plan(kind))
                installer.set_trust(row["id"], installer.inspect_installed(row["id"])["digest"])
                self.assertFalse(Path("script-loaded").exists())
                self.dispatch(load_plan(kind))
                self.host.custom_step.assert_called_once_with(kind)
                self.assertTrue(Path("script-loaded").is_file())
                self.host.ensure_main.reset_mock()
                self.host.custom_step.reset_mock()
                Path("script-loaded").unlink()
