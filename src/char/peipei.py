from src.char.base_char import BaseChar, SwitchPriority
from src.combat.combat_events import InterruptKind


class Peipei(BaseChar):
    display_name = "佩佩"
    defer_opening = True
    HEAVY_DOWN_TIME = 0.70
    HEAVY_SETTLE = 0.25
    AA_HEAVY_CYCLES = 2

    def get_switch_priority(self, current_char: BaseChar | None = None) -> int:
        """破防窗口或队友铺垫结束后切入佩佩爆发。"""
        if self.state.boss.broken:
            return SwitchPriority.HIGH + 10
        if self.combat.allies_acted_since(self, self.last_perform_end):
            return SwitchPriority.HIGH
        return SwitchPriority.LOW

    def _perform_heavy(self) -> bool:
        with self.combat.uninterruptible(InterruptKind.PREEMPT):
            return self.hold_attack(self.HEAVY_DOWN_TIME, settle=self.HEAVY_SETTLE)

    def do_perform(self) -> None:
        self.cast_skill("q")
        e_cast = self.cast_skill("e")
        if not e_cast and self.skill_ready("r"):
            self.cast_skill("r")
        for _ in range(self.AA_HEAVY_CYCLES):
            if not self.normal_attack(2):
                return
            for _ in range(2):
                if not self._perform_heavy():
                    return
        if self.skill_ready("r"):
            self.cast_skill("r")
