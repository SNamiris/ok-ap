"""The account editor, startup and execution share the same task fields."""

from copy import deepcopy


def uses_account_settings(task) -> bool:
    if getattr(task, "is_custom", False) is True:
        return False
    return getattr(task, "account_settings", False) is True or bool(getattr(task, "sub_task_default_config", None))


def task_defaults(task) -> dict:
    """Only declared daily settings belong to the account, never framework controls."""
    if not uses_account_settings(task):
        return {}
    return {
        key: deepcopy(value)
        for key, value in task.default_config.items()
        if not key.startswith("_") and key != "Exit After Task"
    }


def registered_defaults(executor) -> dict[str, dict]:
    return {type(task).__name__: settings for task in executor.onetime_tasks if (settings := task_defaults(task))}
