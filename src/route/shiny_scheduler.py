"""Shiny hunting actions and continuous marker checks for recorded routes."""

import math
import time
from typing import NamedTuple

from src.combat import Combat, CombatTeamError
from src.config import config as app_config
from src.core.base_mixin.map_mixin import MapLockedError, MapUnavailableError, WaypointLockedError
from src.image.combat_hud import BOSS_BAR_WIDTH, battle_visible, boss_health_width
from src.image.kibo_hunt import ShinyBadge, draw_shiny_badges, has_kibo_target_lock, special_kibo_badges
from src.image.route_navigation import minimap_heading
from src.route.base_scheduler import RoutePause
from src.route.default_scheduler import DefaultScheduler, PointResult
from src.route.navigation import RouteInputReleaseError, RouteNavigationError, party_and_minimap_visible
from src.route.recovery import RouteRetriesExhausted

# Include the leading キ in the longer Japanese recall prompt.
KIBO_PROMPT_REGION = (0.86, 0.72, 0.97, 0.76)


class _ShinyObservation(NamedTuple):
    seen_at: float
    fingerprint: int
    badges: tuple[ShinyBadge, ...]


class ShinyRouteCombat(Combat):
    plan_interrupts = (*Combat.plan_interrupts, RouteInputReleaseError, RouteNavigationError, MapUnavailableError)
    REPOSITION_REASON = "route target still locked after 45 seconds without boss damage"
    _tracked_fight = None

    def detect_in_combat(self):
        # A neutral Kibo's lock star is visible before any attack reveals its HP.
        if has_kibo_target_lock(self.task.frame):
            self._record_battle_hud()
            return True
        return super().detect_in_combat()

    def on_combat_check(self):
        now = self.task.active_time()
        if self._tracked_fight != self.state.started_at:
            self._tracked_fight = self._last_progress = self.state.started_at
            self._next_bar_check = now
            self._lowest_health = self._previous_health = None
        # Long boss fights also show the lock star. Only renew the timeout
        # for a measurable drop, ignoring HUD fades, jitter and healing.
        if now >= self._next_bar_check:
            self._next_bar_check = now + 1
            width = boss_health_width(self.task.frame)
            if width is not None:
                # A single bright attack can obscure half the bar.
                previous = self._previous_health or width
                confirmed = max(width, previous)
                self._previous_health = width
                # A multi-bar boss refills the bar between phases. Require two
                # readings over half a bar higher. Only subsequent damage buys time.
                if self._lowest_health is None or min(width, previous) - self._lowest_health > BOSS_BAR_WIDTH / 2:
                    self._lowest_health = confirmed
                elif confirmed <= self._lowest_health - 3:
                    self._lowest_health = confirmed
                    self._last_progress = now
        if now - self._last_progress >= 45 and has_kibo_target_lock(self.task.frame):
            self.raise_not_in_combat(self.REPOSITION_REASON)
        return super().on_combat_check()


