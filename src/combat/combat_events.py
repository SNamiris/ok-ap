from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import Flag, auto
from threading import RLock
from types import MappingProxyType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.char.base_char import BaseChar


class InterruptKind(Flag):
    """不可抢占区间可屏蔽的中断类型。默认屏蔽全部，各项可按需单独放行或屏蔽。"""

    NONE = 0
    PREEMPT = auto()
    FRAME_ACTION = auto()
    SWITCH = auto()
    ALL = PREEMPT | FRAME_ACTION | SWITCH


def resolve_interrupt_mask(
    block: InterruptKind | None = None,
    *,
    preempt: bool | None = None,
    frame_action: bool | None = None,
    switch: bool | None = None,
) -> InterruptKind:
    """按基础掩码与逐项开关合成最终屏蔽位。未显式传入时默认屏蔽 ALL。"""
    mask = InterruptKind.ALL if block is None else block
    for flag, enabled in (
        (InterruptKind.PREEMPT, preempt),
        (InterruptKind.FRAME_ACTION, frame_action),
        (InterruptKind.SWITCH, switch),
    ):
        if enabled is True:
            mask |= flag
        elif enabled is False:
            mask &= ~flag
    return mask


class PreemptBlockedError(RuntimeError):
    """当前出战角色声明了不可切出保护时，拒绝直接执行切人。"""


class FlashDefensePreempted(Exception):
    """闪光防御已发键，默认调度器应重新评估当前角色的行动。"""


@dataclass(frozen=True)
class CombatEvent:
    """战斗中角色、定时器或外部条件发出的事件快照。"""

    name: str
    source_index: int | None = None
    timestamp: float = 0.0
    payload: Mapping[str, object] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "payload", MappingProxyType(dict(self.payload)))


@dataclass(frozen=True)
class PreemptRequest:
    """挂起的切轴请求，由协作让出点安全消费后再由调度器执行 switch_to。"""

    target: type[BaseChar] | str | BaseChar | None = None
    reason: str = ""
    post_action: Callable[[BaseChar], object] | None = None
    priority: int = 0
    rule_name: str = ""


class EventQueue:
    """单场战斗的线程安全 FIFO 事件队列，避免回调重入切人。"""

    def __init__(self) -> None:
        self._queue: deque[CombatEvent] = deque()
        self._lock = RLock()
        self._enabled = True

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            self._enabled = enabled
            if not enabled:
                self._queue.clear()

    def emit(self, event: CombatEvent) -> CombatEvent:
        with self._lock:
            if self._enabled:
                self._queue.append(event)
            return event

    def drain(self) -> list[CombatEvent]:
        with self._lock:
            if not self._queue:
                return []
            events = list(self._queue)
            self._queue.clear()
            return events

    def drop_source(self, source_index: int) -> None:
        """丢弃指定旧槽位尚未消费的残留事件，保留全局事件。"""
        with self._lock:
            if not self._queue:
                return
            self._queue = deque(event for event in self._queue if event.source_index != source_index)

    def clear(self) -> None:
        with self._lock:
            self._queue.clear()

    def __bool__(self) -> bool:
        with self._lock:
            return bool(self._queue)

    def __len__(self) -> int:
        with self._lock:
            return len(self._queue)
