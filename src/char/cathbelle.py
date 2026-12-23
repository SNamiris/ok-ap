from __future__ import annotations

from typing import TYPE_CHECKING

from src.char.base_char import BaseChar, SwitchPriority

if TYPE_CHECKING:
    from src.combat.combat import Combat
    from src.combat.combat_state import SlotState


class Cathbelle(BaseChar):
    display_name = "姬瑟贝露"
    preempt_on_parry = True
    defer_opening = True

    HEAVY2_HOLD_TIME = 0.85
    HEAVY3_HOLD_TIME = 0.90
    HEAVY_SETTLE_TIME = 0.25
    Q_SETTLE_TIME = 0.35
    ULT_AXE_LAND_DELAY = 0.35
    PARRY_SETTLE_TIME = 0.08
    QTE_ENTRY_WINDOW = 2.0
    POISE_DURATION = 12.0
    MAX_FIELD_DURATION = 10.0

    def __init__(
        self,
        combat: Combat,
        index: int,
        char_name: str | None = None,
        confidence: float = 1.0,
    ) -> None:
        super().__init__(combat, index, char_name=char_name, confidence=confidence)
        self._last_qte_switch_time: float = -1.0
        self._poise_fallback_started_at: float = -1.0
        self._poise_fallback_combat_started_at: float = -1.0
        self._poise_fallback_slot: SlotState | None = None

    def _is_c1(self) -> bool:
        return bool((getattr(self.combat, "meta", None) or {}).get("cathbelle_c1", False))

    def _ult_axe_delay(self) -> float:
        raw = (getattr(self.combat, "meta", None) or {}).get("cathbelle_ult_axe_delay", self.ULT_AXE_LAND_DELAY)
        return max(0.0, float(raw))

    def _poise_timer_key(self) -> tuple[str, int, str]:
        return ("char", self.index, "cathbelle_poise")

    def _mark_poise(self) -> None:
        if self.state.policy.track_timers:
            self.state.timers.set(self._poise_timer_key(), self.POISE_DURATION)
            return
        self._poise_fallback_started_at = self.task.active_time()
        self._poise_fallback_combat_started_at = self.state.started_at
        self._poise_fallback_slot = self.combat.slot_state(self)

    def _has_poise_active(self) -> bool:
        if self.state.policy.track_timers:
            return self.state.timers.is_active(self._poise_timer_key())
        if (
            self._poise_fallback_started_at < 0
            or not self.state.active
            or self._poise_fallback_combat_started_at != self.state.started_at
            or not (0 <= self.index < len(self.state.slots))
            or self._poise_fallback_slot is not self.state.slots[self.index]
        ):
            return False
        return self.time_elapsed_accounting_for_freeze(self._poise_fallback_started_at) < self.POISE_DURATION

    def _turn_elapsed(self) -> float:
        start = self.last_switch_in_time if self.last_switch_in_time >= 0 else self.last_perform
        if start < 0:
            return 0.0
        return self.time_elapsed_accounting_for_freeze(start)

    def _can_continue(self) -> bool:
        return self.state.active and self.is_current_char and not self.combat.should_yield_perform(self)

    def _should_qte_heavy2(self) -> bool:
        switch_in = self.last_switch_in_time
        return (
            switch_in > self.state.started_at + 0.05
            and switch_in > self.last_perform_end
            and switch_in != self._last_qte_switch_time
            and self._turn_elapsed() <= self.QTE_ENTRY_WINDOW
        )

    def _consume_recent_parry_event(self) -> bool:
        events = self.state.events.drain()
        if not events:
            return False
        now = self.state.clock.now
        parried = False
        for event in events:
            if (
                event.name == "combat.flash_yellow"
                and (event.source_index is None or event.source_index == self.index)
                and now - event.timestamp <= 1.5
            ):
                parried = True
            elif event.name != "combat.flash_yellow":
                self.state.events.emit(event)
        return parried

    def _perform_hold_heavy(
        self,
        heavy_kind: int,
        *,
        duration: float | None = None,
        settle: float | None = None,
    ) -> bool:
        default_hold = self.HEAVY2_HOLD_TIME if heavy_kind == 2 else self.HEAVY3_HOLD_TIME
        hold_time = default_hold if duration is None else duration
        wait = self.HEAVY_SETTLE_TIME if settle is None else settle
        with self.combat.uninterruptible():
            if not self.hold_attack(hold_time, settle=wait):
                return False
        if heavy_kind == 2:
            self._mark_poise()
        return True

    def _perform_e_heavy(self) -> bool:
        if not self.skill_ready("e"):
            return self._can_continue()
        with self.combat.uninterruptible():
            if not self.cast_skill("e"):
                return self._can_continue()
        duration = self.HEAVY3_HOLD_TIME if self._is_c1() else None
        return self._perform_hold_heavy(2, duration=duration)

    def _perform_burst_heavy3(self) -> bool:
        if not self.skill_ready("r"):
            return self._can_continue()
        with self.combat.uninterruptible():
            if not self.cast_skill("r"):
                return self._can_continue()
            delay = self._ult_axe_delay()
            if delay > 0 and not self.wait_action(delay):
                return False
            return self.hold_attack(self.HEAVY3_HOLD_TIME, settle=self.HEAVY_SETTLE_TIME)

    def _perform_combo_heavy(self, *, hits: int, heavy_kind: int) -> bool:
        if hits > 0 and not self.normal_attack(hits):
            return False
        if not self._can_continue():
            return False
        return self._perform_hold_heavy(heavy_kind)

    def get_switch_priority(self, current_char: BaseChar | None = None) -> int:
        """先手队友完成铺场后切入打重击破韧；Boss 破防后若无其他爆发/猛攻位则继续输出。"""
        has_openers = any(ally is not self and not ally.defer_opening for ally in self.combat.rotation_chars)
        openers_acted = self.combat.allies_acted_since(
            self,
            self.last_perform_end,
            predicate=lambda ally: not ally.defer_opening,
        )
        if self.state.boss.broken:
            has_other_carry = any(ally is not self and ally.defer_opening for ally in self.combat.rotation_chars)
            if not has_other_carry and (not has_openers or openers_acted):
                return SwitchPriority.HIGH + 15
            return SwitchPriority.LOW
        if has_openers and not openers_acted:
            return SwitchPriority.LOW
        if self.combat.allies_acted_since(self, self.last_perform_end) or has_openers:
            return SwitchPriority.HIGH + 10
        return SwitchPriority.NORMAL

    def do_perform(self) -> None:
        parried = self._consume_recent_parry_event()
        if parried:
            if self.PARRY_SETTLE_TIME > 0 and not self.wait_action(self.PARRY_SETTLE_TIME):
                return
            if not self._perform_hold_heavy(3):
                return

        if self._should_qte_heavy2():
            self._last_qte_switch_time = self.last_switch_in_time
            if not self._perform_hold_heavy(2):
                return

        if self.skill_ready("q"):
            with self.combat.uninterruptible():
                self.cast_skill_once("q", settle=self.Q_SETTLE_TIME)
            if not self._can_continue():
                return

        if not self._perform_e_heavy():
            return

        if not self._has_poise_active() and not self._perform_combo_heavy(hits=2, heavy_kind=2):
            return

        if not self._perform_burst_heavy3():
            return

        if (
            not parried
            and self._turn_elapsed() < self.MAX_FIELD_DURATION
            and not self._perform_combo_heavy(hits=4, heavy_kind=3)
        ):
            return

        if self.skill_ready("e"):
            self._perform_e_heavy()
