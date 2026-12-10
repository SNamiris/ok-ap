from __future__ import annotations

import numpy as np

from src.char.base_char import BaseChar, SwitchPriority
from src.image.ruby_ammo import read_ruby_ammo


class Ruby(BaseChar):
    """红宝石默认调度器个人逻辑：按弹药 HUD 计数、火雷印记与首领破盾状态输出。"""

    display_name = "红宝石"
    defer_opening = True

    HEAVY_DOWN_TIME = 0.65
    MAGAZINE_FIRE_TIME = 4.0
    MAX_MAGAZINE_FIRE_TIME = 12.0
    AMMO_SAMPLE_INTERVAL = 0.25
    AMMO_READ_GRACE = 0.65
    FIRE_CLICK_INTERVAL = 0.2
    BURST_FIRE_TIME_PER_MARK = 5.0

    def get_switch_priority(self, current_char: BaseChar | None = None) -> int:
        if self.state.boss.broken:
            return SwitchPriority.HIGH + 10
        if self.combat.allies_acted_since(self, self.last_perform_end):
            return SwitchPriority.HIGH
        return SwitchPriority.LOW

    def _recognize_text(self, image: np.ndarray) -> tuple[str, float]:
        ocr_factory = getattr(self.task.executor, "ocr_lib", None)
        if not callable(ocr_factory):
            return ("", 0.0)
        try:
            ocr = ocr_factory()
            if ocr is None:
                return ("", 0.0)
            result = ocr.ocr(image, det=False, cls=False)
            if not result or not result[0]:
                return ("", 0.0)
            text, confidence = result[0][0]
            return (str(text), float(confidence))
        except Exception:
            return ("", 0.0)

    def _ammo_count(self, frame: np.ndarray) -> int | None:
        return read_ruby_ammo(frame, self._recognize_text)

    def _shoot_magazine(
        self,
        *,
        use_existing: bool = False,
        allow_heavy: bool = False,
        prioritize_burst: bool = False,
    ) -> bool:
        if use_existing:
            next_sample = self.task.active_time()
            observed_ammo: int | None = None
            for frame in self.action_frames(self.AMMO_READ_GRACE):
                now = self.task.active_time()
                if now < next_sample:
                    continue
                next_sample = now + self.AMMO_SAMPLE_INTERVAL
                ammo = self._ammo_count(frame)
                if ammo is None:
                    continue
                observed_ammo = ammo
                break
            else:
                if not self.wait_action():
                    return False

            if observed_ammo is None or observed_ammo > 0:
                if not self._fire_rounds(
                    self.MAGAZINE_FIRE_TIME,
                    stop_on_empty=True,
                    prioritize_burst=prioritize_burst,
                ):
                    return False
                # 现有弹打完或未读到弹量兜底射击后，仅在 E 能补弹时再开下一段。
                allow_heavy = False

        if allow_heavy and not self.state.element_marks["fire"] and not self.state.boss.broken:
            if not self.hold_attack(self.HEAVY_DOWN_TIME, settle=0.25):
                return False
            if not self.state.element_marks["fire"]:
                return self.normal_attack(3)
        if prioritize_burst and self.state.boss.broken and self.skill_ready("r"):
            return True
        if not self.state.element_marks["fire"] or not self.cast_skill_once("e").sent:
            return self.normal_attack(3) if allow_heavy else True
        return self._fire_rounds(
            self.MAGAZINE_FIRE_TIME,
            stop_on_empty=True,
            prioritize_burst=prioritize_burst,
        )

    def _fire_rounds(
        self,
        duration: float,
        *,
        stop_on_empty: bool = False,
        prioritize_burst: bool = False,
    ) -> bool:
        started = next_click = next_sample = last_decrease = self.task.active_time()
        previous_ammo: int | None = None
        timeout = self.MAX_MAGAZINE_FIRE_TIME if stop_on_empty else duration
        for frame in self.action_frames(timeout):
            if prioritize_burst and self.state.boss.broken and self.skill_ready("r", frame=frame):
                return True
            now = self.task.active_time()
            sampled = False
            if stop_on_empty:
                if now >= next_sample:
                    ammo = self._ammo_count(frame)
                    sampled = True
                    next_sample = now + self.AMMO_SAMPLE_INTERVAL
                    if ammo == 0 and (previous_ammo or now - started >= self.AMMO_READ_GRACE):
                        return True
                    if ammo is not None:
                        if ammo > 0 and (not previous_ammo or ammo < previous_ammo):
                            last_decrease = now
                        previous_ammo = ammo
                if now - last_decrease >= duration:
                    return True
                if previous_ammo == 0 and now - started < self.AMMO_READ_GRACE:
                    continue
            if now < next_click:
                continue
            if sampled and not self.wait_action():
                return False
            if self.task.click(down_time=self.ATTACK_DOWN_TIME) is False:
                return False
            next_click = self.task.active_time() + self.FIRE_CLICK_INTERVAL
        return self.wait_action()

    def _burst_fire_time(self) -> float | None:
        marks = self.state.element_marks
        mark_count = int(bool(marks["fire"])) + int(bool(marks["lightning"]))
        if (mark_count or self.state.boss.broken) and self.cast_skill_once("r", settle=0.45).sent:
            return self.BURST_FIRE_TIME_PER_MARK * mark_count
        return None

    def do_perform(self) -> None:
        if not self.wait_action():
            return
        broken_on_entry = self.state.boss.broken
        if not broken_on_entry:
            self.cast_skill_once("q")
            if not self._shoot_magazine(use_existing=True, allow_heavy=True, prioritize_burst=True):
                return
        burst_fire_time = self._burst_fire_time()
        if broken_on_entry:
            self.cast_skill_once("q")
        if burst_fire_time and (not self.wait_action(0.45) or not self._fire_rounds(burst_fire_time)):
            return
        if broken_on_entry or burst_fire_time is not None:
            self._shoot_magazine(use_existing=True)
