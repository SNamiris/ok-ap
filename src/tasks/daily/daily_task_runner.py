"""DailyTask 的编排执行器。

移植自 ok-gf2 的 ``src/tasks/DailyTaskRunner.py``，适配 ok-ap 的结构和约定。

核心功能：
- 任务清单声明、五态统计（成功/失败/中止/跳过/未处理）
- 失败标记与截图、异常兜底与汇总
- 按账号分组的轮次执行

与 ok-gf2 的差异：
- 使用 ok-ap 的 BaseGameTask 基类
- 适配 ok-ap 的多账户系统（AccountOverrideMixin）
- 保留 Azur Promilia 特有的游戏流程

沿用的约定：
- 默认每项执行前回到主界面。宿主可通过 run_daily_step 让连续的任务共享一次访问。
- ``ensure_main`` 作为任务项时不做开关判定，恒执行
- 任务函数返回 ``False`` 记为失败并继续后续任务；抛出异常则中断并向外传播
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterable

from ok.task.exceptions import FinishedException, TaskDisabledException

TaskItem = tuple[str, Callable[[], object]]
# 可选的第三元素：开关谓词。提供时替代默认的 config.get(key) 判断（例如多开关 OR 逻辑）。
TaskItemWithSwitch = tuple[str, Callable[[], object], Callable[[], bool]]

# 不做开关判定、恒执行的内置任务项。
ALWAYS_RUN_KEYS = ("ensure_main",)

# 五态到 UI info 键的映射，仅在 publish_info=True 时写入。
_STATUS_INFO_MAP = (
    ("failed", "已失败的任务列表"),
    ("success", "已完成的任务列表"),
    ("aborted", "已中止的任务列表"),
    ("skipped", "已跳过的任务列表"),
    ("all", "未处理的任务列表"),
)


def _new_task_status(task_items: Iterable[TaskItem | TaskItemWithSwitch]) -> dict[str, list[str]]:
    return {"success": [], "failed": [], "aborted": [], "skipped": [], "all": [item[0] for item in task_items]}


class DailyTaskRunner:
    """按任务清单顺序执行日常任务，并汇总每项的成败与跳过情况。"""

    def __init__(
        self,
        task,
        task_items: Iterable[TaskItem | TaskItemWithSwitch],
        ensure_main_kwargs: dict | None = None,
        publish_info: bool = False,
    ):
        """
        Args:
            task: DailyTask 实例，执行器通过它调用 log_info / info_set / ensure_main / screenshot。
            task_items: 任务清单，元素为 (任务名, 执行函数) 或 (任务名, 执行函数, 开关谓词)。
            ensure_main_kwargs: 传给 task.ensure_main 的参数，默认沿用 ``recheck_time=2, time_out=90``。
            publish_info: 是否把五态写入 UI info。默认关闭，开启后会在面板上多出统计信息。
        """
        self.task = task
        self.task_items = list(task_items)
        self.ensure_main_kwargs = dict(ensure_main_kwargs or {"time_out": 90})
        self.publish_info = publish_info
        self.task_status = _new_task_status(self.task_items)
        self.current_task_key: str | None = None
        # {account_id: {任务名: 失败消息}}；单账户模式下 account_id 为空字符串
        self.failure_details: dict[str, dict[str, str]] = {}
        self.failure_screenshot_tasks: set[str] = set()
        self.final_summary: dict = {
            "status": "未开始",
            "actual_repeat_total": 0,
            "all_fail_tasks": [],
            "per_round": [],
            "exception": "",
            "current_task": "",
            "failure_details": self.failure_details,
        }
        self._current_round_index: int | None = None
        self._current_repeat_total: int = 0
        self._rounds_executed: int = 0
        # 轮次是「切号成功后」才 yield 出来的，切号失败时并未真正进入该轮。
        # 用这个标记区分「任务执行中异常」和「切号阶段异常」，避免用上一轮的残留状态补记一条假的轮次。
        self._round_entered: bool = False
        self._round_account = None

    def _tr(self, message: str) -> str:
        """翻译失败时退回原文，避免编排器把任务拖崩。"""
        try:
            return self.task.tr(message)
        except Exception:
            return message

    def _is_multi_account(self) -> bool:
        return bool(self.task.config.get("多账户模式", False)) and callable(
            getattr(self.task, "iter_multi_account_context", None)
        )

    def _current_account_info(self) -> dict[str, str]:
        if self._round_entered and self._round_account is not None:
            return self._round_account
        return {
            "account_user": str(getattr(self.task, "current_user", "") or ""),
            "account_id": str(getattr(self.task, "current_account_id", "") or ""),
        }

    def get_current_task_name(self) -> str:
        return str(self.current_task_key or self.final_summary.get("current_task", "") or "")

    def set_task_failure(self, message: str, task_name: str | None = None, screenshot_taken: bool = False):
        """手动标记当前任务失败消息。

        Args:
            message: 失败消息文本。
            task_name: 任务名；为空时自动取当前正在执行的任务。
            screenshot_taken: 已自行截图时置 True，避免重复截图。
        """
        resolved_task_name = str(task_name or self.get_current_task_name() or "").strip()
        if not resolved_task_name:
            return
        resolved_message = str(message)
        if screenshot_taken:
            self.failure_screenshot_tasks.add(resolved_task_name)
        # 按 account_id 分组存储失败消息
        account_id = self._current_account_info().get("account_id", "")
        if account_id not in self.failure_details:
            self.failure_details[account_id] = {}
        self.failure_details[account_id].setdefault(resolved_task_name, resolved_message)
        with contextlib.suppress(Exception):
            self.task.log_info(
                self._tr("任务失败标记 | {name}: {message}").format(
                    name=self._tr(resolved_task_name), message=resolved_message
                )
            )

    def clear_task_failure(self, task_name: str):
        """任务成功后移除当前账号下对应的失败记录。"""
        account_id = self._current_account_info().get("account_id", "")
        if account_id in self.failure_details:
            self.failure_details[account_id].pop(task_name, None)

    def _mark_round_context(self, round_index: int, repeat_total: int):
        self._current_round_index = round_index
        self._current_repeat_total = repeat_total
        self._round_account = self._current_account_info()
        self._round_entered = True
        self.final_summary["actual_repeat_total"] = repeat_total

    def _append_round_summary(self, round_index: int, repeat_total: int):
        if self._current_round_index is not None and any(
            item.get("round") == round_index
            and item.get("account_id") == self._current_account_info().get("account_id")
            for item in self.final_summary.get("per_round", [])
        ):
            # 同一轮已经归档过（异常路径下可能重复进入），不重复追加
            return None
        round_summary = {
            "round": round_index,
            "repeat_total": repeat_total,
            **self._current_account_info(),
            "success": list(self.task_status.get("success", [])),
            "failed": list(self.task_status.get("failed", [])),
            "aborted": list(self.task_status.get("aborted", [])),
            "skipped": list(self.task_status.get("skipped", [])),
            "all": list(self.task_status.get("all", [])),
        }
        self.final_summary.setdefault("per_round", []).append(round_summary)
        if round_summary["failed"]:
            self.final_summary.setdefault("all_fail_tasks", []).append((round_index, list(round_summary["failed"])))
        return round_summary

    def _reset_task_status(self):
        self.task_status = _new_task_status(self.task_items)

    def finish_group(self, grouped, *, interrupted=False):
        """Fold one queue occurrence into the existing report without replaying its steps."""
        self._mark_round_context(1, 1)
        sections = tuple(self.task_status["all"])
        self.task_status["all"].clear()
        for key in sections:
            statuses = grouped.get(key, ())
            failures = [result for result in statuses if result.result == "failed"]
            if failures:
                self.task_status["failed"].append(key)
                self.set_task_failure(failures[0].detail or self._tr("任务返回 False"), task_name=key)
            elif any(result.result == "aborted" for result in statuses):
                self.task_status["aborted"].append(key)
                self.final_summary["current_task"] = key
            elif any(result.result == "pending" for result in statuses):
                self.task_status["all"].append(key)
            elif not statuses or any(result.result == "skipped" for result in statuses):
                self.task_status["skipped"].append(key)
            else:
                self.task_status["success"].append(key)
        self._append_round_summary(1, 1)
        self._round_entered = False
        self.final_summary["status"] = (
            "已中止" if interrupted else ("部分失败" if self.task_status["failed"] else "完成")
        )
        self._sync_task_status_info()

    def _sync_task_status_info(self):
        if not self.publish_info:
            return
        for status_key, info_key in _STATUS_INFO_MAP:
            values = self.task_status.get(status_key)
            if values:
                self.task.info_set(info_key, values)

    def has_summary_data(self) -> bool:
        return bool(
            self.final_summary.get("per_round")
            or self.final_summary.get("all_fail_tasks")
            or self.failure_details
            or self.final_summary.get("actual_repeat_total", 0) > 0
            or self.final_summary.get("current_task")
        )

    def _iter_rounds(self, repeat_times: int):
        """产出 (轮次索引, 总轮数)。任务支持多账户时走账号轮次，否则按 repeat_times 重复。"""
        context = getattr(self.task, "iter_multi_account_context", None)
        if callable(context):
            yield from context(
                repeat_times=repeat_times,
                empty_accounts_message=self._tr("多账户模式已开启，但账号列表为空，日常任务结束"),
                account_log_suffix=self._tr("任务执行"),
            )
            return
        for idx in range(repeat_times):
            yield idx, repeat_times

    def execute_task(self, key, func, predicate=None):
        """执行单个任务项，返回 True 表示可以继续，False 表示该项失败。"""
        if predicate is not None:
            enabled = bool(predicate())
        elif key in ALWAYS_RUN_KEYS:
            enabled = True
        else:
            keys = [key] if isinstance(key, str) else list(key)
            enabled = any(self.task.config.get(k, False) for k in keys)
        self.task_status["all"].remove(key)
        if not enabled:
            self.task_status["skipped"].append(key)
            return True

        self.current_task_key = key
        self.failure_screenshot_tasks.discard(key)
        self.final_summary["current_task"] = key
        self.task.log_info(self._tr("开始任务: {key}").format(key=self._tr(key)))
        run_step = getattr(self.task, "run_daily_step", None)
        if callable(run_step):
            result = run_step(key, func, self.ensure_main_kwargs)
        else:
            self.task.ensure_main(**self.ensure_main_kwargs)
            result = func()

        if result is False:
            self.task_status["failed"].append(key)
            self.set_task_failure(self._tr("任务返回 False"), task_name=key)
            if key not in self.failure_screenshot_tasks:
                self.task.screenshot(f"DailyTask_FailTask_{key}")
            self.task.log_info(self._tr("任务 {key} 执行失败").format(key=self._tr(key)), notify=True)
            self.current_task_key = None
            self.final_summary["current_task"] = ""
            return False

        self.task_status["success"].append(key)
        self.clear_task_failure(key)
        self.current_task_key = None
        self.final_summary["current_task"] = ""
        return True

    def run(self, repeat_times: int = 1):
        """按清单顺序执行全部任务项，异常在记录与截图后继续向外传播。"""
        self.task.log_info(self._tr("开始执行日常任务..."), notify=True)
        self.final_summary["status"] = "运行中"
        rounds = self._iter_rounds(repeat_times)
        try:
            for repeat_idx, repeat_total in rounds:
                round_index = repeat_idx + 1
                self._rounds_executed += 1
                self._mark_round_context(round_index, repeat_total)
                self._reset_task_status()

                if self._is_multi_account():
                    self.task.ensure_main(time_out=600)

                self.task.log_info(
                    self._tr("开始第 {idx}/{total} 轮任务执行").format(idx=round_index, total=repeat_total)
                )

                ctx = vars(self.task).get("queue_context") if not self._is_multi_account() else None
                if ctx and ctx.checkpoint.get("daily"):
                    self.task_status = {k: list(v) for k, v in ctx.checkpoint["daily"].items()}
                for index, item in enumerate(self.task_items):
                    if ctx and index < ctx.checkpoint.get("next", 0):
                        continue
                    key, func = item[0], item[1]
                    predicate = item[2] if len(item) > 2 else None
                    self.execute_task(key, func, predicate)
                    if ctx:
                        if key not in self.task_status["skipped"]:
                            self.task.ensure_main(**self.ensure_main_kwargs)
                        if ctx.boundary(
                            {"daily": self.task_status, "next": index + 1}, final=index + 1 == len(self.task_items)
                        ):
                            return

                # 单轮时保持改造前的原文案，多轮才加轮次前缀
                if self.task_status["failed"]:
                    if repeat_total > 1:
                        message = self._tr("第 {idx} 轮 | 失败任务: {failed}").format(
                            idx=round_index, failed=self.task_status["failed"]
                        )
                    else:
                        message = self._tr("以下任务未完成或失败: {failed}").format(failed=self.task_status["failed"])
                    self.task.log_info(message, notify=True)
                else:
                    if repeat_total > 1:
                        message = self._tr("第 {idx} 轮 | 日常完成!").format(idx=round_index)
                    else:
                        message = self._tr("日常完成!")
                    self.task.log_info(message, notify=True)

                self._append_round_summary(round_index, repeat_total)
                self._sync_task_status_info()
                self._round_entered = False

            if not self._rounds_executed:
                # 多账户模式下账号列表为空：一轮都没跑，不能把状态留在「运行中」
                self.final_summary["status"] = "未开始"
            elif self.final_summary.get("all_fail_tasks"):
                self.final_summary["status"] = "部分失败"
            else:
                self.final_summary["status"] = "完成"
            if self.final_summary["actual_repeat_total"] > 1:
                if self.final_summary["all_fail_tasks"]:
                    self.task.log_info(
                        self._tr("执行完成，失败统计: {failed}").format(
                            failed=[(idx, list(keys)) for idx, keys in self.final_summary["all_fail_tasks"]]
                        ),
                        notify=True,
                    )
                else:
                    self.task.log_info(self._tr("所有任务均成功完成!"), notify=True)
        except Exception as e:
            self.handle_exception(e)
        finally:
            rounds.close()

    def handle_exception(self, e: Exception):
        """记录异常现场后重新抛出，保持「异常向外传播」的原有语义。"""
        stopped = isinstance(e, (TaskDisabledException, FinishedException))
        self.final_summary["status"] = "已中止" if stopped else "异常结束"
        reason = str(e) or type(e).__name__
        self.final_summary["exception"] = reason
        key = self.current_task_key
        self.final_summary["current_task"] = key or self.final_summary.get("current_task", "")
        if key is not None and not any(key in self.task_status[state] for state in ("success", "failed", "aborted")):
            self.task_status["aborted" if stopped else "failed"].append(key)
            if not stopped:
                self.set_task_failure(self._tr("异常: {err}").format(err=reason), task_name=key)

        # 只有真正进入过轮次才归档；切号阶段失败时 task_status 还是上一轮的残留，补记会产生错误数据
        if self._round_entered and self._current_round_index is not None:
            self._append_round_summary(self._current_round_index, self._current_repeat_total)
        self._sync_task_status_info()

        with contextlib.suppress(Exception):
            info_key = "当前中止的任务" if stopped else "当前失败的任务"
            self.task.info_set(info_key, self.get_current_task_name())
        with contextlib.suppress(Exception):
            self.task.screenshot("DailyTask_Exception")

        # 与旧逻辑一致：异常不吞，记录现场后继续向外传播，由上层决定后续动作。
        raise e
