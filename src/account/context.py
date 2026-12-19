"""One identity and one snapshot of task settings per execution or login round."""

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass

from src.account.settings import uses_account_settings
from src.account.store import AccountOverridesStore, is_account_id, read_account_snapshot, resolve_registered_account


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

    def __post_init__(self):
        if self.account_id == "":
            if self.username or self.lookup is not None:
                raise ValueError("Account settings require a registered ID")
        elif not is_account_id(self.account_id):
            raise ValueError("Invalid account ID")

    @classmethod
    def load(cls, account_id: str):
        return cls.from_snapshot(account_id, read_account_snapshot()) if account_id != "" else cls()

    @classmethod
    def from_snapshot(cls, account_id: str, data: AccountOverridesStore):
        """Bind an execution to one registered ID and an isolated copy of its settings."""
        if account_id == "":
            return cls()
        uid = resolve_registered_account(account_id, data)
        if uid != account_id:
            raise ValueError("Execution requires an account ID")
        lookup = deepcopy(data["accounts"].get(uid, {})).get
        return cls(uid, data["account_registry"][uid]["username"], lookup)

    def config_for(self, task, options=None):
        """Account daily settings are independent of the local panel. Apply explicit member options last."""
        defaults = getattr(task, "default_config", None) or getattr(task, "sub_task_default_config", {})
        settings = deepcopy(defaults)
        if not self.account_id or not uses_account_settings(task):
            # Config holds a bound validator and saves on assignment. Copy only its values.
            settings.update(deepcopy(dict(task.config or {})))
        if self.lookup is not None:
            record = self.lookup(type(task).__name__) or {}
            for key, value in record.items():
                if key in defaults and key != "Exit After Task" and not key.startswith("_"):
                    settings[key] = deepcopy(coerce_value(defaults[key], value))
        if options:
            settings.update(deepcopy(options))
        return settings
