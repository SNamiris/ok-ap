"""Account ownership of the shared home inventory."""

from src.account.store import account_key, load_overrides
from src.home.terminal import terminal_store
from src.tasks.home_production.conflicts import pending_conflicts


def resolve_ledger_accounts(ledger):
    """Normalize local labels registered after a rule was saved, without merging owners."""
    data = load_overrides()
    active = account_key(ledger.account, data)
    saved = {account_key(owner, data): rules for owner, rules in ledger.saved_rules.items()}
    if active in saved or len(saved) != len(ledger.saved_rules):
        raise ValueError("Ambiguous home account ownership")
    ledger.account = active
    ledger.saved_rules = saved


def prepare_account_switch(task, ctx, *, previous=None, target=None):
    """A scripted login invalidates the current backpack counts."""
    store = ctx.host.home_store if ctx else terminal_store
    ledger = store.read()
    if ledger.unsettled:
        raise RuntimeError(task.tr("请先完成或取消家园待办再重新绑定。"))
    # The last confirmed login may differ from the shared terminal owner.
    # Do not switch away from, or into, an account with an unverified click.
    owners = {ledger.account, previous, target}
    if any(pending_conflicts(owner)[0] for owner in owners if owner is not None):
        raise RuntimeError(task.tr("生产与家园待办冲突"))
    if ledger.updated:
        with store.edit(account=ledger.account) as current:
            if current.unsettled:
                raise RuntimeError(task.tr("请先完成或取消家园待办再重新绑定。"))
            current.stale = True
