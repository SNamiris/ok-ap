from __future__ import annotations

from collections.abc import Callable, Generator, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from math import inf
from threading import Event, Lock, RLock, get_ident
from typing import TYPE_CHECKING, NoReturn, overload

from ok import BaseScene, TaskDisabledException, WaitFailedException
from ok.task.exceptions import FinishedException

from src.char import BASE_CHAR_NAME
from src.char.base_char import BaseChar
from src.combat.base_scheduler import BaseScheduler
from src.combat.combat_events import (
    CombatEvent,
    FlashDefensePreempted,
    InterruptKind,
    PreemptBlockedError,
    PreemptRequest,
    resolve_interrupt_mask,
)
from src.combat.combat_policy import CombatPolicy
from src.combat.combat_state import CombatOutcome, CombatResult, CombatState, SlotState
from src.combat.flash_defense import CombatFlashDefense, FlashDefenseSettings, get_flash_defense_settings
from src.combat.meta import META
from src.combat.registry import CombatMetaInput, load_plan, selected_plan, validate_meta
from src.combat.team_manager import TeamManager, TeamSlot
from src.combat.team_manager import team_manager as default_team_manager
from src.image.combat_hud import battle_visible, read_boss_state, skill_e_cooldown_crop, skill_ready
from src.image.kibo_hunt import has_kibo_target_lock
from src.image.team_portraits import SLOT_COUNT, valid_frame
from src.interaction.child_session import GameChildSessionInteraction
from src.interaction.game_interaction import GameInteraction

if TYPE_CHECKING:
    import numpy as np

    from src.combat.flash_response import FlashDefenseMonitor, FlashSignal
    from src.core.base_game_task import BaseGameTask


class CombatTeamError(ValueError):
    """识别到的队伍不满足战斗要求。"""


class _SwitchUnavailable(CombatTeamError):
    """仍在战斗，但目标槽位无法切入。"""


class CombatPlanError(ValueError):
    """所选战斗包加载或校验失败。"""


class NotInCombatException(Exception):
    """战斗结束，中断正在执行的动作。"""


class CharDeadException(NotInCombatException):
    """战斗因角色阵亡而中断。"""


class SwitchTimeoutException(NotInCombatException):
    """等待 HUD 确认切人超时。"""


class CombatScene(BaseScene):
    """可选的单帧检测缓存。共享执行器上的不同 Combat 各自缓存检测结果。"""

    def __init__(self) -> None:
        self.checked: set[Combat] = set()

    def reset(self) -> None:
        self.checked.clear()


@dataclass(frozen=True)
class _FlashPreempt:
    thread_id: int
    event: Event
    dodge: bool
    parry: bool


