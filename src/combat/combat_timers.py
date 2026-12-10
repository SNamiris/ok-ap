from __future__ import annotations

from collections.abc import Callable, Hashable
from dataclasses import dataclass
from math import inf, nextafter


class CombatClock:
    """可冻结的战斗逻辑时钟。

    底层读取 ``task.active_time()``，自动继承任务暂停冻结。
    仅在非冻结帧之间推进，避免恢复首帧把整段冻结耗时补加上去。
    """

    def __init__(self, active_time_fn: Callable[[], float] | None = None) -> None:
        self._active_time: Callable[[], float] = active_time_fn or (lambda: 0.0)
        self.now: float = 0.0
        self._last_raw: float | None = None
        self._frozen: bool = False

    def bind(self, active_time_fn: Callable[[], float]) -> None:
        self._active_time = active_time_fn

    def reset(self) -> None:
        self.now = 0.0
        self._last_raw = self._active_time()
        self._frozen = False

    def advance(self, *, frozen: bool = False) -> float:
        """推进逻辑时钟并返回当前逻辑秒数。"""
        raw = self._active_time()
        if self._last_raw is None:
            self._last_raw = raw
            self._frozen = frozen
            return self.now

        dt = max(0.0, raw - self._last_raw)
        self._last_raw = raw

        if not self._frozen and not frozen:
            self.now += dt
        self._frozen = frozen
        return self.now


@dataclass
class TimerEntry:
    expires_at: float
    interval: float | None = None
    version: int = 0
    on_expire: Callable[[], None] | None = None


class CombatTimers:
    """基于 dict 原地覆盖与每帧扫描的轻量战斗定时器管理器。"""

    def __init__(self, clock: CombatClock) -> None:
        self._clock = clock
        self._entries: dict[Hashable, TimerEntry] = {}
        self._next_version: int = 0

    def _alloc_version(self) -> int:
        version = self._next_version
        self._next_version += 1
        return version

    def set(
        self,
        key: Hashable,
        duration: float,
        *,
        interval: float | None = None,
        on_expire: Callable[[], None] | None = None,
        mode: str = "replace",
    ) -> float:
        """按相对时长设置或原地刷新定时器。

        mode:
        - "replace": 直接覆盖为 ``clock.now + duration``
        - "max": 保留原到期时间与新时间中的较晚者
        - "extend": 在当前未过期基准上顺延 ``duration``
        """
        if duration < 0:
            raise ValueError("duration must be nonnegative")
        if interval is not None and interval <= 0:
            raise ValueError("interval must be positive")
        if mode not in ("replace", "max", "extend"):
            raise ValueError(f"Unsupported timer mode: {mode}")

        target = self._clock.now + duration
        existing = self._entries.get(key)
        if existing is not None:
            if mode == "max":
                target = max(existing.expires_at, target)
            elif mode == "extend":
                target = max(existing.expires_at, self._clock.now) + duration

        return self.set_until(key, target, interval=interval, on_expire=on_expire)

    def set_until(
        self,
        key: Hashable,
        expires_at: float,
        *,
        interval: float | None = None,
        on_expire: Callable[[], None] | None = None,
    ) -> float:
        """按绝对逻辑时间原地覆盖（适合每帧从视觉进度重算）。"""
        if interval is not None and interval <= 0:
            raise ValueError("interval must be positive")
        entry = self._entries.get(key)
        if entry is None:
            self._entries[key] = TimerEntry(
                expires_at=expires_at,
                interval=interval,
                version=self._alloc_version(),
                on_expire=on_expire,
            )
        else:
            entry.expires_at = expires_at
            entry.interval = interval
            entry.version = self._alloc_version()
            if on_expire is not None:
                entry.on_expire = on_expire
        return expires_at

    def cas_set(
        self,
        key: Hashable,
        expected_version: int,
        new_expires_at: float,
        *,
        interval: float | None = None,
        on_expire: Callable[[], None] | None = None,
    ) -> bool:
        """仅在条目存在且版本号匹配时原地更新，防止旧快照覆写。"""
        if interval is not None and interval <= 0:
            raise ValueError("interval must be positive")
        entry = self._entries.get(key)
        if entry is None or entry.version != expected_version:
            return False
        entry.expires_at = new_expires_at
        if interval is not None:
            entry.interval = interval
        if on_expire is not None:
            entry.on_expire = on_expire
        entry.version = self._alloc_version()
        return True

    def version(self, key: Hashable) -> int | None:
        entry = self._entries.get(key)
        return None if entry is None else entry.version

    def is_active(self, key: Hashable) -> bool:
        entry = self._entries.get(key)
        return entry is not None and entry.expires_at > self._clock.now

    def remaining(self, key: Hashable) -> float:
        entry = self._entries.get(key)
        if entry is None:
            return 0.0
        return max(0.0, entry.expires_at - self._clock.now)

    def cancel(self, key: Hashable) -> bool:
        return self._entries.pop(key, None) is not None

    def clear_prefix(self, prefix: tuple[Hashable, ...]) -> None:
        """按元组 Key 前缀批量清理（例如切出槽位时清理局部动作节拍）。"""
        n = len(prefix)
        to_remove = [k for k in self._entries if isinstance(k, tuple) and len(k) >= n and k[:n] == prefix]
        for key in to_remove:
            self._entries.pop(key, None)

    def clear(self) -> None:
        self._entries.clear()

    def tick(self) -> None:
        """每帧扫描到期条目；固定周期条目按锚点推进以消除累积漂移。"""
        now = self._clock.now
        due_keys = [k for k, v in self._entries.items() if v.expires_at <= now]
        for key in due_keys:
            entry = self._entries.get(key)
            if entry is None or entry.expires_at > now:
                continue

            callback = entry.on_expire
            if entry.interval is None:
                self._entries.pop(key, None)
            else:
                steps = int((now - entry.expires_at) // entry.interval) + 1
                next_at = entry.expires_at + steps * entry.interval
                if next_at <= now:
                    next_at = max(now + entry.interval, nextafter(now, inf))
                entry.expires_at = next_at
                entry.version = self._alloc_version()

            if callback is not None:
                callback()
