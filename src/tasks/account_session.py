"""Bind one launch to its settings and services outside of the scheduler."""

from copy import deepcopy
from dataclasses import dataclass, field, replace
from functools import cached_property
from pathlib import Path

from src.account.context import AccountScope
from src.account.session import active_account, bind_session, session_account
from src.account.settings import uses_account_settings
from src.account.store import read_account_snapshot, resolve_registered_account
from src.home.account_ledger import ledger_for
from src.home.terminal import TerminalStore
from src.super_queue.model import Plan
from src.super_queue.scheduler import QueueOutcome
from src.super_queue.store import TimingStore
from src.tasks.queue_members import ReviewRequired, validated_options


def verify_registration(host, scope: AccountScope, path=None):
    """Keep the frozen options, but recheck the identity before every dispatch."""
    try:
        registry = read_account_snapshot(path)
        uid = resolve_registered_account(scope.account_id, registry)
        if uid != scope.account_id or registry["account_registry"][uid]["username"] != scope.username:
            raise ValueError("Changed account binding")
    except (ValueError, OSError, KeyError) as exc:
        if session_account(host) == scope.account_id:
            bind_session(host, "")
        raise ReviewRequired(host.tr("运行记录已变化，请重新核对。")) from exc


def home_store_for(task, ctx=None, *, fallback=None):
    """A bound execution and a terminal's explicitly selected store take precedence."""
    if ctx is not None and (store := getattr(ctx.host, "home_store", None)) is not None:
        return store
    if (store := vars(task).get("active_store")) is not None:
        return store
    if fallback is not None:
        return fallback
    return ledger_for(session_account(task))


def _read_home(store, owner, tr):
    try:
        state = store.read()
        if state.account != owner:
            raise ValueError("Home account does not match the session")
        return state
    except (ValueError, OSError) as exc:
        raise ReviewRequired(tr("请核对账号与家园终端的归属。")) from exc


def prepare_account_switch(task, *, previous: str, target: str, departing=True):
    """Check both sides before the first login input. Never reassign another owner's ledger."""
    try:
        stores = {owner: ledger_for(owner) for owner in (previous, target)}
        for owner, store in stores.items():
            if _read_home(store, owner, task.tr).handoff_blocked:
                raise ReviewRequired(task.tr("请先核对家园待办，再切换账号。"))
        if departing:
            store = stores[previous]
            state = store.read()
            if state.updated and not state.stale:
                with store.edit(account=previous) as current:
                    if current.handoff_blocked:
                        raise ReviewRequired(task.tr("请先核对家园待办，再切换账号。"))
                    current.stale = True
    except (ValueError, OSError) as exc:
        raise ReviewRequired(task.tr("请核对账号与家园终端的归属。")) from exc


@dataclass
class QueueEnvironment:
    scope: AccountScope
    store: TerminalStore | None = None
    review: str = ""
    runtime: Plan | None = None
    outcome: QueueOutcome | None = None
    pause_after: bool = False
    accounts_path: Path | None = field(default=None, repr=False)
    _configs: dict[int, dict] = field(default_factory=dict, repr=False)

    @classmethod
    def current(cls, owner):
        """A standalone launch always follows the current executor session."""
        scope = AccountScope.load(session_account(owner))
        store = vars(owner).get("active_store") if owner is not None else None
        return cls(scope, store=store)

    def settings(self, task, options=None):
        """Freeze framework settings on first use. Never expose launch switches to a member."""
        values = validated_options(task, options or {})
        if id(task) not in self._configs:
            self._configs[id(task)] = self.scope.config_for(task)
        config = deepcopy(self._configs[id(task)])
        config.update(deepcopy(values))
        config.pop("Exit After Task", None)
        return self.scope, config

    def settings_sources(self, task, options=None):
        values = validated_options(task, options or {})
        record = (self.scope.lookup(type(task).__name__) or {}) if self.scope.lookup else {}
        sources = {}
        for key in task.default_config:
            if key in record and key != "Exit After Task" and not key.startswith("_"):
                source = "account"
            elif self.scope.account_id and uses_account_settings(task):
                source = "default"
            else:
                source = "task" if key in (task.config or {}) else "default"
            sources[key] = "member" if key in values else source
        return sources

    def compile(self, plan, executor, *, trial, tr) -> Plan:
        """Freeze the steps. Replenishment reads the execution account's live terminal rules."""
        if trial:
            plan = replace(
                plan, production=False, repeat=False, members=tuple(m for m in plan.members if not m.schedule)
            )
        elif plan.repeat:
            # The production preset supplies its own finite continuation. A
            # cycle-only plan has no other work to trigger a new rotation.
            enabled = [m for m in plan.members if m.enabled]
            if enabled and all(m.is_production_cycle and not m.schedule for m in enabled):
                plan = replace(plan, repeat=False)
        if any(
            action.kind == "daily_step" or (action.kind == "task" and action.target.endswith("DailyTask"))
            for member in plan.members
            for action in member.children or (member,)
        ):
            from src.tasks.daily.queue_adapter import expand_daily

            plan = expand_daily(plan, executor, environment=self)
        self.runtime = plan
        return self.runtime

    @cached_property
    def home_store(self):
        return self.store if self.store is not None else ledger_for(self.scope.account_id)

    def checked_home(self, tr):
        try:
            return _read_home(self.home_store, self.scope.account_id, tr)
        except (OSError, ValueError) as exc:
            raise ReviewRequired(tr("请核对账号与家园终端的归属。")) from exc

    def edit_home(self):
        return self.home_store.edit(account=self.scope.account_id)

    def timing(self, plan):
        # Use the saved member identity, including the original kind before preset expansion.
        return TimingStore(plan, account_id=self.scope.account_id)

    def attach(self, host, guard):
        host._guard_account = self.scope.account_id
        host.last_plan_account = self.scope.account_id
        if host.wake_active:
            self.check_access(host, guard)

    def check_access(self, host, guard):
        uid = self.scope.account_id
        if session_account(host) != uid:
            bind_session(host, "")
            raise ReviewRequired(host.tr("登录状态已变化，请重新核对账号。"))
        if uid:
            verify_registration(host, self.scope, self.accounts_path)
        if guard.stopped(active_account(host)):
            raise ReviewRequired(host.tr("请先解除闪光保护。"))

    def frozen(self, host, guard, members):
        return guard.frozen(active_account(host), members)

    def blocks(self, host, guard, member):
        return guard.blocks(active_account(host), member)

    def mark_review(self, detail):
        self.review = self.review or detail or "待核对"
