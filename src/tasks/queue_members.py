"""Adapt registered task instances without starting another executor or saving temporary settings."""

from contextlib import contextmanager
from copy import deepcopy

from src.account.override_mixin import AccountOverrideMixin
from src.core.base_mixin.runtime_mixin import FocusRecoveryFailed
from src.data.feature_list import FeatureList
from src.data.home_buildings import HomeBuilding
from src.data.page import PageAction
from src.home.harvest import _find_levelup_popup
from src.image.button_detector import ButtonThresholds
from src.image.home_buildings import matches_building_detail
from src.image.home_inventory import backpack_visible
from src.image.panel_close import panel_close_visible, panel_header_visible
from src.image.team_portraits import valid_frame
from src.interaction.child_session import is_child_session_window
from src.interaction.game_interaction import GameInteraction
from src.interaction.key import InputReleaseError
from src.super_queue.scheduler import Defer, Done, Tail, Yield

# These launchers compile a plan and would start a second dispatcher if run as a task.
_PRESET_LAUNCHERS = {"RunRouteTask", "RunPatrolTask", "HomeHatchTask"}

_PANEL_EXIT = ButtonThresholds.for_dark_button(
    require_backdrop=True, min_backdrop_ratio=0.8, center_x_range=(0.15, 0.85)
)


def _panel_close_button(task, frame):
    """收获、选料和确认框共用白色关闭叉。灰度相关性也会命中被遮罩压暗的下层按钮。"""
    crosses = task.find_feature(
        FeatureList.home_claim_cross,
        box=task.box_of_screen(0.66, 0.008, 0.997, 0.44),
        frame=frame,
        use_gray_scale=True,
        threshold=0.78,
        target_height=1080,
    )
    visible = [box for box in crosses if (box.crop_frame(frame)[:, :, :3].min(axis=2) > 175).mean() >= 0.10]
    return visible[0] if len(visible) == 1 else None


def _panel_exit_button(task, frame):
    """结算、教程等没有关闭叉的界面，只接受唯一且带按钮底色的完整返回或关闭文本。"""
    matches = task.lang.navigation.matchers_for_all_locales("panel_exit")
    if not matches:
        return None
    labels = task.ocr(
        0.15,
        0.595,
        0.945,
        0.976,
        frame=frame,
        match=matches,
        threshold=0.9,
        target_height=1080,
    )
    if len(labels) != 1:
        return None
    x, y = labels[0].center()
    x, y = x / frame.shape[1], y / frame.shape[0]
    box = task.box_of_screen(x - 0.055, y - 0.020, x + 0.055, y + 0.020)
    return task.find_button(box, frame=frame, thresholds=_PANEL_EXIT)


class ReviewRequired(RuntimeError):
    """Do not dispatch more work in this game session."""


class InvalidMember(ValueError):
    """An unavailable target or invalid setting should skip retries."""


def run_as_preset(task, *, step=None, step_settings=None, allow_idle=False):
    """Compile a manual launch once. Calls made by a member reuse the caller's executor slot."""
    owner = getattr(getattr(task, "executor", None), "current_task", None)
    if vars(task).get("queue_context") is not None or (owner is not task and not (allow_idle and owner is None)):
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
    host.run_preset(Plan((member,), production=False, repeat=False), owner=task)
    return True


def registered(executor):
    """Executable members include legacy rows that are hidden from new task choices."""
    return {
        f"{type(t).__module__}.{type(t).__name__}": t
        for t in executor.onetime_tasks
        if (getattr(t, "visible", True) or getattr(t, "allow_hidden_queue_member", False) is True)
        and getattr(t, "owns_game", False) is not True
        and type(t).__name__ not in _PRESET_LAUNCHERS
        and not type(t).__module__.startswith("src.tasks.test.")
    }


