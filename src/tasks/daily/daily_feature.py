"""Execute a registered daily subtask inside the calling account's configuration scope."""

from __future__ import annotations

from src.account.context import AccountScope


class DailyFeature:
    """把一个独立任务包装成 ``DailyTaskRunner`` 任务清单的子任务项。"""

    def __init__(self, host, task_class, switch_key: str, run_method: str = "run"):
        """
        Args:
            host: 日常宿主任务实例（DailyTask），提供 executor 与账号上下文。
            task_class: 子任务类（如 HomeDailyTask），须已在 ``onetime_tasks`` 注册。
            switch_key: 日常配置里控制本子任务的开关键名。
            run_method: 执行时调用的子任务方法名，默认 ``run``。
        """
        self.host = host
        self.task_class = task_class
        self.switch_key = switch_key
        self.run_method = run_method

    def plan_item(self):
        """返回任务清单元素 ``(任务名, 执行函数)``，任务名即配置开关键名。"""
        return (self.switch_key, self.run)

    def _resolve_impl(self):
        """从 executor 已注册的一次性任务实例里找子任务实例，找不到返回 None。"""
        for task in getattr(self.host.executor, "onetime_tasks", []) or []:
            if isinstance(task, self.task_class):
                return task
        return None

    def run(self, **kwargs):
        """在子任务实例上执行业务流程，前后注入/恢复宿主的账号上下文。"""
        impl = self._resolve_impl()
        if impl is None:
            self.host.log_info(
                f"未找到 {self.task_class.__name__} 的已注册实例，{self.switch_key} 记为失败",
                notify=True,
            )
            return False

        scope = getattr(self.host, "account_scope", None)
        if not isinstance(scope, AccountScope):
            scope = AccountScope(
                getattr(self.host, "current_account_id", ""),
                getattr(self.host, "current_user", ""),
                getattr(self.host, "_account_override_for", None),
            )
        with impl.use_account(scope):
            return getattr(impl, self.run_method)(**kwargs)