class Combat:
    """管理一支队伍的战斗。默认在入战时读取所选方案，显式传入 meta 可固定打法。"""

    FREEZE_HISTORY_WINDOW = 60.0
    HUD_HIDE_TIMEOUT = 6.0
    COMBAT_EXIT_DELAY = 1.5
    PLAN_RETRY_SECONDS = 5.0
    PLAN_ERROR_RETRY_SECONDS = 30.0
    # 任务停止、脱战、阵亡等信号必须交还给外层。路线也可声明自己的控制异常。
    plan_interrupts = (TaskDisabledException, FinishedException, NotInCombatException)

    def __init__[ValueT](
        self,
        task: BaseGameTask,
        meta: CombatMetaInput[ValueT] | None = None,
        *,
        team_manager: TeamManager | None = None,
        detect_in_combat: Callable[[], bool] | None = None,
        battle_visible: Callable[[], bool] | None = None,
        keep_battle_visible: Callable[[], bool] | None = None,
        interrupt_action: Callable[[], bool] | None = None,
        on_enter: Callable[[], None] | None = None,
        flash_settings: Callable[[], FlashDefenseSettings] = get_flash_defense_settings,
        auto_lock_by_default: bool = False,
    ) -> None:
        self.task = task
        self.team_manager = team_manager if team_manager is not None else default_team_manager
        self._use_selected_plan = meta is None
        self._retry_plan_at: float | None = None
        self._unavailable_slots: set[int] = set()
        self._custom_plan = False
        self._plan_modules = ExitStack()
        factory = self.team_manager.factory
        self.meta, self.char_overrides = validate_meta(META, factory) if meta is None else validate_meta(meta, factory)
        self._scheduler: BaseScheduler | None = None
        self.frame_action: Callable[[], bool] | None = None
        self._interrupt_action = interrupt_action
        self._on_enter = on_enter
        self._flash_settings = flash_settings
        self._auto_lock_by_default = auto_lock_by_default
        self._defer_optional_hud = False
        self._last_break_press = -inf
        self._entry_lock_until: float | None = None
        self._next_lock_press = 0.0
        self.flash_monitor: FlashDefenseMonitor[np.ndarray] | None = None
        self.flash_monitor_lock = Lock()
        self._flash_preempt: _FlashPreempt | None = None
        self._dispatch_lock = Lock()
        self._input_lock = RLock()
        self._interrupt_lock = RLock()
        self._interrupt_masks: dict[object, InterruptKind] = {}
        self._state_lock = RLock()
        self.state = CombatState()
        self.state.clock.bind(self.task.active_time)
        self.last_result: CombatResult | None = None
        self.chars: list[BaseChar] = []
        # 显式传入 battle_visible 时以证据模式工作，不再回退到任务自带的完整检测器。
        self._detector = (
            detect_in_combat
            if detect_in_combat is not None
            else (None if battle_visible is not None else getattr(task, "detect_in_combat", None))
        )
        # HUD 证据只回答“画面上有没有战斗信号”；入战与脱战决策统一走 detect_in_combat 的宽限逻辑。
        self._battle_evidence = battle_visible
        # 战斗中可改用更宽松的证据，血条残缺也视为仍在战斗。
        self._keep_evidence = keep_battle_visible
        self._last_battle_hud = -inf
        self._force_combat_until = -inf
        # 可选：任务注入的按键轮询，在战斗检测时消费一次，让战斗中按下的技能键刷新当前窗口。
        self.poll_force_request: Callable[[], None] | None = None
        self._exit_check_since: float | None = None
        self._switching_chars = 0
        self.combat_end_condition: Callable[[], bool] | None = None
        self.sleep_check_interval = 0.4
        self.switch_char_time_out = 5.0
        self.switch_key_interval = 0.1
        self.switch_poll_interval = 0.1
        self.switch_cd = 1.0
        self.wait_combat_interval = 0.02

    @property
    def input_lock(self):
        interaction = getattr(getattr(self.task, "executor", None), "interaction", None)
        if isinstance(interaction, (GameInteraction, GameChildSessionInteraction)):
            return interaction.input_lock
        return self._input_lock

    @property
    def blocked_interrupts(self) -> InterruptKind:
        with self._interrupt_lock:
            mask = InterruptKind.NONE
            for entry in self._interrupt_masks.values():
                mask |= entry
            return mask

    def is_interrupt_blocked(self, kind: InterruptKind) -> bool:
        return bool(self.blocked_interrupts & kind)

    @contextmanager
    def uninterruptible(
        self,
        block: InterruptKind | None = None,
        *,
        preempt: bool | None = None,
        frame_action: bool | None = None,
        switch: bool | None = None,
    ) -> Generator[None, None, None]:
        """临时屏蔽选定的抢占、帧动作或切人。"""
        mask = resolve_interrupt_mask(block, preempt=preempt, frame_action=frame_action, switch=switch)
        key = object()
        with self.input_lock, self._interrupt_lock:
            self._interrupt_masks[key] = mask
        try:
            yield
        finally:
            with self.input_lock, self._interrupt_lock:
                del self._interrupt_masks[key]

    def emit(self, name: str, *, source: BaseChar | None = None, **payload: object) -> CombatEvent:
        """登记全局事件或指定队员的事件。"""
        if source is not None:
            self.slot_state(source)
        event = CombatEvent(name, source.index if source is not None else None, self.state.clock.now, payload)
        return self.state.events.emit(event)

    @property
    def scheduler(self) -> BaseScheduler | None:
        """本场调度器，从开始调度到收尾结束期间可用。"""
        return self._scheduler

    @property
    def rotation_chars(self) -> list[BaseChar]:
        """自动排轴只计算已识别、能切入的队员。chars 保留实机槽位和按键编号。"""
        if not self._use_selected_plan:
            return self.chars
        return [
            char
            for char in self.chars
            if char.char_name != BASE_CHAR_NAME and char.index not in self._unavailable_slots
        ]

    def _create_scheduler(self) -> BaseScheduler:
        scheduler = self.meta["scheduler"](self)
        if not isinstance(scheduler, BaseScheduler):
            raise TypeError("scheduler factory must return a BaseScheduler")
        if getattr(scheduler, "combat", None) is not self:
            raise ValueError("scheduler must be bound to the Combat passed to the factory")
        if scheduler._dispatched:
            raise ValueError("scheduler factory must return a new instance for each fight")
        scheduler._dispatched = True
        return scheduler

    def validate_team(self, slots: Sequence[TeamSlot]) -> None:
        """用入战时同一组头像匹配结果检查队伍，并确定本场打法。"""
        if len(slots) == SLOT_COUNT and all(slot.char_name == BASE_CHAR_NAME for slot in slots):
            raise CombatTeamError(
                self.task.tr(
                    "队伍中的三名角色均为「默认」，任务已停止。请在「角色管理」中截图并绑定至少一名角色后重试。"
                )
            )
        recognized = set()
        for slot in slots:
            identity = slot.char_name if slot.char_name != BASE_CHAR_NAME else slot.template_id
            if identity is None:
                continue
            if identity in recognized:
                raise CombatTeamError(f"Duplicate character in detected team: {identity}")
            recognized.add(identity)
        available = {slot.char_name for i, slot in enumerate(slots) if i not in self._unavailable_slots}
        missing = self.char_overrides.keys() - available
        if missing and not self._use_selected_plan:
            raise CombatTeamError(f"Required character missing from detected team: {', '.join(sorted(missing))}")
        matches_team = self.meta.get("matches_team")
        mismatch = (
            not missing and matches_team is not None and not matches_team(tuple(slot.char_name for slot in slots))
        )
        if mismatch and not self._use_selected_plan:
            raise CombatTeamError("Detected team does not match explicit combat plan")
        if missing or mismatch:
            detail = f"缺少 {', '.join(sorted(missing))}" if missing else "队伍不符合 matches_team"
            self._use_default_plan(CombatTeamError(detail))
            effective_names = [
                slot.char_name
                if slot.char_name in self.char_overrides
                else self.team_manager.factory.resolve_name(slot.char_name)
                for slot in slots
            ]
            if len(slots) == SLOT_COUNT and all(name == BASE_CHAR_NAME for name in effective_names):
                raise CombatTeamError(
                    self.task.tr(
                        "队伍中的三名角色均为「默认」，任务已停止。请在「角色管理」中截图并绑定至少一名角色后重试。"
                    )
                )

    def request_combat(self, seconds: float = 3.0) -> None:
        """用户主动按下技能键时延后脱战判定，避免 HUD 短暂隐藏导致提前退出战斗。"""
        if seconds <= 0:
            return
        until = self.task.active_time() + seconds
        if until > self._force_combat_until:
            self._force_combat_until = until

    def force_combat_active(self) -> bool:
        """当前是否处于用户按键带来的强制战斗窗口内。"""
        return self.task.active_time() < self._force_combat_until

    def clear_force_combat(self) -> None:
        """撤销用户按键带来的强制窗口，用于彻底关闭自动战斗。"""
        self._force_combat_until = -inf

    def _record_battle_hud(self) -> None:
        self._last_battle_hud = self.task.active_time()
        self._exit_check_since = self._last_battle_hud

    def detect_in_combat(self) -> bool:
        """入战与脱战的统一判据：证据刷新计时，宽限期内保持战斗。"""
        if self.poll_force_request is not None:
            self.poll_force_request()
        now = self.task.active_time()
        # 用户刚按过 E/R 说明仍在战斗，直接视为在战斗并刷新 HUD 计时。
        # 同时清除脱战确认计时：窗口结束后首次看到完整队伍时重新计算脱战宽限，
        # 否则会沿用窗口开始前的旧时间而立即脱战。
        if now < self._force_combat_until:
            self._last_battle_hud = now
            self._exit_check_since = None
            return True
        if self._detector is not None:
            return self._detector()
        if self.state.active and self._keep_evidence is not None:
            # 战斗中用更宽松的脱战证据：血条被特效遮挡一部分也继续战斗。
            evidence = self._keep_evidence()
        else:
            evidence = self._battle_evidence() if self._battle_evidence is not None else battle_visible(self.task.frame)
        if evidence:
            self._record_battle_hud()
            return True
        if not self.state.active:
            return False
        frame = self.task.frame
        hud_visible, index, count = self.team_manager.team_state(frame)
        full_party = hud_visible and (not self.chars or count == len(self.chars)) and 0 <= index < count
        if not full_party:
            # 演出中偶尔能读到单个槽位；一旦完整队伍已恢复并开始脱战确认，闪烁不再重置计时。
            if self._exit_check_since == self._last_battle_hud:
                self._exit_check_since = None
            return now - self._last_battle_hud < self.HUD_HIDE_TIMEOUT
        # 残血或扣血白条会让红色填充变短，顶部首领血条外框仍可维持已开始的战斗。
        if self.state.policy.collect_boss and read_boss_state(frame).present:
            self._record_battle_hud()
            return True
        # 队伍可能先于首领血条恢复，演出时间不能算进正常画面的脱战确认时间。
        if self._exit_check_since is None:
            self._exit_check_since = now
        return now - self._exit_check_since < self.COMBAT_EXIT_DELAY

    def detect_enter_combat(self) -> bool:
        return self.detect_in_combat()

    def on_combat_check(self) -> bool:
        return True

    def is_char_dead(self) -> bool:
        return False

    def on_wait_combat_tick(self) -> None:
        """等待入战期间每帧触发，可用于索敌或移动。"""

    def acquire_target(self) -> np.ndarray | None:
        """执行一次锁定手势，调用方用新帧判断锁定或继续索敌。"""
        with self.input_lock:
            self.task.middle_click(name="acquire target", down_time=0.05, after_sleep=0.20)
        return self.task.next_frame()

    def _try_entry_lock(self) -> bool:
        """复用战斗循环补发中键，避免为了等锁定而推迟战斗和闪避。"""
        if self._entry_lock_until is None:
            return False
        now = self.task.active_time()
        if now >= self._entry_lock_until:
            self._entry_lock_until = None
            return False
        frame = self.task.frame
        if frame is None:
            return False
        if has_kibo_target_lock(frame):
            self._entry_lock_until = None
            return False
        if now < self._next_lock_press:
            return False
        self._next_lock_press = now + 0.55
        after = self.acquire_target()
        if after is not None and has_kibo_target_lock(after):
            self._entry_lock_until = None
        return True

    def send_switch_char_key(self, target: BaseChar) -> None:
        with self.input_lock:
            self.task.send_key(str(target.index + 1))

    def add_freeze_duration(self, start: float, duration: float = -1.0, freeze_time: float = 0.1) -> None:
        now = self.task.active_time()
        if duration < 0:
            duration = now - start
        if start >= 0 and duration > freeze_time:
            history = self.state.freeze_durations
            cutoff = now - self.FREEZE_HISTORY_WINDOW
            history[:] = [item for item in history if item[0] > cutoff]
            history.append((start, duration, freeze_time))

    def time_elapsed_accounting_for_freeze(self, start: float) -> float:
        if start < 0:
            return 10000.0
        frozen = sum(
            duration - freeze_time for since, duration, freeze_time in self.state.freeze_durations if start < since
        )
        return max(0.0, self.task.active_time() - start - frozen)

    def on_switch_cooldown(self, char: BaseChar) -> bool:
        if self.switch_cd <= 0:
            return False
        slot = self.slot_state(char)
        last = slot.last_switch_time
        if self.state.policy.track_timers and slot._switch_cd_stamp is not None and last == slot._switch_cd_stamp:
            return self.state.timers.is_active(("switch_cd", char.index))
        return last >= 0 and self.time_elapsed_accounting_for_freeze(last) <= self.switch_cd

    def slot_state(self, char: BaseChar) -> SlotState:
        if not 0 <= char.index < len(self.chars) or self.chars[char.index] is not char:
            raise ValueError("Character is not in this combat's team")
        return self.state.slots[char.index]

    def remember_skill_cooldown(self, char: BaseChar, *, frame: np.ndarray | None = None) -> None:
        """记录当前角色的 E 倒计时和 R 就绪状态，供后台排轴使用。"""
        if not self.state.policy.collect_skill_cooldowns or not self.state.policy.track_timers:
            return
        if frame is None:
            frame = self.task.frame
        if (
            not self.state.hud_visible
            or not valid_frame(frame)
            or self.team_manager.team_state(frame) != (True, char.index, len(self.chars))
        ):
            return
        slot = self.slot_state(char)
        slot.burst_ready = skill_ready(frame, "r")
        key = ("skill_cd", char.index, "e")
        crop = skill_e_cooldown_crop(frame)
        if crop is None:
            self.state.timers.cancel(key)
            return
        try:
            ocr = self.task.executor.ocr_lib()
            rows = ocr.ocr(crop, det=False, cls=False) if ocr is not None else None
            if rows and rows[0]:
                text, confidence = rows[0][0]
                if (
                    confidence >= 0.85
                    and len(text) <= 2
                    and text.isascii()
                    and text.isdecimal()
                    and 0 < int(text) <= 60
                ):
                    self.state.timers.set(key, int(text))
                    return
        except (TaskDisabledException, NotInCombatException):
            raise
        except Exception as exc:
            self.task.logger.debug(f"Skill cooldown OCR unavailable: {exc}")
        self.state.timers.set(key, 2.0)

    def skill_cooldown_blocks_turn(self, char: BaseChar, *, allow_burst: bool = True) -> bool:
        """E 明确仍在冷却且切出前 R 未就绪时，暂缓安排技能回合。"""
        return (
            self.state.policy.track_timers
            and self.state.policy.collect_skill_cooldowns
            and self.state.timers.is_active(("skill_cd", char.index, "e"))
            and not (allow_burst and self.slot_state(char).burst_ready)
        )

    def record_perform(self, char: BaseChar) -> None:
        self.slot_state(char).last_perform = self.task.active_time()

    def allies_acted_since(
        self, char: BaseChar, since: float, *, predicate: Callable[[BaseChar], bool] | None = None
    ) -> bool:
        """所选队友是否都在 since 之后完成过行动。没有符合条件的队友时为真。"""
        self.slot_state(char)
        return all(
            ally.last_perform_end >= 0 and ally.last_perform_end > since
            for ally in self.rotation_chars
            if ally is not char and (predicate is None or predicate(ally))
        )

    def _use_default_plan(self, error: Exception) -> None:
        self._plan_modules.close()
        self.meta, self.char_overrides = validate_meta(META, self.team_manager.factory)
        self._custom_plan = False
        mismatch = isinstance(error, CombatTeamError)
        delay = self.PLAN_RETRY_SECONDS if mismatch else self.PLAN_ERROR_RETRY_SECONDS
        self._retry_plan_at = self.task.active_time() + delay
        message = f"默认战斗接管，{delay:g} 秒后重新识别队伍和方案。{type(error).__name__}: {error}"
        if mismatch:
            self.task.logger.warning(message)
        else:
            self.task.logger.exception(message)

    def _load_for_combat(self) -> bool:
        """只在自动调度中容错。显式传入的方案与独立配队校验仍严格检查。"""
        try:
            return self.load_chars()
        except self.plan_interrupts:
            raise
        except Exception as exc:
            if not self._use_selected_plan:
                raise
            self._use_default_plan(exc)
            return self.load_chars(fallback=True)

    def load_chars(self, *, fallback: bool = False) -> bool:
        """从同一帧识别队伍并初始化所有槽位，只在配队变化时报告角色名。"""
        frame = self.task.frame
        in_team, index, count = self.team_manager.team_state(frame)
        if not in_team or not 0 <= index < count <= SLOT_COUNT:
            return False
        self._unavailable_slots.discard(index)
        if self._use_selected_plan and not fallback:
            # Only import after detecting a fight. Keep the package alive for lazy imports in actions.
            self._retry_plan_at = None
            self._plan_modules.close()
            try:
                meta = self._plan_modules.enter_context(load_plan(selected_plan()))
                self.meta, self.char_overrides = validate_meta(meta, self.team_manager.factory)
                self._custom_plan = meta is not META
            except self.plan_interrupts:
                raise
            except Exception as exc:
                self._plan_modules.close()
                raise CombatPlanError(self.task.tr("加载战斗方案失败。{error}").format(error=exc)) from exc
        previous = self.chars
        try:
            chars = self.team_manager.instantiate(self, frame, count, previous)
        except CombatTeamError:
            if not fallback:
                raise
            # 槽位标记仍可见，头像全被遮挡或重复时只用通用动作，不猜角色身份。
            chars = [BaseChar(self, i, confidence=0.0) for i in range(count)]
        now = self.task.active_time()
        self.chars = chars
        # 复查后仍由同一队伍打默认轴时，保留先手队友的行动记录和切人冷却。
        started_at = self.state.started_at if self.state.active else now
        if not self.state.active or self._retry_plan_at is None or chars != previous:
            self.state.reset_team(count)
        self.state.end_reason = ""
        self.state.started_at = started_at
        if self.state.current_index != index:
            self.state.set_current(index, now)
        self._read_optional_hud(frame)
        if chars != previous:
            names = [self.task.tr(self.team_manager.factory.display_msgid(char.char_name)) for char in chars]
            self.task.info_set("Chars", ", ".join(names))
            for char in chars:
                self.task.log_info(f"loaded char[{char.index}]={char.char_name} conf={char.confidence:.2f}")
        return True

    def get_current_char(self) -> BaseChar | None:
        with self._state_lock:
            index = self.state.current_index
            chars = self.chars
            return chars[index] if index is not None and 0 <= index < len(chars) else None

    def has_char(self, char_cls: type[BaseChar] | str) -> BaseChar | None:
        for char in self.chars:
            if isinstance(char_cls, str):
                if char.char_name == char_cls:
                    return char
            elif isinstance(char, char_cls):
                return char
        return None

    @overload
    def require_char[T: BaseChar](self, char_cls: type[T]) -> T: ...

    @overload
    def require_char(self, char_cls: str) -> BaseChar: ...

    def require_char(self, char_cls: type[BaseChar] | str) -> BaseChar:
        """供调度器按类或稳定名取得实际槽位的队员。"""
        name = char_cls if isinstance(char_cls, str) else self.team_manager.factory.name_for_behavior(char_cls)
        matches = [char for char in self.chars if char.char_name == name]
        if not matches:
            raise CombatTeamError(f"Character missing from combat team: {name}")
        if len(matches) > 1:
            raise CombatTeamError(f"Character is ambiguous in combat team: {name}")
        char = matches[0]
        if isinstance(char_cls, type) and not isinstance(char, char_cls):
            raise CombatTeamError(f"{name} uses {char.name}, expected {char_cls.__name__}")
        return char

    def _read_optional_hud(self, frame: np.ndarray) -> None:
        if self._defer_optional_hud:
            self.state.hud_visible = True
            return
        self.state.read_hud(frame)

    def update_state(self, frame: np.ndarray | None = None) -> BaseChar | None:
        """从同一帧更新槽位、元素印记、首领状态，并推进逻辑时钟与定时器。"""
        if frame is None:
            frame = self.task.frame
        in_team, index, count = self.team_manager.team_state(frame)
        hud_visible = in_team and count == len(self.chars) and 0 <= index < count
        self.state.hud_visible = hud_visible
        track_timers = self.state.policy.track_timers and not self._defer_optional_hud
        if track_timers:
            self.state.clock.advance(frozen=not hud_visible or self._switching_chars > 0)
        if not hud_visible:
            if track_timers:
                self.state.timers.tick()
            self.state.hide_hud()
            return None
        previous_index = self.state.current_index
        now = self.task.active_time()
        if previous_index != index:
            with self.input_lock:
                self.state.set_current(index, now)
                self._unavailable_slots.discard(index)
        if previous_index is not None and previous_index != index:
            self.state.timers.clear_prefix(("action", previous_index))
            self.state.events.drop_source(previous_index)
            self.state.pending_preempt = None
            if track_timers and self.switch_cd > 0:
                self.state.slots[previous_index]._switch_cd_stamp = now
                self.state.timers.set(("switch_cd", previous_index), self.switch_cd)
        if track_timers:
            self.state.timers.tick()
        self._read_optional_hud(frame)
        return self.chars[index]

    def request_preempt(
        self,
        target: type[BaseChar] | str | BaseChar | None = None,
        *,
        reason: str = "",
        post_action: Callable[[BaseChar], object] | None = None,
        priority: int = 0,
        rule_name: str = "",
    ) -> bool:
        """登记一次待执行切轴请求；仅在更高或同级优先级时覆盖现有挂起请求。"""
        with self._state_lock:
            if not self.state.policy.allow_preempt:
                return False
            current = self.state.pending_preempt
            if current is not None and priority < current.priority:
                return False
            self.state.pending_preempt = PreemptRequest(
                target=target,
                reason=reason,
                post_action=post_action,
                priority=priority,
                rule_name=rule_name,
            )
            return True

    def should_yield_perform(self, char: BaseChar | None = None) -> bool:
        """是否存在挂起抢占且当前角色未屏蔽 PREEMPT。"""
        with self._state_lock:
            return (
                self.state.active
                and (char is None or char is self.get_current_char())
                and self.state.policy.allow_preempt
                and self.state.pending_preempt is not None
                and not self.is_interrupt_blocked(InterruptKind.PREEMPT)
            )

    def consume_preempt(self) -> PreemptRequest | None:
        with self._state_lock:
            request = self.state.pending_preempt
            self.state.pending_preempt = None
            return request

    def send_flash_signal(self, signal: FlashSignal) -> bool:
        """向异步闪避/弹反监控器发送控制或触发信号。"""
        monitor = self.flash_monitor
        if monitor is None or monitor.is_stopped:
            return False
        monitor.send_signal(signal)
        return True

    @contextmanager
    def preempt_perform_on_flash(self, *, dodge: bool = True, parry: bool = True) -> Generator[Event, None, None]:
        """仅过滤本次行动的抢占，不影响发键和事件。无参时两色均可抢占。"""
        preempted = Event()
        with self.input_lock:
            self._flash_preempt = _FlashPreempt(get_ident(), preempted, dodge, parry)
        try:
            yield preempted
        finally:
            with self.input_lock:
                self._flash_preempt = None

    def on_flash_defense_sent(self, color: str | None = None) -> None:
        """在发键成功后通知角色行动，由调度线程在检查点让出。"""
        with self.input_lock:
            pending = self._flash_preempt
            if (
                pending is not None
                and ((pending.dodge and color in (None, "red")) or (pending.parry and color in (None, "yellow")))
                and self.state.policy.allow_preempt
                and not self.is_interrupt_blocked(InterruptKind.PREEMPT)
            ):
                pending.event.set()

    def try_break_shield(self) -> bool:
        if not self.state.hud_visible:
            return False
        boss = self.state.boss if self.state.policy.collect_boss else read_boss_state(self.task.frame)
        if not boss.can_break_shield:
            return False
        now = self.task.active_time()
        if now - self._last_break_press >= 0.35:
            with self.input_lock:
                self._last_break_press = now
                self.task.send_key("f")
        return True

    def handle_frame_action(self) -> bool:
        """调度器可以消费当前帧，在技能、普攻或切人之前插入优先动作。"""
        if self.is_interrupt_blocked(InterruptKind.FRAME_ACTION):
            return False
        if not self.state.active:
            return False
        if self._interrupt_action is not None and self._interrupt_action():
            return True
        if self._scheduler is not None and self.state.policy.auto_break_shield and self._scheduler.try_break_shield():
            return True
        if self.frame_action is not None and self.frame_action():
            return True
        return self.state.hud_visible and self._try_entry_lock()

    def _leave(self, reason: str) -> bool:
        self._entry_lock_until = None
        with self.flash_monitor_lock:
            self.state.active = False
            self._retire_flash_monitor()
        self._unavailable_slots.clear()
        self.state.skip_combat_check = False
        self.state.end_reason = reason
        self.state.timers.clear()
        self.state.events.clear()
        self.state.pending_preempt = None
        self.state.clear_hud()
        if isinstance(scene := self.task.scene, CombatScene):
            scene.checked.discard(self)
        return False

    def stop_flash_monitor(self) -> None:
        """任务暂停或销毁时立即取消监控，避免在输入线程退出前继续使用旧帧。"""
        with self.flash_monitor_lock:
            self._retire_flash_monitor()

    def _retire_flash_monitor(self) -> None:
        """Called with flash_monitor_lock held."""
        monitor = self.flash_monitor
        self.flash_monitor = None
        if monitor is not None:
            monitor.stop(timeout=0)

    def reset_combat_state(self, reason: str = "combat reset") -> None:
        self._leave(reason)
        self.chars = []
        self.state.reset_team(0)
        self._plan_modules.close()

    def _check_in_combat(self) -> bool:
        scene = self.task.scene
        if self.state.active:
            if isinstance(scene, CombatScene) and self in scene.checked:
                return True
            current = self.get_current_char()
            if current is None or not current.skip_combat_check():
                if not self.on_combat_check():
                    self.task.log_info("on_combat_check failed")
                    return self._leave("on_combat_check failed")
                if self.combat_end_condition is not None and self.combat_end_condition():
                    return self._leave("end condition reached")
                if not self.detect_in_combat():
                    return self._leave("combat ended")
        elif self.detect_enter_combat() and self._load_for_combat():
            self.state.active = True
        else:
            return False
        if isinstance(scene, CombatScene):
            scene.checked.add(self)
        return True

    def in_combat(self) -> bool:
        """检测入战或脱战，保护检测期间的框架 sleep 回调免于重入。"""
        previous = self.task.in_sleep_check
        self.task.in_sleep_check = True
        try:
            return self._check_in_combat()
        except (*self.plan_interrupts, NotImplementedError, CombatTeamError, CombatPlanError):
            raise
        except Exception as exc:
            self.task.logger.error("combat detection failed", exc)
            return self._leave("combat detection failed")
        finally:
            self.task.in_sleep_check = previous

    def check_combat(self) -> None:
        if self.state.active and not self.state.skip_combat_check and not self.in_combat():
            self.raise_not_in_combat(self.state.end_reason)
        pending = self._flash_preempt
        if (
            pending is not None
            and pending.event.is_set()
            and pending.thread_id == get_ident()
            and not self.is_interrupt_blocked(InterruptKind.PREEMPT)
        ):
            raise FlashDefensePreempted

    def raise_not_in_combat(
        self,
        message: str,
        *,
        error_type: type[NotInCombatException] = NotInCombatException,
    ) -> NoReturn:
        self.task.logger.info(message)
        dead = self.is_char_dead()
        self._leave(message)
        if dead:
            raise CharDeadException(message)
        raise error_type(message)

    def sleep_check(self) -> None:
        """ok-script 在调用此守卫前已获取新帧。"""
        if self.state.active and not self.state.skip_combat_check:
            self.update_state()
            self.check_combat()
            self.handle_frame_action()

    def sleep(self, seconds: float, check_combat: bool = True) -> None:
        previous = self.state.skip_combat_check
        if not check_combat:
            self.state.skip_combat_check = True
        try:
            with self.task.use_sleep_check(self.sleep_check, self.sleep_check_interval):
                self.task.sleep(seconds)
        finally:
            self.state.skip_combat_check = previous

    def switch_to(
        self,
        target: BaseChar,
        post_action: Callable[[BaseChar], object] | None = None,
        *,
        abort_on_unexpected_switch: bool = False,
    ) -> BaseChar:
        """切到指定队员，等待 HUD 确认后再返回。调度器决定目标与后续动作。"""
        self.slot_state(target)
        current = self.get_current_char()
        if target.index in self._unavailable_slots and current is not target:
            raise _SwitchUnavailable(f"本场暂时无法切入 {target}（{target.index + 1} 号位）")
        if current is not None and current is not target and self.is_interrupt_blocked(InterruptKind.SWITCH):
            raise PreemptBlockedError(f"Cannot switch out while {current.name} blocks SWITCH")
        last_send = -1.0
        recorded = None
        switched = False
        remaining = self.switch_char_time_out
        visible_since = self.task.active_time()
        # 演出时无法切人，给界面恢复留出有上限的额外时间。
        self._switching_chars += 1
        try:
            for frame in self.task.loop(
                time_out=self.switch_char_time_out + self.HUD_HIDE_TIMEOUT, raise_if_time_out=False
            ):
                observed = self.update_state(frame)
                now = self.task.active_time()
                if visible_since is not None:
                    remaining -= now - visible_since
                visible_since = now if observed is not None else None
                if remaining <= 0 and observed is not target:
                    break
                if self.handle_frame_action():
                    self.check_combat()
                    continue
                if observed is target:
                    switched = True
                    break
                self.check_combat()
                if observed is None:
                    continue
                if abort_on_unexpected_switch and current is not None and observed is not current:
                    return observed
                if target.wait_switch():
                    self.sleep(self.switch_poll_interval)
                    continue
                if last_send < 0 or now - last_send >= self.switch_key_interval:
                    if observed is not recorded:
                        self.remember_skill_cooldown(observed, frame=frame)
                        recorded = observed
                    self.send_switch_char_key(target)
                    last_send = self.task.active_time()
        finally:
            self._switching_chars -= 1
            if self._switching_chars == 0 and self.state.hud_visible and self.state.policy.track_timers:
                self.state.clock.advance(frozen=False)
        if switched:
            if post_action is not None:
                post_action(target)
            return target
        # 切人失败不等于脱战。只有自动调度且仍能确认出战槽位时才继续本场。
        if self._use_selected_plan and self.scheduler is not None and self.state.active and self.state.hud_visible:
            self.check_combat()
            if not self.is_char_dead():
                self._unavailable_slots.add(target.index)
                raise _SwitchUnavailable(f"切换 {current} -> {target}（{target.index + 1} 号位）超时")
        self.raise_not_in_combat(f"failed switch chars {current} -> {target}", error_type=SwitchTimeoutException)

    def wait_combat(self, time_out: float = 10.0, raise_if_not_found: bool = True) -> bool:
        for _ in self.task.loop(time_out=time_out, raise_if_time_out=False):
            if self.in_combat():
                return True
            self.on_wait_combat_tick()
            if self.wait_combat_interval > 0:
                self.task.sleep(self.wait_combat_interval)
        if raise_if_not_found:
            raise WaitFailedException("wait_combat timed out")
        return False

    def frames(self) -> Iterator[np.ndarray | None]:
        """每次调度前更新队伍状态并产出本次取帧结果，取帧超时时可能为 None。"""
        if not self.state.active:
            return
        for frame in self.task.loop(time_out=inf):
            self.update_state(frame)
            if not self.in_combat():
                if self.is_char_dead():
                    raise CharDeadException(self.state.end_reason)
                return
            if self._retry_plan_at is not None:
                due = self.task.active_time() >= self._retry_plan_at
                if not self.state.hud_visible:
                    # 入战只读到前一两个槽位时，完整 HUD 恢复也会触发人数不一致。
                    # 只接受更多可见槽位，避免对演出中消失的队友作出判断。
                    if not due or frame is None:
                        continue
                    visible, _, count = self.team_manager.team_state(frame)
                    if not visible or count <= len(self.chars):
                        continue
                if due:
                    # 在默认动作之间交接，先退出旧调度器及其闪避监听，再按这帧重读方案。
                    return
            if not self.handle_frame_action():
                yield frame
            if not self.state.active:
                return

    def combat_once(self, wait_combat_time: float = 0.0, raise_if_not_found: bool = True) -> bool:
        if not self._dispatch_lock.acquire(blocking=False):
            raise RuntimeError("combat_once is already running for this Combat")
        try:
            return self._dispatch_combat(wait_combat_time, raise_if_not_found)
        finally:
            self._scheduler = None
            self._retry_plan_at = None
            self.state.set_policy(CombatPolicy())
            self._plan_modules.close()
            self._dispatch_lock.release()

    def _dispatch_combat(self, wait_combat_time: float, raise_if_not_found: bool) -> bool:
        entered = False
        started_at = 0.0
        outcome = CombatOutcome.NOT_ENTERED
        reason = "wait_combat timed out" if wait_combat_time > 0 else "not in combat"
        try:
            try:
                with self.task.use_sleep_check(self.sleep_check, self.sleep_check_interval):
                    self._defer_optional_hud = True
                    try:
                        entered = (
                            self.wait_combat(wait_combat_time, False) if wait_combat_time > 0 else self.in_combat()
                        )
                    finally:
                        self._defer_optional_hud = False
                    if not entered:
                        if raise_if_not_found:
                            raise WaitFailedException(reason)
                        return False
                    started_at = self.state.started_at
                    self._run_plans()
                    outcome = CombatOutcome.SCHEDULER_RETURNED if self.state.active else CombatOutcome.ENDED
                    reason = self.state.end_reason or "scheduler returned"
            except CharDeadException:
                raise
            except NotInCombatException as exc:
                reason = str(exc)
                outcome = (
                    CombatOutcome.SWITCH_TIMEOUT if isinstance(exc, SwitchTimeoutException) else CombatOutcome.ENDED
                )
                self._leave(reason)
                self.task.logger.info(f"combat_once out of combat: {exc}")
            if entered:
                self.combat_end()
            return entered
        except TaskDisabledException:
            outcome, reason = CombatOutcome.TASK_DISABLED, "task disabled"
            self.reset_combat_state(reason)
            raise
        except CharDeadException as exc:
            outcome, reason = CombatOutcome.CHAR_DEAD, str(exc)
            self._leave(reason)
            self.state.reset_team(len(self.chars))
            raise
        except Exception as exc:
            reason = str(exc) or type(exc).__name__
            if entered or not isinstance(exc, WaitFailedException):
                outcome = CombatOutcome.INTERRUPTED
            if entered or self.state.active:
                self.reset_combat_state("combat interrupted")
            raise
        finally:
            duration = max(0.0, self.task.active_time() - started_at) if entered else 0.0
            self.last_result = CombatResult(entered, outcome, reason, duration)

    def _run_plans(self) -> None:
        opening = True
        while self.state.active:
            try:
                self._scheduler = self._create_scheduler()
                self._run_scheduler(self._scheduler, opening=opening)
            except self.plan_interrupts:
                raise
            except Exception as exc:
                if not self.state.active or not (self._custom_plan or isinstance(exc, _SwitchUnavailable)):
                    raise
                self._use_default_plan(exc)
                loaded = self.load_chars(fallback=True)
            else:
                if (
                    not self.state.active
                    or self._retry_plan_at is None
                    or self.task.active_time() < self._retry_plan_at
                ):
                    return
                self.task.logger.info("重新识别队伍并尝试选定的战斗方案")
                loaded = self._load_for_combat()
            if not loaded:
                self._leave("team HUD unavailable during plan change")
                return
            opening = False

    def _run_scheduler(self, scheduler: BaseScheduler, *, opening: bool = True) -> None:
        policy = scheduler.policy
        self.state.set_policy(policy)
        self._last_break_press = -inf
        if self.state.hud_visible:
            self._read_optional_hud(self.task.frame)
        if opening and self._on_enter is not None:
            self._on_enter()
        auto_lock = self._auto_lock_by_default if policy.auto_lock is None else policy.auto_lock
        if opening and auto_lock:
            self._next_lock_press = self.task.active_time()
            self._entry_lock_until = self._next_lock_press + 1.6
            self._try_entry_lock()
        elif not auto_lock:
            self._entry_lock_until = None
        if policy.auto_dodge is False and policy.auto_parry is False:
            scheduler.run()
            return
        settings = self._flash_settings()
        dodge = (settings.enabled and settings.dodge_enabled) if policy.auto_dodge is None else policy.auto_dodge
        parry = (settings.enabled and settings.parry_enabled) if policy.auto_parry is None else policy.auto_parry
        if dodge or parry:
            with CombatFlashDefense(self, settings).running(dodge=dodge, parry=parry):
                scheduler.run()
        else:
            scheduler.run()

    def combat_end(self) -> None:
        reason = self.state.end_reason or "combat ended"
        current = self.get_current_char()
        try:
            if current is not None:
                current.on_combat_end(self.chars)
        except TaskDisabledException:
            self.chars = []
            reason = "task disabled"
            raise
        finally:
            self._leave(reason)
            self.state.reset_team(len(self.chars))
            self._plan_modules.close()
