from __future__ import annotations

import numpy as np

from src.char.base_char import BaseChar, SkillCastResult, SwitchPriority
from src.combat.combat_events import InterruptKind
from src.image.minamoto_chiyo_fire import FIRE_SLOT_COUNT, read_minamoto_chiyo_fire


class MinamotoChiyo(BaseChar):
    """零星专武源千代：按业火读数输出，破防期间最多再回火一次。"""

    display_name = "源千代"
    defer_opening = True
    BURST_SETTLE = 5.7
    BURST_CONFIRM_SETTLE = 0.45
    HEAVY_DOWN_TIME = 1.6
    HEAVY_SETTLE = 0.3
    MAX_FIRE = FIRE_SLOT_COUNT
    FIRE_SAMPLE_INTERVAL = 0.15
    FIRE_READ_GRACE = 0.45
    FOLLOWUP_INTERVAL = 0.22
    INITIAL_STALL_TIMEOUT = 3.8
    STALL_TIMEOUT = 2.8
    UNKNOWN_LIMIT = 8
    UNKNOWN_TIMEOUT = 2.4
    MAX_SPEND_DURATION = 7.0
    MAX_FIELD_DURATION = 20.0

    def get_switch_priority(self, current_char: BaseChar | None = None) -> int:
        if self.state.boss.broken:
            return SwitchPriority.HIGH + 10
        if self.combat.allies_acted_since(self, self.last_perform_end):
            return SwitchPriority.HIGH
        return SwitchPriority.LOW

    def _read_fire(self, frame: np.ndarray) -> int | None:
        return read_minamoto_chiyo_fire(frame) if self.state.hud_visible else None

    def _sample_fire(self, grace: float = FIRE_READ_GRACE) -> int | None:
        next_sample = self.task.active_time()
        for frame in self.action_frames(grace):
            now = self.task.active_time()
            if now < next_sample:
                continue
            next_sample = now + self.FIRE_SAMPLE_INTERVAL
            fire = self._read_fire(frame)
            if fire is not None:
                return fire
        return None

    def _needs_e(self, fire: int | None) -> bool:
        return fire != self.MAX_FIRE or (
            self.state.policy.collect_element_marks and int(self.state.element_marks.get("dark", 0)) < 2
        )

    def _perform_heavy(self) -> bool:
        with self.combat.uninterruptible(InterruptKind.PREEMPT):
            return self.hold_attack(self.HEAVY_DOWN_TIME, settle=self.HEAVY_SETTLE)

    def _cast_burst_r(self) -> bool:
        with self.combat.uninterruptible(InterruptKind.PREEMPT):
            started = self.task.active_time()
            result = self.cast_skill_once("r", settle=self.BURST_CONFIRM_SETTLE)
            if result is SkillCastResult.CONFIRMED:
                remaining = max(0.0, self.BURST_SETTLE - (self.task.active_time() - started))
                if remaining > 0 and not self.wait_action(remaining):
                    return False
            return result.sent

    def _can_act(self, deadline: float) -> bool:
        return self.state.active and self.is_current_char and self.task.active_time() < deadline

    def _dodge_skip_a12(self, *, deadline: float = float("inf")) -> bool:
        for _ in range(2):
            if not self._can_act(deadline) or not self.state.boss.broken or not self.normal_attack():
                return False
            if not self._can_act(deadline) or not self.state.boss.broken or not self.dodge():
                return False
        return True

    def _spend_fire(self, *, deadline: float) -> bool:
        started = next_sample = next_click = progress_at = self.task.active_time()
        timeout = min(self.MAX_SPEND_DURATION, max(0.0, deadline - started))
        if not timeout:
            return False
        end = started + timeout
        previous: int | None = None
        unknown = 0
        unknown_since: float | None = None
        consumed = False
        for frame in self.action_frames(timeout):
            now = self.task.active_time()
            if now >= end:
                break
            if now >= next_sample:
                next_sample = now + self.FIRE_SAMPLE_INTERVAL
                fire = self._read_fire(frame)
                if fire is None:
                    unknown += 1
                    if unknown_since is None:
                        unknown_since = now
                    if unknown >= self.UNKNOWN_LIMIT and now - unknown_since >= self.UNKNOWN_TIMEOUT:
                        return True
                else:
                    unknown = 0
                    unknown_since = None
                    # 入场或技能刚结束时 HUD 可能仍是空槽，已有正读数后清零则立即停手。
                    if fire == 0 and ((previous is not None and previous > 0) or now - started >= self.FIRE_READ_GRACE):
                        return True
                    if previous is not None and fire != previous:
                        progress_at = now
                        if fire < previous:
                            consumed = True
                    previous = fire
            stall_timeout = self.STALL_TIMEOUT if consumed else self.INITIAL_STALL_TIMEOUT
            if now - progress_at >= stall_timeout:
                return True
            if now < next_click or (previous == 0 and now - started < self.FIRE_READ_GRACE):
                continue
            if not self.wait_action() or not self._can_act(deadline):
                return False
            if self.task.active_time() >= end:
                break
            if self.task.click(down_time=self.ATTACK_DOWN_TIME) is False:
                continue
            next_click = self.task.active_time() + (self.FOLLOWUP_INTERVAL if consumed else self.ATTACK_INTERVAL)
        return self._can_act(deadline)

    def _fill_fire(self, fire: int | None, deadline: float) -> bool:
        # 首轮保留大招给首领破防。单人、非首领及后续轮次直接使用。
        use_r = (
            self.state.boss.broken
            or not self.state.boss.present
            or self.last_perform_end >= 0
            or len(self.combat.rotation_chars) == 1
        )
        if use_r and self.skill_ready("r") and self._can_act(deadline) and self._cast_burst_r():
            fire = self._sample_fire(0.25)
        if not self._can_act(deadline):
            return False
        if self._needs_e(fire):
            self.cast_skill_once("e")
        if not self._can_act(deadline):
            return False
        fire = self._sample_fire(0.25)
        if fire == self.MAX_FIRE:
            return self._can_act(deadline)
        return self._can_act(deadline - self.HEAVY_DOWN_TIME - self.HEAVY_SETTLE) and self._perform_heavy()

    def _extend_burst(self, deadline: float) -> None:
        if not self.dodge() or not self._can_act(deadline) or not self.state.boss.broken:
            return
        ready = self.skill_ready("r")
        if not self._can_act(deadline) or not self.state.boss.broken:
            return
        if ready:
            if self._needs_e(0):
                self.cast_skill_once("e")
            if not self._can_act(deadline) or not self.state.boss.broken:
                return
            self._cast_burst_r()
        else:
            if not self._can_act(deadline - self.HEAVY_DOWN_TIME - self.HEAVY_SETTLE) or not self._perform_heavy():
                return
            if self._needs_e(self._sample_fire(0.25)) and self._can_act(deadline) and self.state.boss.broken:
                self.cast_skill_once("e")
        if self.state.boss.broken:
            self._dodge_skip_a12(deadline=deadline)
        if self._can_act(deadline):
            self._spend_fire(deadline=deadline)

    def do_perform(self) -> None:
        if not self.wait_action():
            return
        deadline = self.task.active_time() + self.MAX_FIELD_DURATION
        self.cast_skill_once("q")
        fire = self._sample_fire()
        if not self._can_act(deadline):
            return
        if (fire is None or fire < 5) and not self._fill_fire(fire, deadline):
            return
        if not self._spend_fire(deadline=deadline):
            return
        if self.state.boss.broken and self._can_act(deadline - 1.0):
            self._extend_burst(deadline)
