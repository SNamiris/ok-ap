from __future__ import annotations

from src.char.base_char import BaseChar
from src.combat.combat_events import InterruptKind


class Metsa(BaseChar):
    display_name = "米砂"
    HEAVY_DOWN_TIME = 0.65
    HEAVY_SETTLE_TIME = 0.35

    BUFF_DURATION = 24.0
    PASSIVE_TIMER_KEY = ("team", "metsa_passive")
    PASSIVE_DURATION = 24.0
    BURST_TIMER_KEY = ("team", "metsa_burst")
    BURST_DURATION = 24.0
    DEF_SHRED_TIMER_KEY = ("team", "metsa_def_shred")
    DEF_SHRED_DURATION = 12.0

    def _can_continue(self) -> bool:
        return self.state.active and self.is_current_char and not self.combat.should_yield_perform(self)

    def _set_timer(self, key: tuple[str, str], duration: float) -> None:
        if self.state.policy.track_timers:
            self.state.timers.set(key, duration)

    def cast_burst(self) -> bool:
        """大招就绪时释放：全队回血、产 3 蓝球 + 3 绿球，并附加 24s 木/风属性增伤。"""
        if not self.skill_ready("r"):
            return True
        with self.combat.uninterruptible(InterruptKind.SWITCH):
            if not self.cast_skill("r"):
                return False
        self._set_timer(self.BURST_TIMER_KEY, self.BURST_DURATION)
        if self._can_continue():
            self.combat.emit("metsa.burst_ready", source=self)
        return True

    def cast_gather_and_shred(
        self,
        *,
        duration: float | None = None,
        settle: float | None = None,
    ) -> bool:
        """长按重击：大范围聚怪、将场上蓝/绿球拉到身边吃满被动增伤，并直接挂上减防。"""
        hold_time = self.HEAVY_DOWN_TIME if duration is None else duration
        wait = self.HEAVY_SETTLE_TIME if settle is None else settle
        with self.combat.uninterruptible(InterruptKind.SWITCH):
            if not self.hold_attack(hold_time, settle=wait):
                return False
        self._set_timer(self.PASSIVE_TIMER_KEY, self.PASSIVE_DURATION)
        self._set_timer(self.DEF_SHRED_TIMER_KEY, self.DEF_SHRED_DURATION)
        return True

    def do_perform(self) -> None:
        # 1. 有大招先开大；无大招跳过 R，直接从 E 起手
        if self.skill_ready("r"):
            self.cast_burst()
        if not self._can_continue():
            return
        # 2. 释放小技能 E：产 4 蓝球 + 1 封印技
        with self.combat.uninterruptible(InterruptKind.SWITCH):
            self.cast_skill("e")
        # 3. 奇波技 Q 就绪时补放
        if self._can_continue() and self.skill_ready("q"):
            with self.combat.uninterruptible(InterruptKind.SWITCH):
                self.cast_skill_once("q")
        if not self._can_continue():
            return
        # 4. 长按重击聚怪吸球吃满被动 + 挂减防，然后同步增益并切人
        if not self.cast_gather_and_shred():
            return
        if not self._can_continue():
            return
        self._set_timer(("team", "endow_buff"), self.BUFF_DURATION)
        self.combat.emit("role.endow_ready", source=self)
        self.combat.emit("metsa.rotation_done", source=self)
