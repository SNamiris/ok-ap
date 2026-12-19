"""Account settings and handoff through the public queue launchers, with temporary stores."""

from dataclasses import replace
from pathlib import Path
from unittest.mock import call, patch

from src.account import store as accounts
from src.account.session import bind_session, session_account
from src.home.account_ledger import ledger_for
from src.super_queue.control import prepare_batch_start, prepare_start
from src.super_queue.model import Member, Plan
from src.super_queue.store import TimingStore, save_plan
from src.tasks.account_batch_store import AccountBatch, AccountBlock
from src.tasks.queue_members import ReviewRequired
from tests.test_super_queue_host import QueueFixture

BOARD = 350000


class BatchIntegration(QueueFixture):
    def setUp(self):
        super().setUp()
        self.accounts = Path(accounts.get_store_path())
        self.assertTrue(self.accounts.is_relative_to(self.root))
        accounts.sync_account_list_text("alpha\nbravo")
        self.a, self.b = accounts.registered_accounts()
        self.login = self.enterContext(patch("src.tasks.account_batch.login_account"))

    def test_single_plan_uses_session_overrides_then_member_options_without_switching_accounts(self):
        accounts.set_account_task_overrides(self.a, "Sample", {"count": 8})
        accounts.set_account_task_overrides(self.b, "Sample", {"count": 6})
        bind_session(self.host, self.b)
        original = self.child.config
        seen = []
        self.child.run.side_effect = lambda: seen.append((self.child.current_account_id, self.child.config["count"]))
        order = Member("order", str(BOARD), options={"quantity": 3})
        plan = Plan((Member("task", self.member.target), self.member, order), repeat=False, production=False)

        prepare_start(self.host, plan)
        self.assertEqual(self.host.run().status, "completed")
        self.login.assert_not_called()
        self.assertEqual(seen, [(self.b, 6), (self.b, 4)])
        self.assertIs(self.child.config, original)
        self.assertEqual(original, {"count": 2})
        self.assertEqual(session_account(self.host), self.b)
        (request,) = ledger_for(self.b).read().pending
        self.assertEqual((request.owner, request.item, request.remaining), (order.id, BOARD, 3))
        self.assertFalse(ledger_for(self.a).path.exists() or self.home.path.exists())

    def test_failed_second_login_keeps_first_result_and_never_claims_the_next_cooldown(self):
        member = replace(self.member, cooldown=600)
        plan = Plan((member,), production=False, repeat=False)
        plans = self.root / "plans.json"
        self.assertTrue(save_plan("shared", plan, plans))
        batch = AccountBatch("evening", tuple(AccountBlock(uid, plan.id) for uid in (self.a, self.b, self.a)))
        self.login.side_effect = [True, False]

        prepare_batch_start(self.host, batch, plans_path=plans, accounts_path=self.accounts)
        with self.assertRaises(ReviewRequired):
            self.host.run()
        self.assertEqual(self.login.call_args_list, [call(self.host, "alpha"), call(self.host, "bravo")])
        self.child.run.assert_called_once()
        first, failed, last = self.host.batch_result.blocks
        self.assertEqual([first.status, failed.status, last.status], ["completed", "failed", "not_started"])
        self.assertEqual((failed.account_id, failed.phase), (self.b, "login"))
        self.assertIsNotNone(TimingStore(plan, account_id=self.a).load()[member.id].end)
        self.assertFalse(TimingStore(plan, account_id=self.b).load())
        self.assertFalse(ledger_for(self.b).path.exists())
        self.assertIsNone(self.host.pending_batch)
