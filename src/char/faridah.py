from __future__ import annotations

from typing import TYPE_CHECKING

from src.char.base_char import BaseChar, SwitchPriority

if TYPE_CHECKING:
    from src.combat.combat import Combat
    from src.combat.combat_state import SlotState


class Faridah(BaseChar):
    display_name = "法兰塔"
    preempt_on_parry = True
    defer_opening = True

    PURSUIT_RHYTHM_INTERVAL = 0.5
    PURSUIT_CHAIN_COUNT = 3
    QTE_FOLLOWUP_CHAINS = 2
    QTE_SETTLE_TIME = 0.25
    PARRY_SETTLE_TIME = 0.12
    Q_SETTLE_TIME = 0.35
    QTE_ENTRY_WINDOW = 2.0

    BURST_MARK_COST = 2
    WING_MAX_STACKS = 6
    WING_DURATION = 24.0
    BRAND_DURATION = 12.0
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
        self._wing_stacks: int = 0
        self._wing_fallback_started_at: float = -1.0
        self._wing_fallback_combat_started_at: float = -1.0
        self._wing_fallback_slot: SlotState | None = None

    def _pursuit_interval(self) -> float:
        raw = (getattr(self.combat, "meta", None) or {}).get(
            "faridah_pursuit_interval",
            self.PURSUIT_RHYTHM_INTERVAL,
        )
        return max(0.0, float(raw))

    def _usable_marks(self) -> int:
        if not self.state.policy.collect_element_marks:
            return self.BURST_MARK_COST
        marks = self.state.element_marks
        return int(marks.get("wind", 0)) + int(marks.get("lightning", 0))

    def _wing_timer_key(self) -> tuple[str, str]:
        return ("team", "faridah_wing_buff")

    def _brand_timer_key(self) -> tuple[str, str]:
        return ("team", "faridah_brand")

    def _has_wing_active(self) -> bool:
        if self.state.policy.track_timers:
            return self.state.timers.is_active(self._wing_timer_key())
        if (
            self._wing_fallback_started_at < 0
            or not self.state.active
            or self._wing_fallback_combat_started_at != self.state.started_at
            or not (0 <= self.index < len(self.state.slots))
            or self._wing_fallback_slot is not self.state.slots[self.index]
        ):
            return False
        return self.time_elapsed_accounting_for_freeze(self._wing_fallback_started_at) < self.WING_DURATION

    def _record_pursuit(self, count: int = 1) -> None:
        if count <= 0:
            return
        if not self._has_wing_active():
            self._wing_stacks = 0
        self._wing_stacks = min(self.WING_MAX_STACKS, self._wing_stacks + count)
        if self.state.policy.track_timers:
            self.state.timers.set(self._wing_timer_key(), self.WING_DURATION)
            return
        self._wing_fallback_started_at = self.task.active_time()
        self._wing_fallback_combat_started_at = self.state.started_at
        self._wing_fallback_slot = self.combat.slot_state(self)

    def _mark_brand(self) -> None:
        if self.state.policy.track_timers:
            self.state.timers.set(self._brand_timer_key(), self.BRAND_DURATION)

    def _turn_elapsed(self) -> float:
        start = self.last_switch_in_time if self.last_switch_in_time >= 0 else self.last_perform
        if start < 0:
            return 0.0
        return self.time_elapsed_accounting_for_freeze(start)

    def _can_continue(self) -> bool:
        return self.state.active and self.is_current_char and not self.combat.should_yield_perform(self)

    def _should_qte_pursuit(self) -> bool:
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
        now = self.state.clock.now if self.state.policy.track_timers else self.task.active_time()
        parried = False
        for event in events:
            if (
                event.name == "combat.flash_yellow"
                and (event.source_index is None or event.source_index == self.index)
                and 0.0 <= now - event.timestamp <= 1.5
            ):
                parried = True
            elif event.name != "combat.flash_yellow":
                self.state.events.emit(event)
        return parried

    def _should_reserve_marks_for_burst(self, *, pre_e_marks: int | None = None) -> bool:
        if not self.skill_ready("r"):
            return False
        if pre_e_marks is not None:
            return pre_e_marks < self.BURST_MARK_COST
        return not self.skill_ready("e") and self.BURST_MARK_COST <= self._usable_marks() < self.BURST_MARK_COST * 2

    def _perform_pursuit_chain(self, chains: int = PURSUIT_CHAIN_COUNT) -> bool:
        if chains <= 0:
            return True
        rhythm = self._pursuit_interval()
        for _ in range(chains):
            if not self._can_continue():
                return False
            if not self.normal_attack(1, interval=rhythm):
                return False
            self._record_pursuit(1)
        return True

    def _perform_e_pursuit(self, *, preserve_marks_for_burst: bool = True) -> bool:
        if not self.skill_ready("e"):
            return self._can_continue()
        pre_e_marks = self._usable_marks()
        with self.combat.uninterruptible():
            if not self.cast_skill("e"):
                return self._can_continue()
        self._mark_brand()
        if preserve_marks_for_burst and self._should_reserve_marks_for_burst(pre_e_marks=pre_e_marks):
            return self._can_continue()
        return self._perform_pursuit_chain(self.PURSUIT_CHAIN_COUNT)

    def _perform_burst(self) -> bool:
        if not self.skill_ready("r"):
            return self._can_continue()
        with self.combat.uninterruptible():
            self.cast_skill("r")
        return self._can_continue()

    def _perform_normal_pursuit(self, *, hits: int = 4, chains: int = PURSUIT_CHAIN_COUNT) -> bool:
        if hits > 0 and not self.normal_attack(hits):
            return False
        if not self._can_continue():
            return False
        return self._perform_pursuit_chain(chains)

    def get_switch_priority(self, current_char: BaseChar | None = None) -> int:
        """先手队友完成铺场后切入打追击破韧；Boss 破防后若无其他爆发/猛攻位则继续输出。"""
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
            if not self._perform_pursuit_chain(self.PURSUIT_CHAIN_COUNT):
                return

        if self._should_qte_pursuit():
            self._last_qte_switch_time = self.last_switch_in_time
            self._record_pursuit(1)
            if not self._should_reserve_marks_for_burst():
                if self.QTE_SETTLE_TIME > 0 and not self.wait_action(self.QTE_SETTLE_TIME):
                    return
                if not self._perform_pursuit_chain(self.QTE_FOLLOWUP_CHAINS):
                    return

        if self.skill_ready("q"):
            with self.combat.uninterruptible():
                self.cast_skill_once("q", settle=self.Q_SETTLE_TIME)
            if not self._can_continue():
                return

        if self.skill_ready("r") and self._usable_marks() >= self.BURST_MARK_COST and not self._perform_burst():
            return

        if not self._perform_e_pursuit(preserve_marks_for_burst=True):
            return

        if self.skill_ready("r") and not self._perform_burst():
            return

        if (
            not parried
            and self._turn_elapsed() < self.MAX_FIELD_DURATION
            and not self._perform_normal_pursuit(hits=4, chains=self.PURSUIT_CHAIN_COUNT)
        ):
            return

        if self.skill_ready("e") and self._turn_elapsed() < self.MAX_FIELD_DURATION:
            self._perform_e_pursuit(preserve_marks_for_burst=False)
