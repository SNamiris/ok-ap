"""Offline wake discovery, editor compare-and-swap and formal timing ownership."""

import json
import os
import subprocess
import sys
import unittest
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from src.account.session import bind_session
from src.core.user_data import ACCOUNT_BATCHES_FILE, ACCOUNT_OVERRIDES_FILE, QUEUE_PLANS_FILE, QUEUE_TIMING_FILE
from src.super_queue.model import Member, Plan, Schedule, digest, prepare_wakes
from src.super_queue.scheduler import History
from src.super_queue.store import TimingStore, load_plan, plan_revision, save_plan, saved_plans
from src.super_queue.wake import next_wakes, resolve_wake, scheduled_slots

ROOT = Path(__file__).resolve().parents[1]
DAY = 86400


class WakeTimeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / QUEUE_PLANS_FILE
        self.path.parent.mkdir(parents=True)
        self.timing = self.root / QUEUE_TIMING_FILE
        self.enterContext(patch("src.super_queue.store.QUEUE_TIMING_FILE", self.timing))
        self.paths = {"path": self.path, "timing_path": self.timing}
        self.now = datetime(2026, 12, 17, 20, 5, tzinfo=UTC).timestamp()
        self.schedule = Schedule(clock="04:05", wake=True)
        self.member = Member("route", "never-import", schedule=self.schedule)
        self.plan = Plan((self.member,), offset=480, production=False)

    def save(self, plan, name="home"):
        self.assertTrue(save_plan(name, plan, self.path, overwrite=True))

    def wakes(self, delta=0):
        return next_wakes(self.now + delta, **self.paths)

    def resolve(self, token, delta=0):
        return resolve_wake(token, self.now + delta, **self.paths)

    def test_schedule_fields_are_validated_and_disabled_by_default(self):
        for kwargs in (
            {"wake": "true"},
            {"wake": 1},
            {"wake_since": -1},
            {"wake_since": True},
            {"wake_since": float("nan")},
            {"wake_since": float("inf")},
            {"wake_since": 10**500},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                raw = asdict(self.plan)
                raw["members"][0]["schedule"].update(kwargs)
                Plan.parse(raw)
        raw = asdict(self.plan)
        raw["members"][0]["schedule"].pop("wake")
        raw["members"][0]["schedule"].pop("wake_since")
        self.assertFalse(Plan.parse(raw).members[0].schedule.wake)
        copied = replace(self.member, schedule=replace(self.schedule, wake_since=self.now)).copy_row()
        self.assertNotEqual(self.member.id, copied.id)
        self.assertEqual(copied.schedule, replace(self.schedule, wake=False))

    def test_new_and_reenabled_rows_never_catch_up_the_previous_occurrence(self):
        initial = prepare_wakes(self.plan, None, now=self.now - 60)
        self.save(initial)
        self.assertEqual(self.wakes()[0]["due"], self.now)
        edited = replace(self.plan, members=(replace(self.member, label="renamed"),))
        unchanged = prepare_wakes(edited, initial, now=self.now + 1)
        self.assertEqual(unchanged.members[0].schedule, replace(self.schedule, wake_since=self.now - 60))
        for previous in (
            None,
            replace(initial, id=Plan().id),
            replace(initial, offset=420),
            replace(initial, members=(replace(self.member, enabled=False),)),
            replace(initial, members=(replace(self.member, schedule=None),)),
            replace(initial, members=(replace(self.member, options={"changed": True}),)),
            replace(initial, members=(replace(self.member, schedule=replace(self.schedule, wake=False)),)),
            replace(initial, members=(replace(self.member, schedule=replace(self.schedule, clock="04:00")),)),
        ):
            with self.subTest(previous=previous):
                armed = prepare_wakes(edited, previous, now=self.now + 1)
                self.save(armed)
                self.assertEqual(self.wakes(2)[0]["due"], self.now + DAY)
                self.assertEqual(armed.members[0].schedule, replace(self.schedule, wake_since=self.now + 1))
        self.save(prepare_wakes(self.plan, None, now=self.now))
        self.assertEqual(self.wakes()[0]["due"], self.now + DAY)

    def test_only_eligible_rows_appear_and_the_future_token_is_rechecked(self):
        other = Member("daily_step", "seed", schedule=Schedule(clock="04:05"))
        disabled = Member("route", "off", schedule=self.schedule, enabled=False)
        ordinary = Member("patrol", "local")
        plan = replace(self.plan, members=(other, disabled, ordinary, self.member))
        self.save(plan)
        before = self.wakes(-30)
        self.assertEqual(len(before), 1)
        wake = before[0]
        self.assertEqual(set(wake), {"token", "due", "expires"})
        self.assertRegex(wake["token"], r"^[0-9a-f]{64}$")
        self.assertEqual(wake["due"], self.now)
        self.assertEqual(wake["expires"], self.now + 601)
        self.assertIsNone(self.resolve(wake["token"], -0.01))
        self.assertEqual(self.wakes(3)[0], wake)
        self.assertEqual(self.resolve(wake["token"], 600.999), (plan, {self.member.id: self.now}))
        self.assertIsNone(self.resolve(wake["token"], 601))
        self.assertEqual(self.wakes(601)[0]["due"], self.now + DAY)
        self.assertIsNone(self.resolve("0" * 64))
        self.save(replace(plan, members=(replace(self.member, label="changed"),)))
        self.assertIsNone(self.resolve(wake["token"]))
        self.path.unlink()
        self.assertEqual(self.wakes(), [])

    def test_same_plan_same_slot_merges_only_rows_still_due(self):
        strict = Member("daily_step", "seed", schedule=replace(self.schedule, grace=0))
        plan = replace(self.plan, members=(strict, self.member))
        self.save(plan)
        first, following = self.wakes()
        self.assertEqual(following["due"], self.now + DAY)
        self.assertEqual(self.resolve(first["token"], 0.99), (plan, {strict.id: self.now, self.member.id: self.now}))
        self.assertEqual(self.resolve(first["token"], 1), (plan, {self.member.id: self.now}))
        TimingStore(plan).save({self.member.id: History(last_slot=self.now), strict.id: History()})
        self.assertEqual(self.resolve(first["token"]), (plan, {strict.id: self.now}))
        self.assertIsNone(self.resolve(first["token"], 1))
        self.assertEqual(self.wakes(1), [following])

    def test_each_plan_has_a_distinct_token_and_duplicate_ids_are_ambiguous(self):
        self.save(self.plan)
        second = Plan((self.member,), offset=480, production=False)
        self.save(second, "other")
        first, other, *_ = self.wakes()
        self.assertNotEqual(first["token"], other["token"])
        self.assertEqual(self.resolve(first["token"])[0].id, self.plan.id)
        self.assertEqual({self.resolve(w["token"])[0].id for w in (first, other)}, {self.plan.id, second.id})
        self.save(self.plan, "other")
        self.assertEqual(self.wakes(), [])

    def test_periods_large_jumps_and_one_off_expiry(self):
        for mode, gap in (("daily", DAY), ("weekly", 7 * DAY), ("interval", 10), ("once", None)):
            rule = Schedule(mode, "04:05", "2026-12-18", weekday=4, interval=10, wake=True)
            row = replace(self.member, schedule=rule)
            with self.subTest(mode=mode):
                self.save(replace(self.plan, members=(row,)))
                self.assertEqual(self.wakes()[0]["due"], self.now)
                if gap:
                    self.assertEqual(self.wakes()[1]["due"], self.now + gap)
                else:
                    self.assertEqual(len(self.wakes()), 1)
                    self.assertFalse(self.wakes(601))
                if mode == "interval":
                    self.assertEqual(self.wakes()[0]["expires"], self.now + 10)
                    self.assertIsNone(self.resolve(self.wakes()[0]["token"], 10))
                    self.assertEqual([w["due"] for w in self.wakes(100005)], [self.now + 100000, self.now + 100010])

    def test_formal_slot_and_cooldown_filter_wakes_without_rewriting_history(self):
        rule = Schedule("interval", "04:05", "2026-12-18", interval=60, wake=True)
        row = replace(self.member, cooldown=125, schedule=rule)
        plan = replace(self.plan, members=(row,))
        self.save(plan)
        history = History(last_slot=self.now, start=self.now, end=self.now + 5)
        TimingStore(plan).save({row.id: history})
        before = self.timing.read_bytes()
        self.assertEqual([w["due"] for w in self.wakes(60)], [self.now + 180])
        self.assertEqual(self.timing.read_bytes(), before)
        history.last_slot = self.now + 12000
        self.assertEqual(scheduled_slots(row, history, self.now, 480), (None, self.now + 12060))
        off = replace(row, schedule=replace(rule, wake=False))
        self.assertEqual(scheduled_slots(off, History(), self.now, 480, wake=True), (None, None))
        self.assertEqual(scheduled_slots(off, History(), self.now, 480)[0], self.now)

    def test_offline_tokens_are_shared_but_online_claims_use_only_the_current_session(self):
        self.save(self.plan)
        owner = SimpleNamespace(onetime_tasks=[])
        token = self.wakes()[0]["token"]
        TimingStore(self.plan, account_id="first").save({self.member.id: History(last_slot=self.now)})
        bind_session(owner, "first")
        self.assertIsNone(resolve_wake(token, self.now, owner=owner, **self.paths))
        bind_session(owner, "second")
        expected = (self.plan, {self.member.id: self.now})
        self.assertEqual(resolve_wake(token, self.now, owner=owner, **self.paths), expected)
        self.assertEqual(self.resolve(token), expected)
        self.assertEqual([w["token"] for w in self.wakes() if w["due"] == self.now], [token])

    def test_bad_plans_do_not_activate_or_hide_an_eligible_plan(self):
        bad = Plan((replace(self.member, options={"amount": float("nan")}),))
        raw = {
            "broken": {},
            "nan": asdict(bad),
            "invalid": asdict(self.plan) | {"version": 1},
            "test": asdict(self.plan),
        }
        self.path.write_text(json.dumps(raw), encoding="utf-8")
        self.assertEqual(list(saved_plans(self.path)), [("test", self.plan)])
        self.assertEqual(self.resolve(self.wakes()[0]["token"]), (self.plan, {self.member.id: self.now}))

    def test_revision_checked_inside_writer_lock(self):
        self.save(self.plan)
        version = plan_revision(self.plan)
        edited = replace(self.plan, threshold=42)
        self.assertTrue(save_plan("home", edited, self.path, overwrite=True, expected_revision=version))
        self.assertNotEqual(version, plan_revision(edited))
        self.assertFalse(save_plan("home", self.plan, self.path, overwrite=True, expected_revision=version))
        self.assertFalse(save_plan("absent", self.plan, self.path, overwrite=True, expected_revision=version))
        self.assertEqual(load_plan("home", self.path), edited)
        self.assertEqual(list(self.path.parent.glob("*.lock")), [])

    def test_switch_and_arming_time_do_not_reset_the_original_timing_key(self):
        before = replace(self.member, schedule=replace(self.schedule, wake=False))
        original = replace(self.plan, members=(before,))
        old_key = digest([self.plan.id, "", before.id, "route", "never-import", [480, "daily", "04:05"]])
        timing = TimingStore(original)
        self.assertEqual(timing.keys[before.id], old_key)
        timing.save({before.id: History(last_slot=self.now)})
        self.save(prepare_wakes(self.plan, original, now=self.now - 60))
        self.assertEqual(self.wakes()[0]["due"], self.now + DAY)

    def test_simultaneous_claims_cannot_overwrite_other_rows_or_reclaim_a_slot(self):
        first = TimingStore(self.plan)
        stale = TimingStore(self.plan)
        other = Plan((self.member,), offset=480)
        separate = TimingStore(other)
        records = {self.member.id: History(last_slot=self.now)}
        first.save(records)
        separate.save(records)
        with self.assertRaisesRegex(ValueError, "timing changed"):
            stale.save(records)
        self.assertEqual(len(json.loads(self.timing.read_bytes())), 2)
        first.save({self.member.id: History(last_slot=self.now, end=self.now + 1)})
        self.assertIsNone(TimingStore(other).load()[self.member.id].end)
        self.assertEqual(TimingStore(self.plan).load()[self.member.id].end, self.now + 1)

    def run_helper(self):
        return subprocess.run(
            [sys.executable, "-B", "-S", "-m", "src.super_queue.wake", "--next"],
            cwd=self.root,
            env=dict(os.environ, PYTHONPATH=str(ROOT)),
            capture_output=True,
            timeout=10,
            check=False,
        )

    def test_cli_never_runs_user_metadata_or_requires_qt_or_writes_runtime_data(self):
        self.save(self.plan)
        # Offline discovery neither loads the login registry nor expands account blocks.
        for path in (ACCOUNT_BATCHES_FILE, ACCOUNT_OVERRIDES_FILE):
            (self.root / path).write_text("unreadable-private-data")
        directory = self.root / "user_data" / "route" / "never-import"
        directory.mkdir(parents=True)
        (directory / "meta.py").write_text("raise AssertionError('metadata imported')")
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        result = self.run_helper()
        self.assertEqual(result.returncode, 0, result.stderr)
        response = json.loads(result.stdout)
        self.assertEqual(response["protocol"], 2)
        self.assertTrue(response["wakes"])
        self.assertNotIn(b"never-import", result.stdout)
        self.assertEqual({p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}, before)
        self.assertEqual(result.stderr, b"")

    def test_corrupt_timing_file_does_not_launch_or_print_private_data(self):
        self.save(self.plan)
        self.timing.parent.mkdir(parents=True)
        self.timing.write_text("corrupt-private-data")
        result = self.run_helper()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")
        self.assertNotIn(b"corrupt-private-data", result.stderr)
        self.assertEqual(self.timing.read_text(), "corrupt-private-data")
        key = digest([self.plan.id, "", self.member.id, "route", "never-import", [480, "daily", "04:05"]])
        self.timing.write_text(json.dumps({key: {"start": self.now}}))
        with self.assertRaisesRegex(ValueError, "timing entry"):
            self.wakes()
