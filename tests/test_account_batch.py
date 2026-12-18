"""Batch editing and preflight use real temporary account and queue files, without a running game."""

import json
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

from src.account.store import AccountOverridesStore, registered_accounts
from src.core import queue_plans
from src.core.user_data import ACCOUNT_BATCHES_FILE, ACCOUNT_OVERRIDES_FILE, QUEUE_PLANS_FILE
from src.super_queue.model import Member, Plan, Schedule, new_id
from src.super_queue.store import load_plan, save_plan, select_plan, selected_plan
from src.tasks.account_batch_store import (
    AccountBatch,
    AccountBlock,
    BatchValidationError,
    batch_revision,
    delete_batch,
    load_batch,
    plan_references,
    prepare_batch,
    preview_batch,
    save_batch,
    saved_batches,
    select_batch,
    selected_batch,
    selected_block,
)

A, B = "acc_00000000000a", "acc_00000000000b"


class Task:
    default_config = {"count": 1}
    config = {"count": 2}


class AccountBatchTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / ACCOUNT_BATCHES_FILE.name
        self.plans = self.root / QUEUE_PLANS_FILE.name
        self.accounts = self.root / ACCOUNT_OVERRIDES_FILE.name
        self.registry: AccountOverridesStore = {
            "account_registry": {A: {"username": "first"}, B: {"username": "second"}},
            "inactive_account_ids": {},
            "accounts": {A: {"Task": {"count": "3"}}, B: {"Task": {"count": 4}}},
        }
        self.accounts.write_text(json.dumps(self.registry), encoding="utf-8-sig")
        route = Member("route", "folder", options={"nested": [1]}, schedule=Schedule(wake=True))
        self.plan = Plan((route,), production=False, repeat=False)
        self.assertTrue(save_plan("shared", self.plan, self.plans))
        self.first = AccountBlock(A, self.plan.id)
        self.second = self.first.copy_row(account_id=B)
        self.batch = AccountBatch("evening", (self.first, self.second, self.first.copy_row()))

    def save(self, batch, revision=None):
        return save_batch(
            batch, expected_revision=revision, path=self.path, plans_path=self.plans, accounts_path=self.accounts
        )

    def prepare(self, batch, block_id=None):
        return prepare_batch(batch, plans_path=self.plans, accounts_path=self.accounts, block_id=block_id)

    def files(self):
        return {p.name: p.read_bytes() for p in self.root.iterdir()}

    def test_strict_fields_types_and_ids(self):
        self.assertEqual(AccountBatch.parse(asdict(self.batch)), self.batch)
        self.assertNotEqual(self.first.id, self.batch.blocks[2].id)
        self.assertEqual(self.second.plan_id, self.first.plan_id)
        for change in ({"version": True}, {"version": 2}, {"name": " "}, {"id": ""}, {"members": []}, {"blocks": {}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                AccountBatch.parse({**asdict(self.batch), **change})
        for change in (
            {"account_id": "first"},
            {"account_id": "../other"},
            {"enabled": 1},
            {"use_overrides": "true"},
            {"plan_id": "shared"},
            {"id": None},
            {"username": "first"},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                AccountBlock.parse({**asdict(self.first), **change})
        with self.assertRaises(ValueError):
            AccountBlock.parse({"account_id": A, "plan_id": self.plan.id})
        with self.assertRaisesRegex(ValueError, "Duplicate.*#2"):
            replace(self.batch, blocks=(self.first, self.first))
        with self.assertRaisesRegex(ValueError, "#2"):
            AccountBatch.parse({**asdict(self.batch), "blocks": [asdict(self.first), {"id": self.second.id}]})

    def test_reference_only_save_selection_reorder_and_delete(self):
        select_plan("shared", self.plans)
        self.assertEqual(selected_batch(self.path), "")
        self.assertTrue(self.save(self.batch))
        self.assertEqual(list(saved_batches(self.path)), [self.batch])
        self.assertEqual(
            list(plan_references(self.plan.id, self.path)), [(self.batch, row) for row in self.batch.blocks]
        )
        raw = self.path.read_text(encoding="utf-8")
        for secret in ("first", "second", "folder", "members", "wake", "accounts"):
            self.assertNotIn(secret, raw)
        select_batch(self.batch.id, self.path, block_id=self.second.id)
        edited = replace(self.batch, name="renamed", blocks=(self.second, self.first))
        self.assertTrue(self.save(edited, batch_revision(self.batch)))
        self.assertEqual(load_batch(edited.id, self.path), edited)
        self.assertEqual(selected_batch(self.path), edited.id)
        self.assertEqual(selected_block(self.path), self.second.id)
        self.assertEqual(selected_plan(self.plans), "shared")
        self.assertTrue(delete_batch(edited.id, expected_revision=batch_revision(edited), path=self.path))
        self.assertEqual((selected_batch(self.path), selected_block(self.path)), ("", ""))
        with self.assertRaises(KeyError):
            load_batch(edited.id, self.path)
        self.assertEqual(load_plan("shared", self.plans), self.plan)
        self.assertEqual(registered_accounts(self.accounts), {A: "first", B: "second"})

    def test_deleted_selection_does_not_select_another_block(self):
        self.assertTrue(self.save(self.batch))
        select_batch(self.batch.id, self.path, block_id=self.first.id)
        edited = replace(self.batch, blocks=(self.second,))
        self.assertTrue(self.save(edited, batch_revision(self.batch)))
        self.assertEqual((selected_batch(self.path), selected_block(self.path)), (edited.id, ""))
        with self.assertRaises(ValueError):
            select_batch(edited.id, self.path, block_id=self.first.id)
        with self.assertRaises(ValueError):
            select_batch("", self.path, block_id=self.second.id)
        select_batch("", self.path)
        self.assertEqual(selected_batch(self.path), "")

    def test_stale_edits_and_name_collisions_cannot_overwrite_other_files_or_rows(self):
        self.assertTrue(self.save(self.batch))
        version = batch_revision(self.batch)
        self.assertFalse(self.save(self.batch))
        self.assertFalse(self.save(replace(self.batch, id=new_id())))
        other = replace(self.batch, id=new_id(), name="other")
        self.assertFalse(self.save(other, version))
        self.assertTrue(self.save(other))
        updated = replace(self.batch, name="current")
        self.assertTrue(self.save(updated, version))
        before = self.files()
        self.assertFalse(self.save(self.batch, version))
        self.assertFalse(self.save(replace(updated, name=other.name), batch_revision(updated)))
        self.assertFalse(delete_batch(self.batch.id, expected_revision=version, path=self.path))
        self.assertEqual(self.files(), before)
        self.assertEqual(list(saved_batches(self.path)), [updated, other])

    def test_lock_and_failed_atomic_replace_leave_previous_file_intact(self):
        self.assertTrue(self.save(self.batch))
        before = self.files()
        edited = replace(self.batch, name="revision")
        with queue_plans.write_lock(self.path), self.assertRaises(OSError):
            self.save(edited, batch_revision(self.batch))
        with patch("src.workshop.store.os.replace", side_effect=OSError), self.assertRaises(OSError):
            self.save(edited, batch_revision(self.batch))
        self.assertEqual(self.files(), before)

    def test_corrupt_or_duplicate_batch_records_are_never_overwritten(self):
        row = json.dumps(asdict(self.batch))
        uid = self.batch.id
        for text in ("[", "[]", '{"other":' + row + "}", f'{{"{uid}":{row},"{uid}":{row}}}'):
            self.path.write_text(text, encoding="utf-8")
            with self.assertRaises(ValueError):
                self.save(self.batch)
            self.assertEqual(self.path.read_text(encoding="utf-8"), text)

    def test_independent_shared_plan_and_account_snapshots_while_sources_change(self):
        before = self.files()
        prepared = self.prepare(self.batch)
        self.assertEqual(self.files(), before)
        first, second, third = prepared.blocks
        self.assertEqual([row.username for row in prepared.blocks], ["first", "second", "first"])
        self.assertEqual([row.scope.config_for(Task())["count"] for row in prepared.blocks], [3, 4, 3])
        self.assertEqual(first.scope.config_for(Task(), {"count": 9})["count"], 9)
        self.assertNotIn("first", repr(prepared))
        self.assertEqual(first.plan, second.plan)
        self.assertNotIn("account", asdict(first.plan))
        first.plan.members[0].options["nested"].append(2)
        self.assertEqual(second.plan.members[0].options["nested"], [1])
        self.assertEqual(third.plan, self.plan)
        self.registry["account_registry"][A]["username"] = "renamed"
        self.accounts.write_text(json.dumps(self.registry))
        self.assertEqual(third.username, "first")
        self.assertEqual(third.scope.config_for(Task())["count"], 3)
        self.assertNotEqual(self.prepare(self.batch).revision, prepared.revision)

    def test_disabled_overrides_keep_identity_and_do_not_affect_launch_revision(self):
        batch = replace(self.batch, blocks=(replace(self.first, use_overrides=False),))
        prepared = self.prepare(batch)
        scope = prepared.blocks[0].scope
        self.assertEqual((scope.account_id, scope.username), (A, "first"))
        self.assertEqual(scope.config_for(Task())["count"], 2)
        self.accounts.write_text(json.dumps({**self.registry, "accounts": {}}))
        self.assertEqual(self.prepare(batch).revision, prepared.revision)
        self.accounts.write_text("{}")
        with self.assertRaises(BatchValidationError):
            self.prepare(batch)

    def test_launch_revision_checks_overrides_without_hashing_unrelated_accounts(self):
        initial = self.prepare(self.batch).revision
        self.registry["account_registry"]["acc_00000000000c"] = {"username": "unrelated"}
        self.accounts.write_text(json.dumps(self.registry))
        self.assertEqual(self.prepare(self.batch).revision, initial)
        updated = json.loads(self.accounts.read_bytes())
        updated["accounts"][B]["Task"]["count"] = 11
        self.accounts.write_text(json.dumps(updated))
        self.assertNotEqual(self.prepare(self.batch, self.first.id).revision, initial)

    def test_run_one_uses_the_full_enabled_revision_and_never_substitutes_a_different_block(self):
        other = replace(self.plan, id=new_id())
        self.assertTrue(save_plan("other", other, self.plans))
        second = replace(self.second, plan_id=other.id)
        batch = replace(self.batch, blocks=(self.first, second))
        prepared = self.prepare(batch)
        single = self.prepare(batch, self.first.id)
        self.assertEqual([item.block for item in single.blocks], [self.first])
        self.assertEqual(single.revision, prepared.revision)
        disabled = replace(batch, blocks=(self.first, replace(second, enabled=False)))
        previous = self.prepare(disabled).revision
        self.assertTrue(save_plan("other", replace(other, repeat=True), self.plans, overwrite=True))
        self.assertNotEqual(self.prepare(batch, self.first.id).revision, prepared.revision)
        self.assertEqual(self.prepare(disabled).revision, previous)
        for selected in (second.id, new_id(), ""):
            with self.assertRaises(BatchValidationError):
                self.prepare(disabled, selected)

    def test_editable_preview_drafts_do_not_authorize_unsaved_references(self):
        draft = replace(self.plan, id=new_id())
        broken = replace(self.second, plan_id=draft.id)
        batch = replace(self.batch, blocks=(self.first, broken))
        before = self.files()
        preview = preview_batch(
            batch, plans_path=self.plans, accounts_path=self.accounts, drafts={draft.id: ("draft", draft)}
        )
        self.assertFalse(preview.issues)
        self.assertEqual(preview.blocks[1].plan_name, "draft")
        with self.assertRaises(BatchValidationError) as caught:
            self.prepare(batch)
        self.assertEqual([(issue.block_id, issue.index) for issue in caught.exception.issues], [(broken.id, 2)])
        with self.assertRaises(BatchValidationError):
            self.save(batch)
        self.assertEqual(len(self.prepare(batch, self.first.id).blocks), 1)
        disabled = replace(batch, blocks=(self.first, replace(broken, enabled=False)))
        self.assertEqual(len(self.prepare(disabled).blocks), 1)
        self.assertEqual(self.files(), before)

    def test_duplicate_id_invalid_dependency_and_missing_reference_are_distinct(self):
        raw = json.loads(self.plans.read_bytes())["shared"]
        malformed = {**raw, "members": [{**raw["members"][0], "depends_on": [new_id()]}]}
        reasons = []
        for data in ({"ok": raw, "bad": malformed}, {"bad": malformed}, {"shared": {**raw, "id": new_id()}}):
            self.plans.write_text(json.dumps(data))
            with self.assertRaises(BatchValidationError) as caught:
                self.prepare(self.batch)
            issues = caught.exception.issues
            self.assertEqual([issue.index for issue in issues], [1, 2, 3])
            reasons.append(issues[0].reason)
        self.assertEqual(len(set(reasons)), 3)
        self.plans.write_text(json.dumps({"renamed": raw}))
        self.assertEqual(self.prepare(self.batch).blocks[0].plan_name, "renamed")

    def test_preflight_requires_unique_registered_accounts_and_never_repairs_the_registry(self):
        for source in (
            {"inactive_account_ids": {"first": A, "second": B}, "accounts": self.registry["accounts"]},
            {"accounts": self.registry["accounts"]},
            {"account_registry": {A: {"username": "first"}, B: {"username": "first"}}},
        ):
            self.accounts.write_text(json.dumps(source))
            before = self.files()
            with self.assertRaises(BatchValidationError) as caught:
                self.prepare(self.batch)
            self.assertNotIn("first", str(caught.exception))
            self.assertEqual(self.files(), before)
        self.accounts.write_text("{")
        before = self.files()
        with self.assertRaises(ValueError):
            self.prepare(self.batch)
        self.assertEqual(self.files(), before)

    def test_empty_and_all_disabled_drafts_never_start(self):
        empty = replace(self.batch, blocks=())
        disabled = replace(self.batch, blocks=(replace(self.first, enabled=False),))
        with self.assertRaises(BatchValidationError):
            self.save(empty)
        self.assertTrue(self.save(disabled))
        for batch in (empty, disabled):
            with self.assertRaises(BatchValidationError):
                self.prepare(batch)

    def test_missing_sources_are_reported_together_without_creating_directories(self):
        missing = self.root / "missing"
        preview = preview_batch(
            self.batch, plans_path=missing / self.plans.name, accounts_path=missing / self.accounts.name
        )
        self.assertEqual([issue.index for issue in preview.issues], [1, 1, 2, 2, 3, 3])
        self.assertFalse(preview.blocks)
        self.assertFalse(missing.exists())
