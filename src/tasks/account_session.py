"""Account ownership of the shared home inventory."""

from src.account.store import account_key, load_overrides
from src.home.terminal import terminal_store


def resolve_ledger_accounts(ledger):
    """Normalize local labels registered after a rule was saved, without merging owners."""
    data = load_overrides()
    active = account_key(ledger.account, data)
    saved = {account_key(owner, data): rules for owner, rules in ledger.saved_rules.items()}
    if active in saved or len(saved) != len(ledger.saved_rules):
        raise ValueError("Ambiguous home account ownership")
    ledger.account = active
    ledger.saved_rules = saved


def prepare_account_switch(task, ctx):
    """A scripted login invalidates the current backpack counts."""
    store = ctx.host.home_store if ctx else terminal_store
    ledger = store.read()
    if ledger.unsettled:
        raise RuntimeError(task.tr("请先完成或取消家园待办再重新绑定。"))
    if ledger.updated:
        with store.edit() as current:
            current.stale = True
