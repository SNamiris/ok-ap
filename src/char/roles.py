from __future__ import annotations

from enum import Enum

from src.char.base_char import BaseChar, SwitchPriority


class PerformResult(Enum):
    COMPLETE = "complete"
    RETRY = "retry"


class _RoleChar(BaseChar):
    """通用职业派生基类。以下划线命名，避免被 CharFactory 注册为可选角色。"""

    BUFF_DURATION: float
    _role_result: PerformResult | None = None

    def perform(self) -> None:
        self.combat.record_perform(self)
        self._role_result = None
        self.do_perform()
        if self._role_result is not PerformResult.RETRY and self._can_continue():
            self.combat.slot_state(self).last_perform_end = self.task.active_time()
        self.logger.debug(f"perform finished char={self.name} index={self.index}")

    def do_perform(self) -> None:
        self._role_result = self._perform_role()

    def _perform_role(self) -> PerformResult | None:
        super().do_perform()
        return None

    def _can_continue(self) -> bool:
        return self.state.active and self.is_current_char and not self.combat.should_yield_perform(self)

    def should_defer_skill_turn(self) -> bool:
        return self.combat.skill_cooldown_blocks_turn(self)

    def _cast_skills(self, *keys: str, buff: str | None = None) -> None:
        for key in keys:
            if not self._can_continue():
                return
            with self.combat.uninterruptible():
                if self.cast_skill(key) and buff is not None and self.state.policy.track_timers:
                    self.state.timers.set(("team", buff), self.BUFF_DURATION)

    def _combo_attacks(self, count: int, heavy_time: float = 0.0, *, settle: float = 0.25) -> bool:
        if count > 0 and not self.normal_attack(count):
            return False
        if heavy_time > 0:
            with self.combat.uninterruptible():
                return self.hold_attack(heavy_time, settle=settle)
        return True

    def _has_openers(self) -> bool:
        return any(ally is not self and not ally.defer_opening for ally in self.combat.rotation_chars)

    def _openers_acted(self) -> bool:
        return self.combat.allies_acted_since(
            self,
            self.last_perform_end,
            predicate=lambda ally: not ally.defer_opening,
        )


class RoleEndow(_RoleChar):
    """赋予（治疗/护盾/减防/增益，离场触发星携技）：先手开盾加攻，普攻重击后离场。"""

    display_name = "赋予"
    ATTACK_COUNT = 4
    HEAVY_DOWN_TIME = 0.6
    BUFF_DURATION = 12.0

    def _perform_role(self) -> PerformResult | None:
        self._cast_skills("r", "e", "q", buff="endow_buff")
        if not self._combo_attacks(self.ATTACK_COUNT, self.HEAVY_DOWN_TIME):
            return PerformResult.RETRY
        if not self._can_continue():
            return PerformResult.RETRY
        self.combat.emit("role.endow_ready", source=self)
        return PerformResult.COMPLETE


class RoleAmplify(_RoleChar):
    """增幅（叠印记/全队增伤，离场触发星携技）：衔接普攻蓄力产印记，开大后离场留增益。"""

    display_name = "增幅"
    ATTACK_COUNT = 4
    HEAVY_DOWN_TIME = 0.85
    BUFF_DURATION = 10.0

    def get_switch_priority(self, current_char: BaseChar | None = None) -> int:
        # 若队里有其他先手辅助（如赋予），优先让其先开团队增益再上场叠印记。
        other_openers_acted = self.combat.allies_acted_since(
            self,
            self.last_perform_end,
            predicate=lambda ally: not ally.defer_opening and not isinstance(ally, RoleAmplify),
        )
        return SwitchPriority.NORMAL if other_openers_acted else SwitchPriority.NORMAL - 10

    def _perform_role(self) -> PerformResult | None:
        self._cast_skills("e", "q", buff="amplify_buff")
        if not self._combo_attacks(self.ATTACK_COUNT, self.HEAVY_DOWN_TIME):
            return PerformResult.RETRY
        self._cast_skills("r", buff="amplify_buff")
        if not self._can_continue():
            return PerformResult.RETRY
        self.combat.emit("role.amplify_ready", source=self)
        return PerformResult.COMPLETE


