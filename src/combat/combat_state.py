from dataclasses import dataclass, field
from enum import StrEnum

from src.combat.combat_events import CombatEvent, EventQueue, PreemptRequest
from src.combat.combat_policy import CombatPolicy
from src.combat.combat_timers import CombatClock, CombatTimers
from src.image.combat_hud import BossState, read_boss_state
from src.image.element_marks import ELEMENTS, read_element_marks


class CombatOutcome(StrEnum):
    NOT_ENTERED = "not_entered"
    ENDED = "ended"
    SCHEDULER_RETURNED = "scheduler_returned"
    SWITCH_TIMEOUT = "switch_timeout"
    CHAR_DEAD = "char_dead"
    TASK_DISABLED = "task_disabled"
    INTERRUPTED = "interrupted"


@dataclass(frozen=True)
class CombatResult:
    """最近一次调度尝试的结果。duration 是入战后经过的活跃秒数。"""

    entered: bool
    outcome: CombatOutcome
    reason: str
    duration: float


@dataclass
class SlotState:
    """本场战斗中，该槽位最近的切出、切入、行动开始和完整行动结束时间。"""

    last_switch_time: float = -1.0
    last_switch_in_time: float = -1.0
    last_perform: float = -1.0
    last_perform_end: float = -1.0
    burst_ready: bool = False
    _switch_cd_stamp: float | None = field(default=None, init=False, repr=False, compare=False)


@dataclass
class CombatState:
    """一场战斗的共享状态。角色和调度器始终读取 Combat 持有的同一个实例。"""

    active: bool = False
    current_index: int | None = None
    slots: tuple[SlotState, ...] = ()
    started_at: float = 0.0
    end_reason: str = ""
    skip_combat_check: bool = False
    freeze_durations: list[tuple[float, float, float]] = field(default_factory=list)
    element_marks: dict[str, int] = field(default_factory=lambda: dict.fromkeys(ELEMENTS, 0))
    boss: BossState = field(default_factory=BossState)
    hud_visible: bool = False
    policy: CombatPolicy = field(default_factory=CombatPolicy)
    clock: CombatClock = field(default_factory=CombatClock)
    timers: CombatTimers = field(init=False, repr=False, compare=False)
    events: EventQueue = field(default_factory=EventQueue, repr=False, compare=False)
    pending_preempt: PreemptRequest | None = field(default=None, repr=False, compare=False)
    _previous_marks: dict[str, int] | None = field(default=None, init=False, repr=False, compare=False)
    _was_boss_broken: bool = field(default=False, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        self.timers = CombatTimers(self.clock)

    def set_policy(self, policy: CombatPolicy) -> None:
        self.policy = policy
        self.events.set_enabled(policy.collect_events)
        if not policy.allow_preempt:
            self.pending_preempt = None
        if not policy.track_timers:
            self.clock.reset()
            self.timers.clear()
        if not policy.collect_element_marks:
            self.element_marks = dict.fromkeys(ELEMENTS, 0)
            self._previous_marks = None
        if not policy.collect_boss:
            self.boss = BossState()
            self._was_boss_broken = False

    def read_hud(self, frame) -> None:
        self.hud_visible = True
        if self.policy.collect_element_marks:
            marks = read_element_marks(frame)
            # 印记生成、消耗时的光效可短暂遮住相邻球。入战直接取值，之后逐元素确认变化。
            if self._previous_marks is None:
                self.element_marks = marks.copy()
            else:
                for element, count in marks.items():
                    if count == self._previous_marks[element]:
                        self.element_marks[element] = count
            self._previous_marks = marks
        if self.policy.collect_boss:
            boss = self.boss = read_boss_state(frame)
            if boss.broken and not self._was_boss_broken:
                self.events.emit(CombatEvent("boss.broken", source_index=None, timestamp=self.clock.now))
            if boss.present or boss.broken:
                self._was_boss_broken = boss.broken

    def hide_hud(self) -> None:
        """暂时丢失 HUD 时撤下可见读数，保留槽位、印记和首领状态变化的基准。"""
        self.hud_visible = False
        self.boss = BossState()

    def clear_hud(self) -> None:
        self.element_marks = dict.fromkeys(ELEMENTS, 0)
        self._previous_marks = None
        self._was_boss_broken = False
        self.hide_hud()

    def reset_team(self, team_size: int) -> None:
        self.current_index = None
        self.slots = tuple(SlotState() for _ in range(team_size))
        self.started_at = 0.0
        self.freeze_durations.clear()
        self.clock.reset()
        self.timers.clear()
        self.events.clear()
        self.pending_preempt = None
        self.clear_hud()

    def set_current(self, index: int, now: float) -> None:
        """同一次 HUD 确认同时记录切出和切入。重复看到同一角色时保留原时间。"""
        if not 0 <= index < len(self.slots):
            raise IndexError(f"Invalid team slot: {index}")
        if self.current_index == index:
            return
        if self.current_index is not None:
            self.slots[self.current_index].last_switch_time = now
        self.slots[index].last_switch_in_time = now
        self.current_index = index