class ShinyScheduler(DefaultScheduler):
    inspection_interval = 0.18
    confirmation_window = 0.5
    jump_on_rejoin = True
    max_start_attempts = 3

    def __init__(self, task, route):
        super().__init__(task, route)
        self.combat = ShinyRouteCombat(task)
        self._start_attempts = 0
        self._subroute = None
        self._leg_failures = 0
        self._pending_shiny: _ShinyObservation | None = None

    def go_to_start(self, subroute: int = 0):
        self._pending_shiny = None
        if self._subroute != subroute:
            self._subroute = subroute
            self._leg_failures = 0
        self._start_attempts += 1
        super().go_to_start(subroute)
        self._start_attempts = 0

    def has_target_lock(self, frame):
        return has_kibo_target_lock(frame)

    def on_point(self, index, lap):
        return PointResult.REJOIN if self._clear_site() else PointResult.NEXT

    def _retry_route(self, exc, moving_segment, retried):
        if isinstance(exc, (MapLockedError, WaypointLockedError, CombatTeamError)) or not self.task._can_drive():
            return False
        if not self._start_attempts:
            # 重传成功不能抹掉同一子路线反复受阻或到点动作失败的次数。
            self._leg_failures += 1
        if max(self._start_attempts, self._leg_failures) >= self.max_start_attempts:
            raise RouteRetriesExhausted(f"Shiny route recovery exhausted: {exc}") from exc
        self.combat.reset_combat_state("restarting shiny route")
        # A failed capture can also break task.sleep(), which inspects frames.
        self.task.executor.sleep(0.2)
        if not self.task._can_drive():
            return False
        location = f" on segment {moving_segment + 1}" if moving_segment is not None else ""
        self.task.logger.warning(
            f"Restarting shiny route from the first segment after {type(exc).__name__}{location}: {exc}"
        )
        return True

    def before_input(self):
        if self.combat.state.active:
            self.task.next_frame()
        # A badge can first appear on the pre-attack frame. Recheck before sending the input.
        if self._pending_shiny is not None:
            for _ in self.task.loop(time_out=0.25, raise_if_time_out=False):
                if self._pending_shiny is None:
                    break

    def on_frame(self, frame):
        badges = tuple(special_kibo_badges(frame))
        if not badges:
            self._pending_shiny = None
            return

        # Cloud capture can return the same image in a fresh array. Never renew a stale vote.
        now = time.monotonic()
        fingerprint = hash(frame[::4, ::4, :3].tobytes())
        previous = self._pending_shiny
        if previous is not None and previous.fingerprint == fingerprint:
            return
        self._pending_shiny = _ShinyObservation(now, fingerprint, badges)
        if previous is None or now - previous.seen_at > self.confirmation_window:
            return

        # The minimap moves less than the field when the camera turns. Compare in 960x540 coordinates.
        confirmed = tuple(
            badge
            for badge in badges
            if any(
                badge.minimap == prior.minimap
                and math.dist(badge.right_ear(), prior.right_ear()) <= (8 if badge.minimap else 24)
                for prior in previous.badges
            )
        )
        if confirmed:
            self._pending_shiny = None
            # Apply UID masking before notification providers receive the screenshot.
            annotated = app_config["screenshot_processor"](draw_shiny_badges(frame, confirmed))
            raise RoutePause(
                self.task.tr("发现闪光奇波！已停止操作，请前往捕捉。"),
                frame,
                notification_frame=annotated,
            )

    def _target_visible(self, frame):
        return self.has_target_lock(frame) or battle_visible(frame)

    def _acquire_target(self):
        # Middle click toggles the lock. Check for a late lock or battle before sending it.
        frame = self.task.next_frame()
        if self._target_visible(frame):
            return True
        # The white character menu icon can blend into a bright sky mid-turn.
        # The minimap, party slots and explicit Mount prompt also establish the on-foot HUD.
        if not self.task._map_hud(frame) and not (
            party_and_minimap_visible(frame) and self.task._riding(frame) is False
        ):
            raise RouteNavigationError(self.task.tr("无法确认本途径点已清空。"))
        return self._target_visible(self.combat.acquire_target()) or self._target_visible(self.task.next_frame())

    def _search_view(self, frame):
        if not self._target_visible(frame) and not self._acquire_target():
            return False
        engaged = False
        for sidestep in ("a", "d", None):
            entered = self.combat.combat_once(raise_if_not_found=False)
            engaged = engaged or bool(entered)
            if (
                not entered
                or self.combat.last_result is None
                or self.combat.last_result.reason != ShinyRouteCombat.REPOSITION_REASON
            ):
                return engaged
            if not has_kibo_target_lock(self.task.next_frame()):
                return engaged
            if sidestep is None:
                raise RouteNavigationError(self.task.tr("无法确认本途径点已清空。"))
            # Melee attacks can keep lunging into the same rock below a flying Kibo.
            # Step clear of its face, then jump towards the still-locked target.
            self.task._pulse(("s", sidestep), 1.1)
            self.task._pulse(("w", "space"), 0.7)

    def _wait_for_field_after_combat(self):
        # An ultimate can start as the last enemy falls and hide the entire HUD.
        # Keep inspecting frames without turning or reacquiring during the cutscene.
        for frame in self.task.loop(time_out=6, raise_if_time_out=False):
            if self.task._map_hud(frame) or party_and_minimap_visible(frame):
                return frame
        raise RouteNavigationError(self.task.tr("无法确认本途径点已清空。"))

    def _kibo_prompt(self, frame):
        """True for 「唤回奇波」, False for 「召出奇波」, None when neither is visible."""
        words = self.task.ocr(*KIBO_PROMPT_REGION, frame=frame)
        labels = self.task.lang.map_ui
        for key, visible in (("kibo_recall", True), ("kibo_summon", False)):
            patterns = labels.matchers_for_all_locales(key)
            if any(
                (pattern in word.name if isinstance(pattern, str) else pattern.search(word.name))
                for word in words
                for pattern in patterns
            ):
                return visible
        return None

    def _recall_kibo(self):
        """Recall the follower and return the first view, preserving any combat frame."""
        timeout, check_interval = 4.0, 0.25
        down_time, settle_time = 0.06, 0.3
        deadline = self.task.active_time() + timeout
        next_check = next_press = 0.0
        for frame in self.task.loop(time_out=timeout, raise_if_time_out=False):
            if self._target_visible(frame):
                return frame
            now = self.task.active_time()
            if now < next_check:
                self.task.sleep(0.08)
                continue
            next_check = now + check_interval
            if self._kibo_prompt(frame) is not True:
                return frame
            # OCR can be slow. Leave time to observe the new prompt after every press.
            now = self.task.active_time()
            if now < next_press or deadline - now < down_time + settle_time + check_interval:
                continue
            if not self.task._can_drive():
                raise RouteNavigationError(self.task.tr("游戏窗口已失去焦点。"))
            self.task.send_key("z", down_time=down_time)
            # Throttle only OCR so a lock or a boss bar still interrupts the wait.
            next_check = self.task.active_time() + settle_time
            next_press = next_check + 1.5
        if next_press:
            self.task.logger.warning("The kibo recall prompt did not change after pressing Z")
        return self.task.next_frame()

    def _clear_site(self):
        if not self.task._set_mounted(False):
            raise RouteNavigationError(self.task.tr("未能确认骑乘状态。"))
        frame = self._recall_kibo()
        first_heading = heading = minimap_heading(frame, camera=True)
        # Live camera yaw is about 90 degrees per 1170 mouse counts at default sensitivity.
        gain = 90 / 1170
        engaged = False
        for side in range(4):
            fought = self._search_view(frame)
            engaged |= fought
            if fought:
                frame = self._wait_for_field_after_combat()
                # Handle a visible follow-up before turning, even on the last view.
                # Leave obstacle recovery to the initial search so a blocked follow-up cannot restart the route.
                has_follow_up = self.has_target_lock(frame) or battle_visible(frame)
                if has_follow_up and self.combat.combat_once(raise_if_not_found=False):
                    frame = self._wait_for_field_after_combat()
            if side == 3:
                break
            if fought:
                heading = minimap_heading(frame, camera=True)
            turn = 90
            if first_heading is not None and heading is not None:
                error = (first_heading + (side + 1) * 90 - heading + 180) % 360 - 180
                # A stationary terrain edge can be mistaken for the camera cone.
                if fought or 35 <= error <= 145:
                    turn = error
            dx = round(turn / gain)
            if dx and not self.task._route_turn(dx, 0):
                raise RouteNavigationError(self.task.tr("游戏窗口已失去焦点。"))
            self.task.sleep(0.08)
            frame = self._wait_for_field_after_combat() if engaged else self.task.next_frame()
            observed = minimap_heading(frame, camera=True)
            if heading is not None and observed is not None and abs(dx) >= 200:
                measured = ((observed - heading + 180) % 360 - 180) / dx
                if 0.03 <= measured <= 0.2:
                    gain = measured
            heading = observed
        return engaged
