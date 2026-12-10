from __future__ import annotations

from src.char.base_char import BaseChar


class Luruka(BaseChar):
    display_name = "璐璐卡"

    HALF_HEAVY_DURATION = 1.6
    FULL_HEAVY_DURATION = 3.2
    HEAVY_SETTLE = 0.25

    MAX_WISDOM_CASTS = 2
    WISDOM_CAST_SETTLE = 0.45
    PRE_HEAVY_ATTACKS = 1
    DEF_SHRED_TIMER_KEY = ("team", "luruka_def_shred")
    DEF_SHRED_DURATION = 24.0

    def _can_continue(self) -> bool:
        return self.state.active and self.is_current_char and not self.combat.should_yield_perform(self)

    def _mark_def_shred(self) -> None:
        if self.state.policy.track_timers:
            self.state.timers.set(self.DEF_SHRED_TIMER_KEY, self.DEF_SHRED_DURATION)

    def _has_def_shred_active(self) -> bool:
        return self.state.policy.track_timers and self.state.timers.is_active(self.DEF_SHRED_TIMER_KEY)

    def _has_burst_mark(self) -> bool:
        if not self.state.policy.collect_element_marks:
            return True
        marks = self.state.element_marks
        return marks.get("water", 0) > 0 or marks.get("ice", 0) > 0

    def _should_skip_heavy(self) -> bool:
        if not self._has_def_shred_active():
            return False
        r_ready = self.skill_ready("r")
        if not self._has_def_shred_active():
            return False
        return not r_ready or self._has_burst_mark()

    def cast_heavy_debuff(
        self,
        *,
        mode: str,
        pre_attacks: int | None = None,
        settle: float | None = None,
        skip_if_active: bool = False,
    ) -> bool:
        """显式指定重击档位（'half' 或 'full'）以挂上 21% 减防与水印记。"""
        if mode not in ("half", "full"):
            raise ValueError(f"Invalid luruka heavy mode: {mode!r}; expected 'half' or 'full'")
        if skip_if_active and self._should_skip_heavy():
            return True
        attacks = self.PRE_HEAVY_ATTACKS if pre_attacks is None else pre_attacks
        if attacks > 0 and not self.normal_attack(attacks):
            return False
        duration = self.HALF_HEAVY_DURATION if mode == "half" else self.FULL_HEAVY_DURATION
        wait = self.HEAVY_SETTLE if settle is None else settle
        if not self.hold_attack(duration, settle=wait):
            return False
        self._mark_def_shred()
        return True

    def cast_wisdom_spirits(
        self,
        *,
        max_casts: int | None = None,
        settle: float | None = None,
    ) -> bool:
        """连续释放最多两层充能的 E（浮流之源）召唤智慧之灵。"""
        casts = self.MAX_WISDOM_CASTS if max_casts is None else max_casts
        wait = self.WISDOM_CAST_SETTLE if settle is None else settle
        for _ in range(casts):
            if not self._can_continue():
                return False
            if not self.skill_ready("e"):
                break
            if not self.cast_skill_once("e", settle=wait).sent:
                break
        return self._can_continue()

    def do_perform(self) -> None:
        meta = getattr(self.combat, "meta", None) or {}
        heavy_mode = meta.get("luruka_heavy_mode")
        if heavy_mode is not None and heavy_mode not in ("half", "full"):
            raise ValueError(f"Invalid luruka_heavy_mode: {heavy_mode!r}; expected 'half', 'full', or None")
        skip_if_active = bool(meta.get("luruka_skip_active_shred", False))

        with self.combat.uninterruptible():
            self.cast_skill_once("q")
        if heavy_mode in ("half", "full"):
            with self.combat.uninterruptible():
                if not self.cast_heavy_debuff(mode=heavy_mode, skip_if_active=skip_if_active):
                    return
        with self.combat.uninterruptible():
            if not self.cast_wisdom_spirits():
                return
        if self._can_continue() and self.skill_ready("r"):
            with self.combat.uninterruptible():
                self.cast_skill("r")
