"""A verified game session belongs to one executor and its current input and capture devices."""

from dataclasses import dataclass


class SessionLost(RuntimeError):
    """A verified session was returned to the title screen."""


@dataclass(frozen=True, slots=True)
class _Session:
    account_id: str
    device_manager: object
    interaction: object
    capture: object
    window: int | None


def window_handle(executor) -> int | None:
    """Read only the selected backend, without probing or activating another window."""
    for source in (getattr(executor, "interaction", None), getattr(executor, "device_manager", None)):
        window = getattr(source, "hwnd_window", None)
        if getattr(window, "is_child_session", False) is True:
            from src.interaction.child_session import child_session_window_id

            return child_session_window_id(window) or None
        handle = getattr(window, "hwnd", None)
        if type(handle) is int:
            return handle if getattr(window, "exists", None) is not False else None
    return None


def _executor(task):
    if task is None or "onetime_tasks" in getattr(task, "__dict__", {}):
        return task
    return getattr(task, "executor", None) or task


def session_account(task) -> str:
    executor = _executor(task)
    saved = getattr(executor, "_verified_session", None)
    if isinstance(saved, _Session) and (
        saved.device_manager is getattr(executor, "device_manager", None)
        and saved.interaction is getattr(executor, "interaction", None)
        and saved.capture is getattr(executor, "method", None)
        and saved.window == window_handle(executor)
    ):
        return saved.account_id
    return ""


def bind_session(task, identity: str):
    executor = _executor(task)
    executor._verified_session = (
        _Session(
            identity,
            getattr(executor, "device_manager", None),
            getattr(executor, "interaction", None),
            getattr(executor, "method", None),
            window_handle(executor),
        )
        if identity
        else None
    )


def check_login_page(task):
    """A return to the title page ends the verified session before any automatic login click."""
    if isinstance(getattr(_executor(task), "_verified_session", None), _Session):
        bind_session(task, "")
        raise SessionLost(task.tr("登录状态已变化，请重新核对账号。"))


def _identity(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def active_account(task) -> str:
    """Use the active execution's scope, falling back to the executor's current session."""
    resolved = getattr(task, "_guard_account", None)
    if isinstance(resolved, str):
        return _identity(resolved)
    return _identity(getattr(task, "current_account_id", "")) or session_account(task)
