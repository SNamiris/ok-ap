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
from src.route.registry import route_labels, route_scheduler
from src.route.shiny_scheduler import ShinyScheduler
from src.route.store import RoutePose, RouteStore
from src.super_queue.model import Member, Plan
from src.super_queue.shiny import ShinyGuard
from src.super_queue.store import load_plan, save_plan
from src.tasks.queue_members import ReviewRequired
from src.workshop import installer, package
from tests.test_super_queue_host import QueueFixture


class StrategyIntegration(QueueFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(chdir(self.root))
        self.guard = ShinyGuard(self.root / "holds.json")
        self.enterContext(patch("src.super_queue.shiny.shiny_guard", self.guard))
        self.enterContext(patch("src.tasks.onetime.super_queue_task.shiny_guard", self.guard))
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
        self.host.run()
        for row in plan.members:
            self.assertEqual(self.host.snapshot.history[row.id].result, result, self.host.snapshot.events)

    def assert_rejected_before_input(self, plan):
        self.host.ensure_main.reset_mock()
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
            self.guard.protect(self.uid, "map", 100000)
            self.assertFalse(self.guard.frozen(self.uid, plan.members))
            self.dispatch(load_plan("混排"))
            self.assertEqual(self.collect.call_count, 2)
            self.assertEqual(self.fly.call_count, 2)
            self.assertEqual([call.args[0].plan.options["cruise_speed"] for call in self.fly.call_args_list], [15, 15])
            self.assertFalse(list(Path("user_data").rglob("*.py")))
            load.assert_not_called()

    def test_switching_installed_route_updates_risk_and_factory_without_changing_recordings(self):
        source = self.make_source("route")
        row = installer.install(self.release(source, "route", 1)[0])
        routes = RouteStore()
        route = routes.load(row["directory"])
        member = Member("route", row["directory"])
        plan = Plan((member,), repeat=False, production=False)
        self.assertTrue(save_plan("切换", plan))
        plans = PlanService(executor=self.executor)
        before = route.segment(0)
        self.guard.protect(self.uid, "map", 100000)
        for type_id, factory in (
            ("collect", CollectScheduler),
            ("shiny", ShinyScheduler),
            ("collect", CollectScheduler),
        ):
            route = routes.set_type(route, type_id)
            self.assertEqual(self.guard.blocks(self.uid, member), type_id == "shiny")
            preview = plans.detail(plan.id)["members"][0]
            self.assertEqual(preview["risks"], ["刷闪（含战斗）" if type_id == "shiny" else "收集"])
            with route_scheduler(route) as resolved:
                self.assertIs(resolved, factory)
            self.assertEqual(route.segment(0), before)
            self.assertFalse(route.meta_file.exists())

    def test_installed_script_cannot_claim_a_builtin_name_or_reuse_approval_across_rollback(self):
        source = self.make_source("route")
        first = installer.install(*self.release(source, "route", 1))
        member = Member("route", first["directory"], retries=0)
        plan = Plan((member,), repeat=False, production=False)
        self.assertTrue(save_plan("同名", plan))
        self.add_script(source, "route")
        second = installer.install(*self.release(source, "route", 2))
        self.assertEqual(second["directory"], member.target)
        self.assertTrue(second["scripted"])
        route = RouteStore().load(member.target)
        self.assertEqual(route_labels(route)["collect"], "收集")
        preview = PlanService(executor=self.executor).detail(plan.id)["members"][0]
        self.assertEqual(preview["name"], "河岸")
        self.assertEqual(preview["risks"], ["自定义路线脚本"])
        self.guard.protect(self.uid, "risky", 100000)
        self.assertTrue(self.guard.blocks(self.uid, member))
        self.guard.clear(self.uid)
        self.assert_rejected_before_input(plan)
        installer.set_trust(first["id"], installer.inspect_installed(first["id"])["digest"])
        self.assertFalse(Path("script-loaded").exists())
        self.dispatch(load_plan("同名"))
        self.host.custom_step.assert_called_once_with("route")
        self.assertTrue(Path("script-loaded").is_file())
        self.host.custom_step.reset_mock()
        Path("script-loaded").unlink()
        plain, release = self.release(self.make_source("route"), "route", 3)
        self.assertFalse(installer.install(plain, release)["scripted"])
        restored = installer.rollback(first["id"])
        self.assertEqual(restored["version_id"], 2)
        self.assertFalse(restored["trusted"])
        self.assert_rejected_before_input(plan)
        self.assertFalse(installer.rollback(first["id"])["scripted"])
        self.guard.protect(self.uid, "risky", 100000)
        self.assertFalse(self.guard.blocks(self.uid, member))
        self.dispatch(load_plan("同名"))
        self.collect.assert_called_once()
        self.host.custom_step.assert_not_called()

    def test_unapproved_patrol_is_blocked_even_when_an_existing_data_member_uses_its_folder(self):
        source = self.make_source("patrol")
        row = installer.install(*self.release(source, "patrol", 1))
        plan = Plan((Member("patrol", row["directory"], retries=0),), repeat=False, production=False)
        self.add_script(source, "patrol")
        installer.install(*self.release(source, "patrol", 2))
        self.assert_rejected_before_input(plan)
        installer.set_trust(row["id"], installer.inspect_installed(row["id"])["digest"])
        self.dispatch(plan)
        self.host.custom_step.assert_called_once_with("patrol")
        self.fly.assert_not_called()

    def test_revoked_plain_releases_cannot_enter_the_game(self):
        for kind in ("route", "patrol"):
            with self.subTest(kind=kind):
                row = installer.install(*self.release(self.make_source(kind), kind, 1))
                installer.apply_updates([{"work_id": row["work_id"], "version_id": 1, "revoked": True}])
                plan = Plan((Member(kind, row["directory"], retries=0),), repeat=False, production=False)
                self.assert_rejected_before_input(plan)

    def test_route_keeps_the_approved_strategy_and_recording_during_hud_preparation(self):
        row = installer.install(self.release(self.make_source("route"), "route", 1)[0])
        member = Member("route", row["directory"], retries=0)
        plan = Plan((member,), repeat=False, production=False)
        segment = RouteStore().load(row["directory"]).segment(0)
        recording = row["path"] / "0001.jsonl"
        original = recording.read_bytes()

        def edit(**_):
            self.add_script(row["path"], "route")
            recording.write_bytes(b"changed during launch")

        self.host.ensure_main.side_effect = edit
        self.dispatch(plan)
        self.host.ensure_main.assert_called_once()
        self.collect.assert_called_once()
        self.assertEqual(self.host.replay_segment.call_args.args[2], segment)
        self.assertFalse(Path("script-loaded").exists())
        recording.write_bytes(original)
        self.host.ensure_main.side_effect = None
        self.host.teleport_to.reset_mock()
        self.host.replay_segment.reset_mock()
        self.assert_rejected_before_input(plan)

    def test_authorized_patrol_update_during_hud_rechecks_partial_hold_before_import(self):
        source = self.make_source("patrol")
        row = installer.install(*self.release(source, "patrol", 1))
        self.add_script(source, "patrol")
        release = self.release(source, "patrol", 2)

        def upgrade(**_):
            installer.install(*release)
            installer.set_trust(row["id"], installer.inspect_installed(row["id"])["digest"])

        member = Member("patrol", row["directory"], retries=0)
        self.guard.protect(self.uid, "risky", 100000)
        self.assertFalse(self.guard.blocks(self.uid, member))
        self.host.ensure_main.side_effect = upgrade
        self.host.pending_plan = Plan((member,), repeat=False, production=False)
        with self.assertRaises(ReviewRequired):
            self.host.run()
        self.assertTrue(installer.installed()[0]["trusted"])
        self.assertTrue(self.guard.blocks(self.uid, member))
        self.assertFalse(Path("script-loaded").exists())
        self.host.custom_step.assert_not_called()
        self.fly.assert_not_called()
