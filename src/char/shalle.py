from __future__ import annotations

from src.char.base_char import BaseChar, SwitchPriority
from src.combat.combat_events import InterruptKind


class Shalle(BaseChar):
    """夏儿默认调度器个人轴：围绕玄光(E)与大招(R)窗口及水/光印记打强化投枪。"""

    display_name = "夏儿"
    defer_opening = True

    SPEAR_HOLD_DURATION = 0.85
    SPEAR_SETTLE = 0.25
    FOLLOWUP_ATTACKS = 2
    POST_SKILL_DELAY = 0.35
    POST_BURST_DELAY = 0.45

    def get_switch_priority(self, current_char: BaseChar | None = None) -> int:
        if self.state.boss.broken:
            return SwitchPriority.HIGH + 10
        if self.combat.allies_acted_since(self, self.last_perform_end):
            return SwitchPriority.HIGH
        return SwitchPriority.LOW

    def _water_light_marks(self) -> int:
        marks = self.state.element_marks
        return int(marks["water"]) + int(marks["light"])

    def _throw_spear(self) -> bool:
        # 仅屏蔽普通切人抢占，保留闪光防御抢占，防止投枪蓄力被意外切人打断。
        with self.combat.uninterruptible(InterruptKind.PREEMPT):
            return self.hold_attack(self.SPEAR_HOLD_DURATION, settle=self.SPEAR_SETTLE)

    def do_perform(self) -> None:
        if not self.wait_action():
            return
        self.cast_skill_once("q")
        e_cast = self.cast_skill_once("e", settle=self.POST_SKILL_DELAY).sent
        if self._water_light_marks() < 2 and not self.normal_attack(self.FOLLOWUP_ATTACKS):
            return
        if not self._throw_spear():
            return
        if self.skill_ready("r") and self.cast_skill("r"):
            if not self.wait_action(self.POST_BURST_DELAY):
                return
            self._throw_spear()
            return
        if e_cast and self._water_light_marks() >= 2 and self.normal_attack(self.FOLLOWUP_ATTACKS):
            self._throw_spear()
