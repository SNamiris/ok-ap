"""Share each session's home ledger between the terminal and executor."""

from pathlib import Path
from threading import RLock
from weakref import WeakValueDictionary

from src.account.store import is_account_id
from src.core.user_data import HOME_LEDGER_DIR
from src.home.terminal import TerminalStore

_stores: WeakValueDictionary[Path, TerminalStore] = WeakValueDictionary()
_lock = RLock()


def ledger_for(account: str, *, root: Path | None = None) -> TerminalStore:
    """Use a verified account ID or the local session, without resolving display names."""
    if account != "" and not is_account_id(account):
        raise ValueError("Invalid home account")
    home = (root if root is not None else HOME_LEDGER_DIR).absolute()
    directory = home / "accounts" / account if account else home / "local"
    path = directory / "terminal.json"
    with _lock:
        store = _stores.get(path)
        if store is None:
            # On Windows even a metadata probe can prevent an active store from replacing its file.
            for component in (directory.parent, directory, path):
                if component.is_symlink() or component.is_junction():
                    raise ValueError("Invalid home ledger directory")
            store = _stores[path] = TerminalStore(path, owner=account)
        return store
