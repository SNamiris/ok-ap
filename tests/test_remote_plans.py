import json
from dataclasses import replace
from datetime import UTC, datetime
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch

from src.account.session import bind_session
from src.config import config
from src.core.queue_plans import write_lock
from src.data.home_products import CONTINUOUS, MODE_KEY, QUEUE_KEY
from src.remote.plans import PlanConflict, PlanInputError, PlanService
from src.super_queue.model import Member, Plan, Schedule
from src.super_queue.scheduler import History
from src.super_queue.store import TimingStore, load_plan, plan_revision, save_plan
from tests.test_super_queue_host import QueueFixture

NOW = datetime(2026, 12, 17, 20, 5, tzinfo=UTC).timestamp()
UID = "acc_00000000000a"


class PlanServiceCase(QueueFixture):
    def setUp(self):
        super().setUp()
        self.path = self.root / "plans.json"
        accounts = {
            "account_registry": {UID: {"username": "private-login"}},
            "accounts": {UID: {"DailyTask": {"家园每日": False, "自动买种子": True}}},
        }
        (self.root / "accounts.json").write_text(json.dumps(accounts), encoding="utf-8")
        self.enterContext(patch("src.remote.plans.time", return_value=NOW))
        self.service = PlanService(path=self.path, executor=self.executor)
        self.plan = Plan((self.member,), production=False, offset=480)
        self.save(self.plan)

    def save(self, plan):
        self.assertTrue(save_plan("P", plan, self.path, overwrite=True))

    def read(self):
        return load_plan("P", self.path)

    def register_tasks(self):
        tasks = {}
        for module, key in config["onetime_tasks"]:
            if module.startswith("src.tasks.test.") or key in ("SuperQueueTask", "HomeProductionTask"):
                continue
            task = getattr(import_module(module), key)(self.executor, self.app)
            if not task.visible:
                continue
            task.config = dict(task.default_config)
            task.tr = str
            tasks[key] = task
            self.executor.onetime_tasks.append(task)
        return tasks

    def request(self, op, **fields):
        return {"plan_id": self.plan.id, "revision": plan_revision(self.read()), "op": op, **fields}

    def add(self, task):
        return self.service.edit(self.request("add", task_id="a" * 32, clock="04:05"), task=task)

    def test_static_preview_redacts_settings_and_does_not_load_users_code(self):
        route = Member("route", "f" * 32, options={"custom": "secret"})
        step = Member(
            "daily_step", "seed", label="家园每日", options={"section": "家园每日", "settings": {"备注": "secret"}}
        )
        group = Member(
            "group", "one", children=(route, route.copy_row(), step), min_cycle_ms=42000, label="private-login route"
        )
        plan = replace(self.plan, members=(group,))
        self.save(plan)
        with (
            patch(
                "src.route.store.route_store.load",
                return_value=SimpleNamespace(name="采集", runnable=True, directory=self.root, type_id="collect"),
            ) as metadata,
            patch("src.core.local_meta.local_package", side_effect=AssertionError),
        ):
            preview = self.service.detail(plan.id)
        metadata.assert_called_once_with(route.target, initialize_meta=False)
        row = preview["members"][0]
        self.assertEqual(row["min_cycle_ms"], 42000)
        self.assertEqual(row["trigger"], "循环")
        self.assertEqual(row["risks"], sorted(["购买种子", "收集"]))
        self.assertEqual([c["name"] for c in row["children"]], ["采集", "采集", "自动买种子"])
        self.assertNotIn("account", preview)
        for private in ("secret", "options", "private-login", "备注"):
            self.assertNotIn(private, json.dumps(preview, ensure_ascii=False))
        self.assertEqual(self.service.plans(), [{k: v for k, v in preview.items() if k != "members"}])
        self.assertEqual(self.service.load(plan.id, preview["revision"]), plan)

    def test_stale_revision_ambiguous_and_missing_plan(self):
        with self.assertRaises(PlanConflict):
            self.service.load(self.plan.id, "old")
        with self.assertRaises(ValueError):
            self.service.load(self.plan.id, None)
        with self.assertRaises(KeyError):
            self.service.detail("b" * 32)
        with self.assertRaises(ValueError):
            self.service.detail("P")
        save_plan("P2", self.plan, self.path)
        with self.assertRaises(PlanConflict):
            self.add(self.child)

    def test_schedule_lifecycle_and_arming_excludes_the_current_slot(self):
        response = self.add(self.child)
        schedule = response["schedule"]
        self.assertEqual(schedule["revision"], response["plan"]["revision"])
        self.assertEqual(response["plan"]["revision"], plan_revision(self.read()))
        self.assertFalse(schedule["wake"])
        self.assertEqual(schedule["next_at"], NOW)
        self.assertEqual(schedule["zone"], "UTC+08:00")
        self.assertEqual(self.service.schedules(self.plan.id), [schedule])
        self.assertEqual(self.service.schedules(), [schedule])

        def change(op):
            return self.service.edit(self.request(op, member_id=schedule["id"]))["schedule"]

        armed = change("wake_on")
        self.assertTrue(armed["wake"])
        self.assertEqual(armed["wake_since"], NOW)
        self.assertEqual(armed["next_at"], NOW + 86400)
        self.assertIsNone(change("disable")["next_at"])
        with patch("src.remote.plans.time", return_value=NOW + 30):
            enabled = change("enable")
        self.assertTrue(enabled["enabled"])
        self.assertEqual(enabled["wake_since"], NOW + 30)
        self.assertFalse(change("wake_off")["wake"])
        TimingStore(self.read()).save({schedule["id"]: History(last_slot=NOW, start=NOW)})
        self.assertEqual(self.service.schedules()[0]["next_at"], NOW + 86400)
        self.assertIsNone(change("delete"))
        self.assertEqual(self.read(), self.plan)
        self.assertEqual(self.service.schedules(), [])

    def test_create_and_arm_in_one_save_skips_the_current_slot(self):
        request = self.request("add", task_id="a" * 32, clock="04:05", wake=True)
        with patch("src.remote.plans.save_plan", wraps=save_plan) as save:
            result = self.service.edit(request, task=self.child)
        save.assert_called_once()
        self.assertTrue(self.read().members[-1].schedule.wake)
        self.assertEqual(result["schedule"]["wake_since"], NOW)
        self.assertEqual(result["schedule"]["next_at"], NOW + 86400)
        self.assertEqual(result["plan"]["revision"], plan_revision(self.read()))
        with self.assertRaises(PlanConflict):
            self.service.edit(request, task=self.child)
        self.assertEqual(len(self.service.schedules()), 1)

    def test_rejected_wake_choice_never_creates_a_partial_schedule(self):
        original = self.read()
        for choice in (1, "false", None):
            with self.subTest(choice=choice), self.assertRaises(PlanInputError):
                self.service.edit(self.request("add", task_id="a" * 32, clock="04:05", wake=choice), task=self.child)
            self.assertEqual(self.read(), original)
        row = self.service.edit(self.request("add", task_id="a" * 32, clock="04:05", wake=False), task=self.child)
        self.assertFalse(row["schedule"]["wake"])
        with self.assertRaises(PlanInputError):
            self.service.edit(self.request("enable", member_id=row["schedule"]["id"], wake=True))

    def test_compare_and_swap_keeps_concurrent_desktop_edit(self):
        with write_lock(self.path), self.assertRaises(PlanConflict):
            self.add(self.child)
        self.assertEqual(self.read(), self.plan)
        changed = replace(self.plan, offset=None)

        def race(*args, **kwargs):
            self.save(changed)
            return save_plan(*args, **kwargs)

        with patch("src.remote.plans.save_plan", side_effect=race), self.assertRaises(PlanConflict):
            self.add(self.child)
        self.assertEqual(self.read(), changed)

    def test_desktop_recurring_and_expired_rules_remain_distinct(self):
        rules = (
            Schedule(mode="once", day="2026-12-17", clock="04:05"),
            Schedule(mode="weekly", weekday=4, clock="04:05"),
            Schedule(mode="interval", day="2026-12-18", clock="04:10", interval=1800),
        )
        self.save(replace(self.plan, members=tuple(replace(self.member.copy_row(), schedule=rule) for rule in rules)))
        rows = self.service.schedules()
        self.assertEqual([row["next_at"] for row in rows], [None, NOW, NOW + 300])
        self.assertEqual([row["mode"] for row in rows], ["once", "weekly", "interval"])
        preview = self.service.detail(self.plan.id)
        self.assertEqual(
            [row["trigger"] for row in preview["members"]], ["2026-12-17 04:05", "周五 04:05", "每 1800 秒"]
        )
        self.service.edit(self.request("disable", member_id=rows[1]["id"]))
        self.assertEqual([row.schedule for row in self.read().members], list(rules))

    def test_only_valid_requests_can_modify_timers(self):
        body = self.request("add", clock="04:05", task_id="a" * 32)
        for fields in ({"op": "unknown"}, {"options": {}}, {"clock": "4:5"}, {"clock": "24:00"}, {"task_id": "Sample"}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.service.edit({**body, **fields}, task=self.child)
        for task in (self.host, self.production, None):
            with self.subTest(task=type(task)), self.assertRaises(ValueError):
                self.service.edit(body, task=task)
        with self.assertRaises(PlanConflict):
            self.service.edit(body, task=object())
        with self.assertRaises(KeyError):
            self.service.edit(self.request("delete", member_id=self.member.id))
        self.assertEqual(self.read(), self.plan)

    def test_schedule_timing_follows_the_session_without_changing_the_plan(self):
        schedule = self.add(self.child)["schedule"]
        self.assertNotIn("account", schedule)
        row = schedule["id"]
        TimingStore(self.read(), account_id=UID).save({row: History(last_slot=NOW, start=NOW)})
        self.assertEqual(self.service.schedules(), [schedule])
        bind_session(self.executor, UID)
        self.assertEqual(self.service.schedules(), [{**schedule, "next_at": NOW + 86400}])
        result = self.service.edit(self.request("enable", member_id=row))
        self.assertEqual(result["schedule"], self.service.schedules()[0])
        bind_session(self.executor, "")
        self.assertEqual(self.service.schedules(), [schedule])

    def test_daily_preview_follows_session_overrides_without_saving_them(self):
        daily = self.register_tasks()["DailyTask"]
        daily.config["自动买种子"] = False
        bind_session(self.executor, UID)
        schedule = self.add(daily)["schedule"]
        self.assertEqual(self.read().members[-1].options, {})
        preview = self.service.detail(self.plan.id)
        self.assertIn("购买种子", preview["members"][-1]["risks"])
        for private in ("private-login", UID):
            self.assertNotIn(private, json.dumps(preview, ensure_ascii=False))
            self.assertNotIn(private, self.path.read_text(encoding="utf-8"))
        bind_session(self.executor, "")
        unbound = self.service.detail(self.plan.id)
        self.assertNotIn("购买种子", unbound["members"][-1]["risks"])
        self.assertEqual(unbound["revision"], preview["revision"])
        self.service.edit(self.request("wake_on", member_id=schedule["id"]))
        self.assertTrue(self.service.schedules()[0]["wake"])

    def test_every_business_entry_becomes_a_finite_schedule(self):
        tasks = self.register_tasks()
        tasks["RunRouteTask"].config.update({"路线队列": ["A", "A", "B"], "循环运行": True, "最短循环时间 (ms)": 12345})
        tasks["RunPatrolTask"].config.update({"巡游队列": ["P", "P"], "超视距定位": True})
        item = {"building": "mill", "product": "salt", "quantity": 3}
        tasks["HomeProductionQueueTask"].config.update({MODE_KEY: CONTINUOUS, QUEUE_KEY: [item]})
        header = SimpleNamespace(runnable=True, name="route", directory=self.root, type_id="shiny")
        with (
            patch("src.route.store.route_store.load", return_value=header) as route,
            patch("src.patrol.store.patrol_store.load", return_value=header) as patrol,
        ):
            for key, task in tasks.items():
                with self.subTest(key=key):
                    self.add(task)
            for loader in (route, patrol):
                self.assertTrue(loader.called)
                self.assertTrue(all(call.kwargs == {"initialize_meta": False} for call in loader.call_args_list))
        saved = self.read()
        rows = dict(zip(tasks, saved.members[1:], strict=True))
        self.assertTrue(all(r.schedule and not r.schedule.wake for r in rows.values()))
        route_group = rows["RunRouteTask"]
        self.assertEqual([r.target for r in route_group.children if r.kind == "route"], ["A", "A", "B"])
        self.assertEqual(route_group.min_cycle_ms, 12345)
        self.assertEqual([r.target for r in rows["RunPatrolTask"].children], ["P", "P"])
        self.assertEqual(rows["HomeProductionQueueTask"].options, {"queue": [item]})
        self.assertEqual(rows["HomeHatchTask"].target, "hatch")
        self.assertEqual(rows["HomeHatchTask"].options, {"settings": {}})
        self.assertNotIn("LegacyIncubateShortcut", rows)
        self.assertEqual(rows["HomeOrderTask"].kind, "task")
        self.host._load(saved)

    def test_hatch_previews_only_report_card_use_when_refilling(self):
        hatch = self.register_tasks()["HomeHatchTask"]
        timer = self.add(hatch)["schedule"]
        self.assertEqual(timer["name"], "自动孵化")
        self.assertFalse(self.service.detail(self.plan.id)["members"][-1]["risks"])
        hatch.config["孵化模式"] = "领取并补蛋"
        self.assertIn("消耗星结卡", self.service.detail(self.plan.id)["members"][-1]["risks"])
        self.assertEqual(self.read().members[-1].options, {"settings": {}})

    def test_missing_route_or_empty_production_plan_rejected_before_write(self):
        tasks = self.register_tasks()
        route = tasks["RunRouteTask"]
        route.config["路线队列"] = ["missing"]
        with (
            patch("src.route.store.route_store.load", side_effect=ValueError("secret")),
            self.assertRaisesRegex(PlanInputError, "^路线或巡游无法运行。$"),
        ):
            self.add(route)
        with self.assertRaises(ValueError):
            self.add(tasks["HomeProductionQueueTask"])
        self.assertEqual(self.read(), self.plan)
