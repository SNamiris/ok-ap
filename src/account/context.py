"""One identity and one snapshot of overrides per execution or login round."""

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass

from src.account.store import account_key, load_overrides

# These control which account is selected. A selected account cannot redefine them.
ACCOUNT_CONTROLS = frozenset({"账号列表", "多账户模式", "多账户独立配置"})


def coerce_value(base_value, override_value):
    if base_value is None or override_value is None:
        return override_value

    if isinstance(base_value, bool):
        if isinstance(override_value, bool):
            return override_value
        if isinstance(override_value, str):
            value = override_value.strip().lower()
            if value in {"true", "1", "yes", "on", "是", "开启"}:
                return True
            if value in {"false", "0", "no", "off", "否", "关闭"}:
                return False
        return base_value

    if isinstance(base_value, int) and not isinstance(base_value, bool):
        if isinstance(override_value, int):
            return override_value
        if isinstance(override_value, str):
            try:
                return int(override_value.strip())
            except ValueError:
                return base_value
        return base_value

    if isinstance(base_value, float):
        if isinstance(override_value, (int, float)):
            return float(override_value)
        if isinstance(override_value, str):
            try:
                return float(override_value.strip())
            except ValueError:
                return base_value
        return base_value

    if isinstance(base_value, list):
        if isinstance(override_value, list):
            return override_value
        return base_value

    if isinstance(base_value, str):
        return str(override_value)

    if isinstance(override_value, type(base_value)):
        return override_value

    return base_value


@dataclass(frozen=True, slots=True)
class AccountScope:
    account_id: str = ""
    username: str = ""
    lookup: Callable[[str], dict | None] | None = None

    @classmethod
    def load(cls, account: str, *, username="", independent=True):
        if not account:
            return cls()
        data = load_overrides()
        key = account_key(account, data)
        record = data["account_registry"].get(key)
        if record:
            if username and record["username"] != username:
                raise ValueError("Account identity changed during login")
            username = record["username"]
        overrides = data["accounts"].get(key, {})
        return cls(key, username, overrides.get if independent else None)

    def config_for(self, task, options=None):
        """Member parameters > account values > framework settings > defaults."""
        defaults = getattr(task, "default_config", None) or getattr(task, "sub_task_default_config", {})
        settings = deepcopy({**defaults, **(task.config or {})})
        if self.lookup is not None:
            overrides = self.lookup(type(task).__name__) or {}
            forbidden = ACCOUNT_CONTROLS.union(getattr(task, "account_config_blacklist", ()))
            for key, value in overrides.items():
                if key in defaults and key not in forbidden and not key.startswith("_"):
                    settings[key] = deepcopy(coerce_value(settings[key], value))
        if options:
            settings.update(deepcopy(options))
        return settings
