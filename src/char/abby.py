from __future__ import annotations

from typing import TYPE_CHECKING

from src.char.base_char import BaseChar, SwitchPriority

if TYPE_CHECKING:
    from src.combat.combat import Combat
    from src.combat.combat_state import SlotState


class Abby(BaseChar):
    display_name = "阿比"
    preempt_on_parry = True
    defer_opening = True

    GATHER_HEAVY_HOLD_TIME = 0.85
    SPECIAL_HEAVY3_HOLD_TIME = 0.85
    CHARGE3_HEAVY_HOLD_TIME = 1.35
    HEAVY_SETTLE_TIME = 0.25
    Q_SETTLE_TIME = 0.35
    PARRY_SETTLE_TIME = 0.08
    QTE_ENTRY_WINDOW = 2.0
    DEFAULT_COMBO_HITS = 3
    DRAGON_BREATH_DURATION = 24.0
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
        self._dragon_breath_fallback_started_at: float = -1.0
        self._dragon_breath_fallback_combat_started_at: float = -1.0
        self._dragon_breath_fallback_slot: SlotState | None = None
        self._pursuit_stacks: int = 0

    def _hold_duration(self, meta_key: str, default: float) -> float:
        raw = (getattr(self.combat, "meta", None) or {}).get(meta_key, default)
        return max(0.0, float(raw))

    def _combo_hits(self) -> int:
        raw = (getattr(self.combat, "meta", None) or {}).get("abby_combo_hits", self.DEFAULT_COMBO_HITS)
        hits = int(raw)
        if hits not in (3, 4):
            raise ValueError(f"Invalid abby_combo_hits: {raw!r}; expected 3 or 4")
        return hits

    def _usable_marks(self) -> int:
        if not self.state.policy.collect_element_marks:
            return 2
        marks = self.state.element_marks
        return int(marks.get("water", 0)) + int(marks.get("wood", 0))

    def _dragon_breath_timer_key(self) -> tuple[str, str]:
        return ("team", "abby_dragon_breath")

    def _mark_dragon_breath(self) -> None:
        if self.state.policy.track_timers:
            self.state.timers.set(self._dragon_breath_timer_key(), self.DRAGON_BREATH_DURATION)
            return
        self._dragon_breath_fallback_started_at = self.task.active_time()
        self._dragon_breath_fallback_combat_started_at = self.state.started_at
        self._dragon_breath_fallback_slot = self.combat.slot_state(self)

    def _has_dragon_breath_active(self) -> bool:
        if self.state.policy.track_timers:
            return self.state.timers.is_active(self._dragon_breath_timer_key())
        if (
            self._dragon_breath_fallback_started_at < 0
            or not self.state.active
            or self._dragon_breath_fallback_combat_started_at != self.state.started_at
            or not (0 <= self.index < len(self.state.slots))
            or self._dragon_breath_fallback_slot is not self.state.slots[self.index]
        ):
            return False
        return (
            self.time_elapsed_accounting_for_freeze(self._dragon_breath_fallback_started_at)
            < self.DRAGON_BREATH_DURATION
        )

    def _switch_in_elapsed(self) -> float:
        if self.last_switch_in_time < 0:
            return 0.0
        return self.time_elapsed_accounting_for_freeze(self.last_switch_in_time)

    def _turn_elapsed(self) -> float:
        if self.last_switch_in_time < 0 or self.last_perform_end >= self.last_switch_in_time:
            start = self.last_perform
        else:
            start = self.last_switch_in_time
        if start < 0:
            return 0.0
        return self.time_elapsed_accounting_for_freeze(start)

    def _can_continue(self) -> bool:
        return self.state.active and self.is_current_char and not self.combat.should_yield_perform(self)

    def _should_qte_heavy3(self) -> bool:
        switch_in = self.last_switch_in_time
        return (
            switch_in > self.state.started_at + 0.05
            and switch_in > self.last_perform_end
            and switch_in != self._last_qte_switch_time
            and self._switch_in_elapsed() <= self.QTE_ENTRY_WINDOW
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
                and 0.0 <= now - event.timestamp <= 1.5
            ):
                parried = True
            elif event.name != "combat.flash_yellow":
                self.state.events.emit(event)
        return parried

    def _perform_hold_heavy(
        self,
        heavy_kind: str,
        *,
        duration: float | None = None,
        settle: float | None = None,
    ) -> bool:
        if heavy_kind == "gather":
            default_hold = self._hold_duration("abby_gather_hold", self.GATHER_HEAVY_HOLD_TIME)
        elif heavy_kind == "special_heavy3":
            default_hold = self._hold_duration("abby_special_heavy3_hold", self.SPECIAL_HEAVY3_HOLD_TIME)
        elif heavy_kind == "charge3":
            default_hold = self._hold_duration("abby_charge3_hold", self.CHARGE3_HEAVY_HOLD_TIME)
        else:
            raise ValueError(f"Invalid abby heavy_kind: {heavy_kind!r}")
        hold_time = default_hold if duration is None else duration
        wait = self.HEAVY_SETTLE_TIME if settle is None else settle
        with self.combat.uninterruptible():
            if not self.hold_attack(hold_time, settle=wait):
                return False
        self._mark_dragon_breath()
        if heavy_kind in ("special_heavy3", "charge3"):
            self._pursuit_stacks += 1
        return True

    def _perform_e_gather_heavy(self) -> bool:
        if not self.skill_ready("e"):
            return self._can_continue()
        with self.combat.uninterruptible():
            if not self.cast_skill("e"):
                return self._can_continue()
        return self._perform_hold_heavy("gather")

    def _perform_burst(self) -> bool:
        if not self.skill_ready("r"):
            return self._can_continue()
        with self.combat.uninterruptible():
            if not self.cast_skill("r"):
                return self._can_continue()
        self._pursuit_stacks += 1
        return self._can_continue()

    def _perform_combo_heavy(self, *, hits: int, heavy_kind: str) -> bool:
        if hits > 0 and not self.normal_attack(hits):
            return False
        if not self._can_continue():
            return False
        return self._perform_hold_heavy(heavy_kind)

    def should_stay_on_field(self) -> bool:
        """Boss 破防且无其他主输出、先手队友均已完成铺场时，行动后继续留场输出。"""
        if not self.state.boss.broken:
            return False
        has_other_carry = any(ally is not self and ally.defer_opening for ally in self.combat.rotation_chars)
        if has_other_carry:
            return False
        return all(
            ally.last_perform_end >= 0
            for ally in self.combat.rotation_chars
            if ally is not self and not ally.defer_opening
        )

    def get_switch_priority(self, current_char: BaseChar | None = None) -> int:
        """先手队友完成铺场后切入破架势；Boss 破防后若无其他爆发/猛攻位则继续输出。"""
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
            if not self._perform_hold_heavy("special_heavy3"):
                return

        if self._should_qte_heavy3():
            self._last_qte_switch_time = self.last_switch_in_time
            if not self._perform_hold_heavy("special_heavy3"):
                return

        if self.skill_ready("q"):
            with self.combat.uninterruptible():
                self.cast_skill_once("q", settle=self.Q_SETTLE_TIME)
            if not self._can_continue():
                return

        if (
            self.skill_ready("r")
            and self._usable_marks() > 0
            and self._has_dragon_breath_active()
            and not self._perform_burst()
        ):
            return

        if not self._perform_e_gather_heavy():
            return

        if self.skill_ready("r") and not self._perform_burst():
            return

        if (
            not self._has_dragon_breath_active()
            and self._turn_elapsed() < self.MAX_FIELD_DURATION
            and not self._perform_combo_heavy(hits=2, heavy_kind="gather")
        ):
            return

        if (
            not parried
            and self._turn_elapsed() < self.MAX_FIELD_DURATION
            and not self._perform_combo_heavy(hits=self._combo_hits(), heavy_kind="charge3")
        ):
            return

        if self.skill_ready("e") and self._turn_elapsed() < self.MAX_FIELD_DURATION:
            self._perform_e_gather_heavy()
