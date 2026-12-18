"""Task-local views for the executor. The GUI always sees the original framework config."""

from contextlib import contextmanager
from contextvars import ContextVar
from types import MappingProxyType

from src.account.context import AccountScope, coerce_value
from src.account.store import get_account_task_overrides

# A nested DailyFeature can read the parent while using its own task settings.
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
    _account_override_provider = _ScopedValue()
    _coerce_override_value = staticmethod(coerce_value)

    @property
    def account_scope(self) -> AccountScope:
        if binding := _bindings.get().get(id(self)):
            return binding["scope"]
        provider = self._account_override_provider
        if provider is None and getattr(self, "running", False) and (self.current_account_id or self.current_user):
            provider = self._account_override_for
        return AccountScope(self.current_account_id, self.current_user, provider)

    @contextmanager
    def use_account(self, scope: AccountScope, *, options=None, config=None):
        values = {
            "scope": scope,
            "config": scope.config_for(self, options) if config is None else config,
            "current_account_id": scope.account_id,
            "current_user": scope.username,
            "_account_override_provider": scope.lookup,
        }
        token = _bindings.set(MappingProxyType({**_bindings.get(), id(self): values}))
        try:
            yield
        finally:
            _bindings.reset(token)

    def _account_override_for(self, config_name):
        """Adapter for hosts that supply the current account outside use_account()."""
        if not (self.config or {}).get("多账户独立配置", True):
            return {}
        return get_account_task_overrides(
            self.current_account_id or self.current_user, config_name, account_name=self.current_user
        )

    def _sub_task_cfg(self, key, default=None):
        default = getattr(self, "sub_task_default_config", {}).get(key, default)
        value = (self.config or {}).get(key, default)
        # Scoped settings are already resolved, including explicit row overrides.
        if id(self) in _bindings.get() or self._account_override_provider is None:
            return value
        try:
            overrides = self._account_override_provider(type(self).__name__) or {}
        except Exception:
            return value
        return coerce_value(value, overrides[key]) if key in overrides else value
