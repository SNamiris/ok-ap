"""Adapt registered task instances without starting another executor or saving temporary settings."""

from contextlib import contextmanager
from copy import deepcopy

from src.account.context import AccountScope
from src.account.override_mixin import AccountOverrideMixin
from src.super_queue.scheduler import Defer, Done, Tail, Yield

# These launchers compile a plan and would start a second dispatcher if run as a task.
_PRESET_LAUNCHERS = {"RunRouteTask", "RunPatrolTask", "HomeProductionQueueTask"}


class ReviewRequired(RuntimeError):
    """Do not dispatch more work in this game session."""


class InvalidMember(ValueError):
    """An unavailable target or invalid setting should skip retries."""


def run_as_preset(task, *, step=None, step_settings=None, account=None):
    """Compile a manual launch once. Calls made by a member reuse the caller's executor slot."""
    if (
        vars(task).get("queue_context") is not None
        or getattr(getattr(task, "executor", None), "current_task", None) is not task
    ):
        return False
    from src.super_queue.model import Member, Plan
    from src.tasks.onetime.super_queue_task import SuperQueueTask

    host = task.get_task_by_class(SuperQueueTask)
    if host is None:
        raise RuntimeError("SuperQueueTask is not registered")
    if step:
        member = Member("daily_step", step, options={} if step_settings is None else {"settings": step_settings})
    else:
        member = Member("task", f"{type(task).__module__}.{type(task).__name__}")
    plan = Plan(
        (member,), production=False, repeat=False, account=task.current_account_id if account is None else account
    )
    host.run_preset(plan, owner=task)
    return True


def registered(executor):
    return {
        f"{type(t).__module__}.{type(t).__name__}": t
        for t in executor.onetime_tasks
        if getattr(t, "visible", True)
        and getattr(t, "owns_game", False) is not True
        and type(t).__name__ not in _PRESET_LAUNCHERS
        and not type(t).__module__.startswith("src.tasks.test.")
    }


def task_settings(task, options, account):
    """Determine the login mode before selecting anyone's overrides."""
    legacy = {}
    if options and type(task).__name__ == "HomeDailyTask":
        # Old saved rows can override the two switches that moved to the hatch
        # task. The editor and launcher must validate those rows identically.
        from src.home.hatch_config import HOME_KEYS

        options = options.copy()
        for old, new in HOME_KEYS.items():
            if old in options:
                options.setdefault(new, options.pop(old))
        for key in ("孵蛋", "自动孵蛋"):
            if key in options:
                legacy[key] = options.pop(key)
                if type(legacy[key]) is not bool:
                    raise InvalidMember(task.tr("任务参数已变化，请重新配置。"))
    if not options.keys() <= task.default_config.keys():
        raise InvalidMember(task.tr("任务参数已变化，请重新配置。"))
    for key, value in options.items():
        base = task.default_config[key]
        if base is not None and type(value) is not type(base) and not (type(base) is float and type(value) is int):
            raise InvalidMember(task.tr("任务参数已变化，请重新配置。"))
    controls = {**task.default_config, **(task.config or {}), **options}
    # A switching daily task selects its own identity inside each round.
    scope = AccountScope.load(
        "" if controls.get("多账户模式") else account,
        independent=controls.get("多账户独立配置", True),
    )
    settings = scope.config_for(task, options)
    settings.update(legacy)
    return scope, settings


def task_options(task, options, account):
    return task_settings(task, options, account)[1]


@contextmanager
def _temporary(task, **attrs):
    old = vars(task).copy()
    try:
        vars(task).update(attrs)
        yield
    finally:
        for name in attrs:
            if name in old:
                vars(task)[name] = old[name]
            else:
                vars(task).pop(name, None)


class MemberSession:
    """Cooperative exits happen on the executor thread, after releasing the member's inputs."""

    def __init__(self, host, queue, run):
        self.host = host
        self.queue = queue
        self.run = run
        self.member = queue.action(run)
        self.entry = run.entry
        self.checkpoint = run.checkpoint
        self.result = None
        self.retry_allowed = self.member.kind != "task"
        self.last = host.active_time()

    def elapsed(self):
        now = self.host.active_time()
        elapsed = max(0, now - self.last)
        self.run.active += elapsed
        self.run.idle += elapsed
        self.last = now

    def check(self):
        self.elapsed()
        if self.member.stall_timeout and self.run.idle >= self.member.stall_timeout:
            raise TimeoutError(self.host.tr("成员长时间没有进展。"))

    def progress(self):
        self.elapsed()
        self.run.idle = 0

    def should_yield(self, *, allow_preemption=True):
        # A user skip is cooperative. Only the root dispatcher may insert scheduled
        # work, after an action has released its inputs and returned a result.
        self.host.executor.check_enabled()
        return self.host.skip_id == self.run.id

    def boundary(self, checkpoint, *, final=False, allow_preemption=True):
        """True tells the caller to return now. It must not enter another game step."""
        self.progress()
        self.run.checkpoint = self.checkpoint = deepcopy(checkpoint)
        if not final and self.should_yield(allow_preemption=allow_preemption):
            self.result = Yield(self.checkpoint)
            return True
        return False

    @contextmanager
    def bind_task(self, task, scope, config):
        """Temporarily bind a registered task to this action, including its pause-aware clock."""
        plan = self.queue.state.plan
        # The framework handles pause/stop on the visible launcher. Restoring its
        # old enabled flag here could silently re-enable it after the user stopped it.
        transient = {}
        if task is not getattr(self.host, "preset_owner", None):
            transient = {"info": {}, "running": True, "_enabled": True, "_paused": False, "exit_after_task": False}
        binding = (
            task.use_account(scope, config=config)
            if isinstance(task, AccountOverrideMixin)
            else _temporary(task, config=config, current_account_id=scope.account_id, current_user="")
        )
        with (
            binding,
            _temporary(
                task,
                _logged_in=False,
                queue_context=self,
                queue_production=plan.production,
                active_time=self.host.active_time,
                daily_runner=None,
                **transient,
            ),
            _temporary(self.host, needs_frame=getattr(task, "needs_frame", True)),
            self.host.use_sleep_check(task.sleep_check, task.sleep_check_interval),
        ):
            yield task

    def task(self):
        task = registered(self.host.executor).get(self.member.target)
        if task is None:
            raise InvalidMember(self.member.target)
        self.retry_allowed = getattr(task, "queue_replay_safe", False) is True
        scope, config = task_settings(task, self.member.options, self.queue.state.plan.account)
        with self.bind_task(task, scope, config):
            if getattr(task, "should_ensure_main_on_start", lambda: False)():
                task.ensure_main(time_out=task.start_ensure_main_timeout)
            returned = task.run()
            if self.result is not None:
                return self.result
            if isinstance(returned, (Yield, Defer, Done, Tail)):
                return returned
            if task.daily_runner and task.daily_runner.final_summary.get("status") == "未开始":
                return Done("skipped")
            if returned is False or (task.daily_runner and task.daily_runner.final_summary.get("all_fail_tasks")):
                # The host applies this action's retry policy, never the parent's.
                return Done("failed", task.tr("任务执行失败"))
            return Done()
