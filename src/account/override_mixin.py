"""Task-local views for the executor. The GUI always sees the original framework config."""

from contextlib import contextmanager
from contextvars import ContextVar
from types import MappingProxyType

from src.account.context import AccountScope

# A nested task can read the parent while using its own task settings.
# ContextVar tokens also restore the outer frame after exceptions and cancellation.
_bindings = ContextVar("account_bindings", default=MappingProxyType({}))


class _ScopedValue:
    def __init__(self, default=None):
        self.default = default

    def __set_name__(self, owner, name):
        self.name = name

    def __get__(self, task, owner=None):
        if task is None:
            return self
        values = _bindings.get().get(id(task), vars(task))
        return values.get(self.name, self.default)

    def __set__(self, task, value):
        values = _bindings.get().get(id(task), vars(task))
        values[self.name] = value


class AccountOverrideMixin:
    config = _ScopedValue()
    current_account_id = _ScopedValue("")
    current_user = _ScopedValue("")

    @property
    def account_scope(self) -> AccountScope:
        if binding := _bindings.get().get(id(self)):
            return binding["scope"]
        return AccountScope()

    @contextmanager
    def use_account(self, scope: AccountScope, *, options=None, config=None):
        values = {
            "scope": scope,
            "config": vars(self).get("config") if config is None else config,
            "current_account_id": scope.account_id,
            "current_user": scope.username,
        }
        token = _bindings.set(MappingProxyType({**_bindings.get(), id(self): values}))
        try:
            # Resolve from the framework config even when this same task has an outer binding.
            if config is None:
                values["config"] = scope.config_for(self, options)
            yield
        finally:
            _bindings.reset(token)

    def _sub_task_cfg(self, key, default=None):
        default = getattr(self, "sub_task_default_config", {}).get(key, default)
        return (self.config or {}).get(key, default)