class RoleBreak(_RoleChar):
    """破坏（削韧破盾与「趁胜追击」易伤，入场触发星携技）：Boss 未破盾时优先上场。"""

    display_name = "破坏"
    defer_opening = True
    ATTACK_COUNT = 3
    HEAVY_DOWN_TIME = 0.8

    def get_switch_priority(self, current_char: BaseChar | None = None) -> int:
        if self.state.boss.broken:
            return SwitchPriority.LOW
        if self._has_openers() and not self._openers_acted():
            return SwitchPriority.LOW
        if self.combat.allies_acted_since(self, self.last_perform_end) or self._has_openers():
            return SwitchPriority.HIGH + 10
        return SwitchPriority.NORMAL

    def _perform_role(self) -> PerformResult:
        self._cast_skills("e", "q")
        if not self._combo_attacks(self.ATTACK_COUNT, self.HEAVY_DOWN_TIME):
            return PerformResult.RETRY
        self._cast_skills("r")
        if not self._can_continue():
            return PerformResult.RETRY
        self.combat.emit("role.break_done", source=self)
        return PerformResult.COMPLETE


class RoleBurst(_RoleChar):
    """爆发（短窗口倾泻伤害/消耗印记，入场触发星携技）：破盾期或全队铺垫后入场爆发。"""

    display_name = "爆发"
    defer_opening = True
    PRE_HEAVY_ATTACKS = 4
    HEAVY_DOWN_TIME = 0.75
    POST_HEAVY_ATTACKS = 4

    def get_switch_priority(self, current_char: BaseChar | None = None) -> int:
        if (
            self.state.boss.broken
            and (not self._has_openers() or self._openers_acted())
            and (
                self.last_perform_end < 0
                or self.combat.time_elapsed_accounting_for_freeze(self.last_perform_end) >= 4.0
            )
        ):
            return SwitchPriority.HIGH + 20
        if self.combat.allies_acted_since(self, self.last_perform_end):
            return SwitchPriority.HIGH
        return SwitchPriority.LOW

    def _perform_role(self) -> None:
        self._cast_skills("q", "r", "e")
        if not self._combo_attacks(self.PRE_HEAVY_ATTACKS, self.HEAVY_DOWN_TIME):
            return
        if not self._can_continue():
            return
        if not self.normal_attack(self.POST_HEAVY_ATTACKS) or not self.state.active or not self.is_current_char:
            return
        self.combat.emit("role.dps_done", source=self)


class RoleAssault(_RoleChar):
    """猛攻（主力驻场持续输出，入场触发星携技）：使用 CombatTimers 驱动驻场输出循环。"""

    display_name = "猛攻"
    defer_opening = True
    FIELD_DURATION = 8.0
    ATTACK_STEP_INTERVAL = 0.18
    HEAVY_CYCLE_INTERVAL = 1.8
    HEAVY_DOWN_TIME = 0.65
    SKILL_CHECK_INTERVAL = 1.5

    def get_switch_priority(self, current_char: BaseChar | None = None) -> int:
        if self.combat.allies_acted_since(self, self.last_perform_end):
            return SwitchPriority.HIGH
        return SwitchPriority.LOW

    def _perform_role(self) -> None:
        with self.combat.uninterruptible():
            self.cast_rotation()
        if not self.state.policy.track_timers:
            return
        attack_key = ("action", self.index, "attack_cd")
        heavy_key = ("action", self.index, "heavy_cd")
        skill_keys = {key: ("action", self.index, f"skill_cd_{key}") for key in ("r", "e")}
        self.state.timers.cancel(attack_key)
        self.state.timers.set(heavy_key, 1.0)
        for key in skill_keys.values():
            self.state.timers.set(key, self.SKILL_CHECK_INTERVAL)

        for frame in self.action_frames(self.FIELD_DURATION):
            if not self._can_continue():
                return
            casted = False
            for key, timer_key in skill_keys.items():
                if not self.state.timers.is_active(timer_key) and self.skill_ready(key, frame=frame):
                    with self.combat.uninterruptible():
                        self.cast_skill(key)
                    self.state.timers.set(timer_key, self.SKILL_CHECK_INTERVAL)
                    casted = True
                    break
            if casted or self.state.timers.is_active(attack_key):
                continue
            if not self.state.timers.is_active(heavy_key):
                with self.combat.uninterruptible():
                    ok = self.hold_attack(self.HEAVY_DOWN_TIME)
                if not ok:
                    return
                self.state.timers.set(heavy_key, self.HEAVY_CYCLE_INTERVAL)
            elif not self.normal_attack(interval=0):
                return
            self.state.timers.set(attack_key, self.ATTACK_STEP_INTERVAL)
        if self.state.active and self.is_current_char and self.state.pending_preempt is None:
            self.combat.emit("role.dps_done", source=self)