def validated_options(task, options):
    """Allow only current task settings on a member."""
    if not options.keys() <= task.default_config.keys():
        raise InvalidMember(task.tr("任务参数已变化，请重新配置。"))
    for key, value in options.items():
        base = task.default_config[key]
        if base is not None and type(value) is not type(base) and not (type(base) is float and type(value) is int):
            raise InvalidMember(task.tr("任务参数已变化，请重新配置。"))
    return options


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
        self.pending_review = ""
        self.pending_focus = None
        self.resume_flight = False
        self.recovering = False
        self.device = host.executor.interaction
        self.window = host.hwnd if isinstance(self.device, GameInteraction) else None
        self.hwnd = getattr(self.window, "hwnd", None)
        self.pause_reason = ""
        self.last = host.active_time()
        self.next_panel_check = 0.0

    def check_settlement(self):
        """A possible debit takes priority over a skip, retry or handoff."""
        if self.pending_review:
            self.host.session.mark_review(self.pending_review)
            raise ReviewRequired(self.pending_review)

    def release_inputs(self):
        """Unwind on the original device even when the executor has disconnected it."""
        device = self.device
        if not isinstance(device, GameInteraction) or not device.has_held_inputs:
            return
        if device.release_held_inputs() is False or device.has_held_inputs:
            raise InputReleaseError("Game input is still held")

    def check_target(self):
        if (
            not self.hwnd
            or self.host.executor.interaction is not self.device
            or self.host.hwnd is not self.window
            or self.device.hwnd_window is not self.window
            or getattr(self.window, "hwnd", None) != self.hwnd
            or getattr(self.device, "_retired", False) is True
            or is_child_session_window(self.window)
        ):
            raise FocusRecoveryFailed(self.host.tr("游戏窗口或输入设备已变化，请重新连接。"))

    def recovery(self):
        # Count active time but defer the stall decision until the input target is safe.
        return _temporary(self, recovering=True)

    def recover_page(self, task, frame) -> PageAction | None:
        """只识别本帧可用的退出入口，导航循环核对时限后执行并重新取帧。"""
        if not valid_frame(frame):
            return None
        if task.find_one(FeatureList.home_hatch_result, frame=frame):
            return lambda current: current.click(0.5, 0.93)
        if _find_levelup_popup(task, frame) or task.find_one(FeatureList.big_month_card_levelup_popup, frame=frame):
            return task.safe_box
        if close := _panel_close_button(task, frame):
            return close
        if (
            panel_close_visible(frame)
            or panel_header_visible(frame)
            or task.find_one(FeatureList.close_button, frame=frame)
            or backpack_visible(frame)
        ):
            return lambda current: current.send_key("esc")

        # 建筑匹配、OCR 和地形配准较慢，只在没有更明确的退出入口时检查。
        if task.active_time() < self.next_panel_check:
            return None
        self.next_panel_check = task.active_time() + 1
        if any(
            matches_building_detail(frame, building)
            for building in HomeBuilding
            if building.equipment_layout or building.collection_layout
        ):
            return lambda current: current.send_key("esc")
        if button := _panel_exit_button(task, frame):
            return button
        # 教程末页才有关闭按钮，不点击灰色的下一页箭头。
        if arrow := task.find_one(FeatureList.tutorial_arrow_right, frame=frame, threshold=0.96, target_height=1080):
            return arrow
        if task.map_panel_visible(frame):
            return lambda current: current.send_key("esc", down_time=0.08)
        return None

    def elapsed(self):
        now = self.host.active_time()
        elapsed = max(0, now - self.last)
        self.run.active += elapsed
        self.run.idle += elapsed
        self.last = now

    def check(self):
        self.elapsed()
        if not self.recovering and self.member.stall_timeout and self.run.idle >= self.member.stall_timeout:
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
        scope, config = self.host.environment.settings(task, self.member.options)
        with self.bind_task(task, scope, config):
            if getattr(task, "should_ensure_main_on_start", lambda: False)():
                task.ensure_main(time_out=task.start_ensure_main_timeout)
            returned = task.run()
            if self.result is not None:
                return self.result
            if isinstance(returned, (Yield, Defer, Done, Tail)):
                return returned
            if returned is False:
                # The host applies this action's retry policy, never the parent's.
                return Done("failed", task.tr("任务执行失败"))
            return Done()
