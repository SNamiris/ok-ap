"""Teach and repeat measured movement, including camera-pitched flight and dismounts."""

import math
import random
import time
from bisect import bisect_right
from collections import deque
from dataclasses import replace
from functools import partial
from itertools import accumulate, groupby, pairwise
from threading import Event, Lock, Thread, Timer
from typing import TYPE_CHECKING

import numpy as np
import win32api
import win32gui
from ok import TaskDisabledException
from ok.task.exceptions import CaptureBusyException, FinishedException

from src.core.game_window import capture_manual_frame, local_capture_hwnd
from src.data.feature_list import FeatureList
from src.data.game_map import map_catalog
from src.image.combat_hud import battle_visible, on_foot_attack_visible
from src.image.route_navigation import MinimapLocator, Scenery, encode_scene, minimap_heading, scene_image
from src.image.route_navigation import party_and_minimap_visible as party_and_minimap_visible
from src.interaction.child_session import child_session_window_id, is_child_session_window
from src.interaction.game_interaction import GameInteraction
from src.interaction.key import InputReleaseError
from src.interaction.key_mapping import key_mapping
from src.interaction.mouse import InputFocusError, require_foreground
from src.route.store import POINT_RADIUS, Route, RoutePose

if TYPE_CHECKING:
    from src.core.base_game_task import BaseGameTask
    from src.route.base_scheduler import BaseScheduler
    from src.route.task import RecordingControl

    class _RouteNavigationBase(BaseGameTask):
        _control: RecordingControl | None
        scheduler: BaseScheduler | None

        def _inspect_frame(self, frame: np.ndarray | None) -> None: ...
        def has_target_lock(self, frame: np.ndarray | None) -> bool: ...
else:
    _RouteNavigationBase = object


class RouteNavigationError(RuntimeError):
    pass


class RouteFocusError(RouteNavigationError):
    """Passive movement was refused. Only the host can decide whether to resume."""


class RouteInputReleaseError(RuntimeError):
    """The route stopped without confirming that all movement keys were released."""

    def __init__(self, message, *, pending=(), interaction=None):
        super().__init__(message)
        self.pending = set(pending)
        self.interaction = interaction

    def retry_release(self, interaction):
        if self.interaction is not None and interaction is not self.interaction:
            raise self
        _release_keys(interaction, self.pending, self.pending.copy(), raise_on_error=False)
        return not self.pending


ROUTE_FOCUS_ERRORS = (InputFocusError, RouteFocusError)
ROUTE_INPUT_ERRORS = (*ROUTE_FOCUS_ERRORS, InputReleaseError, RouteInputReleaseError)


class RoutePathBlocked(RouteNavigationError):
    """The minimap is readable, but movement cannot advance along the route."""

    def __init__(self, message, *, next_index=None):
        super().__init__(message)
        self.next_index = next_index


def _turn(x, z):
    return math.degrees(math.atan2(x, z))


def _angle(value):
    return (value + 180) % 360 - 180


DIRECTIONS = (("w",), ("w", "d"), ("d",), ("s", "d"), ("s",), ("s", "a"), ("a",), ("w", "a"))
GROUND_JUMP_PRESS_SECONDS = 0.15
GROUND_SPRINT_TARGET_DISTANCE = 3.0
GROUND_SPRINT_FORWARD_SECONDS = 0.020
GROUND_SPRINT_INTERVAL_SECONDS = (0.45, 0.55)
GROUND_SPRINT_PRESS_SECONDS = 0.08

# Median interval between HUD observations in an untimed V3 flight recording.
UNTIMED_LIFT_SECONDS = 0.25


def _release_keys(interaction, held, keys, *, raise_on_error=True):
    first_error = None
    for key in keys:
        try:
            if interaction.send_key_up(key) is False:
                raise RouteInputReleaseError(f"未能确认路线按键 {key} 已松开")
        except Exception as exc:
            if first_error is None:
                first_error = exc
        else:
            held.remove(key)
    if first_error is not None and raise_on_error:
        if isinstance(first_error, (TaskDisabledException, FinishedException, *ROUTE_INPUT_ERRORS)):
            raise first_error
        # A transient failure is still a release error, even if __exit__ can
        # finish releasing the remaining keys before the scheduler sees it.
        raise RouteInputReleaseError(f"未能确认路线按键 {', '.join(sorted(held))} 已松开") from first_error
    return first_error


def _finish_releasing_keys(interaction, held):
    for attempt in range(2):
        error = _release_keys(interaction, held, reversed(list(held)), raise_on_error=False)
        if not held:
            return
        if attempt == 0:
            time.sleep(0.15)
    raise RouteInputReleaseError(
        f"未能确认路线按键 {', '.join(sorted(held))} 已松开", pending=held, interaction=interaction
    ) from error


def _drive_control_state(task) -> tuple[bool, bool]:
    """Check cancellation and pause without blocking the key-release watchdog."""
    executor = task.executor
    job = getattr(executor, "current_job", None)
    control = getattr(task, "_control", None)
    exit_event = getattr(executor, "exit_event", None)
    owner = getattr(task, "preset_owner", None) or task
    current = getattr(executor, "current_task", None) is owner
    exclusive = getattr(executor, "exclusive_owner", None)
    cancelled = (
        (exit_event is not None and exit_event.is_set() is True)
        or (control is not None and control.cancel.is_set() is True)
        or getattr(job, "cancel_requested", False) is True
        or (current and getattr(owner, "enabled", True) is False)
        or (current and exclusive is not None and getattr(job, "owner", None) != exclusive)
    )
    paused = getattr(job, "ignore_pause", False) is not True and (
        getattr(executor, "paused", False) is True
        or getattr(task, "paused", False) is True
        or getattr(owner, "paused", False) is True
    )
    return cancelled, paused


class RouteKeys:
    """Keep common keys down between fixes. Only the executor can start movement."""

    def __init__(self, interaction, can_move, *, on_blocked=None):
        self.interaction = interaction
        self.hold_route_key = getattr(interaction, "hold_route_key", None)
        self.can_move = can_move
        self.on_blocked = on_blocked
        self.held = set()
        self._sprint_ready_at = 0.0
        self.lock = Lock()
        self.closed = Event()
        self.until = 0
        self.thread = Thread(target=self._watch, name="RouteInput", daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def set(self, *keys, max_hold=0.65):
        with self.lock:
            self.until = time.monotonic() + min(0.65, max_hold)
            wanted = set(keys) if self.can_move() else set()
            _release_keys(self.interaction, self.held, self.held - wanted)
            if not keys or (wanted and all(self._hold(key) for key in keys)):
                return
            # A diagonal move is a single gesture. Never leave half of it pressed.
            _release_keys(self.interaction, self.held, self.held.copy())
        self._blocked(refused=bool(wanted))

    def _blocked(self, *, refused):
        # Pause handling may block, so it must run outside the watchdog's lock.
        if self.on_blocked is not None:
            self.on_blocked(refused=refused)
        elif isinstance(self.interaction, GameInteraction):
            require_foreground(getattr(self.interaction.hwnd_window, "hwnd", None))
            if refused:
                raise RouteFocusError("Route key press refused")

    def _hold(self, key):
        if self.hold_route_key is not None:
            accepted = self.hold_route_key(key, self.until, can_move=self.can_move)
        elif key not in self.held:
            accepted = self.interaction.send_key_down(key, activate=False)
        else:
            return True
        if accepted is False:
            return False
        # Start after W is accepted. Renewing a held cloud key is not a new press.
        if key == "w" and key not in self.held:
            self._sprint_ready_at = time.monotonic() + GROUND_SPRINT_FORWARD_SECONDS
        self.held.add(key)
        return True

    def tap(self, key, *, while_held, down_time=0.02):
        """Briefly press a key alongside a held movement key."""
        with self.lock:
            if key in self.held or while_held not in self.held:
                return False
            if key == "lshift" and while_held == "w" and time.monotonic() < self._sprint_ready_at:
                return False
            allowed = self.can_move()
            if allowed and self._hold(while_held):
                if time.monotonic() + down_time > self.until:
                    return False
                if self._hold(key):
                    try:
                        time.sleep(down_time)
                    finally:
                        _release_keys(self.interaction, self.held, (key,))
                    return True
            _release_keys(self.interaction, self.held, self.held.copy())
        self._blocked(refused=allowed)
        return False

    def _watch(self):
        # A paused task or a blocked capture cannot reach its next frame/finally.
        while not self.closed.wait(0.045):
            with self.lock:
                if self.held and (time.monotonic() >= self.until or not self.can_move()):
                    _release_keys(self.interaction, self.held, self.held.copy(), raise_on_error=False)

    def __exit__(self, exc_type, exc, traceback):
        self.closed.set()
        self.thread.join()
        with self.lock:
            try:
                _finish_releasing_keys(self.interaction, self.held)
            except RouteInputReleaseError as release:
                if not isinstance(exc, RouteInputReleaseError):
                    raise
                # keys.set() in a finally block may already be wrapping a shiny
                # alert or stop. Keep its context visible to the queue host.
                exc.pending.update(release.pending)
                exc.interaction = self.interaction


class RecordedLine:
    """Follow edges in order, including at crossings and out-and-back turns."""

    def __init__(self, poses):
        self.poses = poses
        self.xy = np.asarray([p.xz for p in poses])
        self.lengths = [0.0, *accumulate(math.dist(a.xz, b.xz) for a, b in pairwise(poses))]
        self.edge = 0
        self.progress = 0.0

    def sample(self, distance):
        edge = min(len(self.poses) - 2, bisect_right(self.lengths, distance) - 1)
        length = self.lengths[edge + 1] - self.lengths[edge]
        t = min(1.0, max(0.0, (distance - self.lengths[edge]) / length)) if length else 1.0
        return edge, t

    def join_after_mount_change(self, position):
        # The T animation keeps moving while its HUD state is being confirmed. Resume
        # on the short stretch actually crossed, up to the next jump or sharp turn.
        self._join_ahead(position, self.lengths[self.edge] + 12, 1.8)

    def _join_ahead(self, position, end, tolerance):
        first = self.edge
        first_axis = self.xy[first + 1] - self.xy[first]
        for i in range(first, len(self.xy) - 1):
            if self.lengths[i] >= end or self.poses[i].jump:
                break
            a, b = self.xy[i : i + 2]
            axis = b - a
            length = self.lengths[i + 1] - self.lengths[i]
            if not length:
                continue
            if i > first:
                prior = a - self.xy[i - 1]
                if prior @ axis < 0.7 * np.linalg.norm(prior) * length or first_axis @ axis < 0:
                    break
            along = np.clip((position - a) @ axis / length, 0, min(length, end - self.lengths[i]))
            separation = math.dist(position, a + along / length * axis)
            progress = self.lengths[i] + along
            if separation < tolerance and progress >= self.progress:
                self.edge, self.progress, tolerance = i, progress, separation

    def steer(self, position, lookahead):
        while True:
            i = self.edge
            a, b = self.xy[i : i + 2]
            axis = b - a
            length = self.lengths[i + 1] - self.lengths[i]
            along = (position - a) @ axis / length if length else 0.0
            near = math.dist(b, position)
            if i < len(self.poses) - 2:
                if near <= 1.15 or (along >= length and near <= 3.2):
                    self.edge = i + 1
                    self.progress = self.lengths[i + 1]
                    continue
                if self.poses[i].flying and along >= length and near <= lookahead + 3.2:
                    # Inertia can cross several dense fixes in one bend. Rejoin only
                    # the continuous forward stretch that a flight could have crossed.
                    self._join_ahead(position, self.lengths[i + 1] + lookahead, 3.2)
                    if self.edge > i:
                        continue
            self.progress = max(self.progress, self.lengths[i] + np.clip(along, 0, length))
            break
        end = min(self.lengths[-1], self.progress + lookahead)
        for j in range(self.edge + 1, len(self.poses) - 1):
            if self.lengths[j] >= end:
                break
            incoming = self.xy[j] - self.xy[j - 1]
            outgoing = self.xy[j + 1] - self.xy[j]
            if incoming @ outgoing < 0.72 * np.linalg.norm(incoming) * np.linalg.norm(outgoing):
                end = self.lengths[j]
                break
        j, t = self.sample(end)
        target = self.xy[j] + t * (self.xy[j + 1] - self.xy[j])
        return target


class RouteSteering:
    """Account for mouse turns still in flight between the camera and the player's chevron."""

    def __init__(self, flying):
        self.delay = 0.50 if flying else 0.17
        self.gain = 0.08  # Initial degrees/count. Measured again from the live chevron.
        self.recent = deque()
        self.total = 0
        self.reference = None

    def turn(self, now, dt, heading, bearing):
        while self.recent and now - self.recent[0][0] >= self.delay + 0.09:
            self.recent.popleft()
        pending = sum(dx * min(1.0, (self.delay + 0.09 - (now - sent)) / 0.18) for sent, dx in self.recent)
        observed_input = self.total - pending
        if self.reference is None or now - self.reference[0] >= 0.55:
            if self.reference:
                _, last_heading, last_input = self.reference
                counts = observed_input - last_input
                if abs(counts) > 45:
                    gain = _angle(heading - last_heading) / counts
                    if 0.015 <= gain <= 0.4:
                        self.gain = 0.8 * self.gain + 0.2 * gain
            self.reference = now, heading, observed_input
        error = _angle(bearing - heading - pending * self.gain)
        if abs(error) <= 2.0:
            return 0
        turn = np.clip(error * (1 - math.exp(-3.8 * dt)), -155 * dt, 155 * dt)
        return round(turn / self.gain)

    def sent(self, now, dx):
        self.total += dx
        self.recent.append((now, dx))


class RouteRecorder:
    def __init__(self):
        self.path = []
        self.last_scenery = None
        self.last_time = None

    def observe(self, position, flying, jump, image=None, *, final=False, lift=0, steering=False, now=None):
        x, z = position
        pose = RoutePose((round(float(x), 2), round(float(z), 2)), flying, jump, lift=lift)
        previous = self.path[-1] if self.path else None
        # A held key spans the interval *after* its observation. Keep the release
        # even when neither the minimap nor the scenery moved between samples.
        if previous and previous.lift and self.last_time is not None and now is not None:
            self.path[-1] = replace(previous, lift_seconds=round(min(4.0, now - self.last_time), 3))
        scenery = Scenery(image) if flying else None
        if previous and previous.flying == flying and not jump and not (lift or previous.lift):
            travelled = math.dist(previous.xz, pose.xz)
            vertical = False
            if scenery and self.last_scenery and steering:
                match = self.last_scenery.match(scenery)
                vertical = bool(match and match.rotation_and_parallax()[1] > 1.5)
            # Even a sub-step correction at Save determines the next segment's origin.
            if travelled < (3.0 if flying else 2.0) and not vertical and not (final and travelled):
                return
        if flying:
            pose = replace(pose, scene=encode_scene(image))
        self.path.append(pose)
        self.last_scenery = scenery
        self.last_time = now

    def finish(self):
        """Simplify only ground polylines. Keep bends, jumps, landings and all flight observations."""
        path = self.path
        keep = {0, len(path) - 1}
        for i, pose in enumerate(path):
            if pose.flying or pose.jump:
                keep.update((max(0, i - 1), i, min(len(path) - 1, i + 1)))
        anchors = sorted(keep)
        spans = list(pairwise(anchors))
        while spans:
            a, b = spans.pop()
            if b - a < 2:
                continue
            start = np.asarray(path[a].xz)
            delta = np.asarray(path[b].xz) - start
            offsets = np.asarray([p.xz for p in path[a + 1 : b]]) - start
            along = np.clip(offsets @ delta / max(1e-6, delta @ delta), 0, 1)
            errors = np.linalg.norm(offsets - along[:, None] * delta, axis=1)
            # A walk out, back and onward can lie entirely on the same straight
            # line. Preserve the turnaround even when lateral error is zero.
            backtrack = (np.maximum.accumulate(along) - along) * np.linalg.norm(delta)
            errors = np.maximum(errors, backtrack)
            if errors.max() > 0.85:
                pivot = a + 1 + int(errors.argmax())
                keep.add(pivot)
                spans.extend(((a, pivot), (pivot, b)))
        return tuple(path[i] for i in sorted(keep))


def _flight_hovers(poses):
    """Find vertical movement over a stationary minimap fix within one movement mode."""
    if not poses or not poses[0].flying:
        return
    i = 0
    while i + 1 < len(poses):
        j = i
        while j + 1 < len(poses) and math.dist(poses[i].xz, poses[j + 1].xz) <= 0.45:
            j += 1
        if j > i:
            group = poses[i : j + 1]
            vertical = any(p.lift_seconds for p in group[:-1]) or (len(group) >= 3 and any(p.lift for p in group))
            first, last = group[0].scene, group[-1].scene
            if not vertical and first and last and first != last:
                # Pitching the camera during take-off also changes the image. Only
                # relative movement of landmarks after removing rotation indicates lift.
                match = Scenery.decode(first).match(Scenery.decode(last))
                vertical = match is not None and match.rotation_and_parallax()[1] > 1.5
            if vertical:
                # A small drift as the mount starts or stops climbing can split
                # one held key across several groups. Include the release sample
                # within the same arrival radius so its last interval is played.
                while j + 1 < len(poses) and poses[j].lift and math.dist(poses[i].xz, poses[j + 1].xz) <= 1.15:
                    j += 1
                yield i, j
        i = max(i + 1, j)


class LandingCheck:
    """A dismount can leave the player falling at a constant minimap position."""

    def __init__(self):
        self.previous = self.stable_since = None

    def landed(self, frame, now):
        current = Scenery(scene_image(frame))
        match = self.previous.match(current) if self.previous else None
        self.previous = current
        if not match or match.rotation_and_parallax()[1] >= 1:
            self.stable_since = None
        elif self.stable_since is None:
            self.stable_since = now
        return self.stable_since is not None and now - self.stable_since >= 0.45


class FlightControl:
    def __init__(self):
        self.next_read = 0
        self.lift = 0
        self.reference_pose = self.reference = None

    def scenery(self, pose, frame):
        if self.reference_pose is not pose or self.reference is None:
            self.reference = Scenery.decode(pose.scene)
            self.reference_pose = pose
        return self.reference.match(Scenery(scene_image(frame)))

    def in_motion(self, frame, here, pose, now):
        if now < self.next_read:
            return self.lift, 0
        self.next_read = now + 0.20
        lift, pitch = pose.lift, 0
        if pose.scene and math.dist(here, pose.xz) < 3.0:
            match = self.scenery(pose, frame)
            if match:
                pitch = -2 * match.rotation_and_parallax()[0][1]
        self.lift = lift
        return lift, round(np.clip(0.65 * pitch, -70, 70)) if abs(pitch) > 5 else 0


def _segment_target(route, index):
    if isinstance(route, Route) and len(route.subroutes) > 1:
        sub_index, local_index = route.subroute_of(index)
        target = route.subroutes[sub_index]
        return target, target.start(local_index)
    return route, route.start(index)


class RouteNavigationMixin(_RouteNavigationBase):
    def _riding(self, frame):
        words = self.ocr(0.79, 0.525, 0.992, 0.79, frame=frame)
        # Altitude hints can remain after dismounting. The explicit Mount action
        # on the same frame takes precedence over those lingering controls.
        for key, state in (("mount", False), ("flying", True)):
            patterns = self.lang.map_ui.matchers_for_all_locales(key)
            if any(
                (pattern in word.name if isinstance(pattern, str) else pattern.search(word.name))
                for word in words
                for pattern in patterns
            ):
                return state
        return None

    def _ensure_airborne(self):
        # T can put a land-capable mount on the ground. Its HUD explicitly
        # requests a double tap; holding Space here only repeats a ground jump.
        region = (0.81, 0.49, 0.993, 0.76)
        labels = self.lang.cloud_route
        takeoff = labels.matchers_for_all_locales("takeoff")
        altitude = labels.matchers_for_all_locales("altitude")
        for frame in self.loop(time_out=4.8, raise_if_time_out=False):
            if frame is None:
                continue
            if self.ocr(*region, frame=frame, match=altitude):
                return
            if self.ocr(*region, frame=frame, match=takeoff):
                if not self._can_drive():
                    if self._handle_drive_blocked():
                        continue
                    break
                # The game requires a double tap as one gesture. Recheck the prompt
                # before repeating the pair, including when only one tap arrived.
                self.send_key("space", down_time=0.055, after_sleep=0.055)
                if not self._can_drive():
                    if self._handle_drive_blocked():
                        continue
                    break
                self.send_key("space", down_time=0.07, after_sleep=0.65)
        raise RouteNavigationError(self.tr("未能确认骑乘状态。"))

    def _set_mounted(self, mounted):
        next_press = 0
        for frame in self.loop(time_out=8, raise_if_time_out=False):
            if frame is None:
                continue
            riding = self._riding(frame)
            if riding is None:
                # A boss can hide the mount prompt as the player dismounts.
                # Its health bar can also appear in flight, so verify the attack control.
                if not mounted and on_foot_attack_visible(frame) and battle_visible(frame):
                    return True
                self.sleep(0.18)
                continue
            if riding == mounted:
                return True
            if self.active_time() >= next_press:
                self.send_key("t", down_time=0.09, after_sleep=0.55)
                next_press = self.active_time() + 2
        return False

    def _position_at(self, route, origin):
        locator = MinimapLocator(map_catalog()[route.area_id], origin)
        for frame in self.loop(time_out=4, raise_if_time_out=False):
            position = locator.locate(frame, radius=42)
            if position and math.dist(position, origin) <= POINT_RADIUS:
                return locator
            self.sleep(0.10)
        raise RouteNavigationError(self.tr("请前往所选路段的起点，并确认小地图地形可见。"))

    def _record_motion(self, route, index, control, report):
        origin = route.start(index)
        locator = MinimapLocator(map_catalog()[route.area_id], origin)
        recorder = RouteRecorder()
        last_fix = self.active_time()
        last_position = None
        had_focus = self.hwnd.is_foreground()
        jump_down = had_focus and bool(win32api.GetAsyncKeyState(key_mapping.recording_vk("space")) & 0x8000)
        landing = saving_since = None
        for _ in self.loop(time_out=math.inf, yield_frame=False):
            control.check()
            final = control.save.is_set()
            if saving_since is not None and self.active_time() - saving_since > 8:
                raise RouteNavigationError(self.tr("无法确认位置或骑乘状态，请重新录制这一段。"))
            first = not recorder.path
            if first or (final and saving_since is None):
                frame = self._manual_frame()
                if final:
                    saving_since = self.active_time()
            else:
                frame = self._recording_frame()
                if frame is None:
                    control.cancel.wait(0.08)
                    continue
            # Sample input with the frame. OCR can finish after a short press ends.
            captured = self.active_time()
            # Background frames still carry position, but keys typed in the editor are not movement.
            key = 0
            descending = steering = False
            focused = self.hwnd.is_foreground()
            if focused:
                key = win32api.GetAsyncKeyState(key_mapping.recording_vk("space"))
                if not had_focus:
                    key &= 0x8000  # Ignore the previous-press bit left by another window.
                descending = bool(win32api.GetAsyncKeyState(key_mapping.recording_vk("ctrl")) & 0x8000)
                steering = any(win32api.GetAsyncKeyState(key_mapping.recording_vk(k)) & 0x8000 for k in "wasd")
            had_focus = focused
            position = locator.locate(frame, radius=42 if first else 24)
            if first and (position is None or not route.can_start(index, position)):
                raise RouteNavigationError(self.tr("请前往所选路段的起点，并确认小地图地形可见。"))
            riding = self._riding(frame) if position is not None else None
            now = self.active_time()
            if position is None or riding is None:
                if first or final or now - last_fix > 4:
                    raise RouteNavigationError(self.tr("无法确认位置或骑乘状态，请重新录制这一段。"))
                continue
            if (
                not first
                and last_position is not None
                and now - last_fix > 1.6
                and math.dist(last_position, position) > 5
            ):
                raise RouteNavigationError(self.tr("定位中断期间发生了位移，请重新录制这一段。"))
            last_fix, last_position = now, position
            jump = not riding and not jump_down and bool(key & 0x8001)
            jump_down = bool(key & 0x8000)
            if riding:
                landing = None
                lift = int(jump_down) - int(descending)
                recorder.observe(
                    position, True, False, scene_image(frame), final=final, lift=lift, steering=steering, now=captured
                )
            else:
                if not first and recorder.path[-1].flying:
                    landing = LandingCheck()
                if landing and landing.landed(frame, now):
                    landing = None
                recorder.observe(position, False, jump, final=final, now=captured)
            if first:
                report("recording", self.tr("录制中，到达下一点后停稳，点击「结束并保存」。"))
            if final and landing is None:
                if all(math.dist(p.xz, recorder.path[0].xz) <= 1.15 for p in recorder.path):
                    control.save.clear()
                    saving_since = None
                    report("recording", self.tr("尚未离开起点，请移动到下一点后再保存。"))
                else:
                    return recorder.finish()
            control.cancel.wait(0.045)

    def _recording_frame(self):
        if self.executor.exit_event.is_set():
            raise TaskDisabledException()
        window = self.hwnd
        method = self.executor.method
        child = is_child_session_window(window)
        window_id = child_session_window_id if child else local_capture_hwnd
        hwnd = window_id(window)
        if not hwnd or (child and not window.is_foreground()):
            return None
        try:
            frame = method.get_frame(busy_wait=0.06)
        except CaptureBusyException:
            return None
        if frame is None or self.executor.method is not method or self.hwnd is not window or window_id(window) != hwnd:
            return None
        self._inspect_frame(frame)
        return frame

    def _manual_frame(self):
        frame = capture_manual_frame(self.executor.device_manager)
        self._inspect_frame(frame)
        return frame

    def _pulse(self, keys, seconds, *, press=None):
        # Release via the device even if cancellation makes the executor reject ordinary actions.
        self.next_frame()
        interaction = self.executor.interaction
        if press is None and isinstance(interaction, GameInteraction):
            press = partial(interaction.send_key_down, activate=False)
        press = press or interaction.send_key_down
        held = []
        lock = Lock()

        def release():
            with lock:
                _release_keys(interaction, held, reversed(held.copy()), raise_on_error=False)

        # Capture or OCR can stall and a paused executor may wait indefinitely. Bound
        # the physical pulse independently, while the task still inspects incoming frames.
        timer = Timer(seconds, release)
        timer.daemon = True
        try:
            for key in keys:
                if press(key) is False:
                    break
                held.append(key)
            else:
                timer.start()
                for _ in self.loop(time_out=seconds, raise_if_time_out=False):
                    if isinstance(interaction, GameInteraction) and (
                        self.executor.interaction is not interaction or not self._can_drive()
                    ):
                        break
                    self.sleep(min(0.035, seconds))
                else:
                    return
        finally:
            timer.cancel()
            with lock:
                _finish_releasing_keys(interaction, held)
        self._handle_drive_blocked(refused=True)
        raise RouteFocusError(self.tr("游戏窗口已失去焦点。"))

    def _can_drive(self):
        cancelled, paused = _drive_control_state(self)
        if cancelled or paused:
            return False
        if is_child_session_window(self.hwnd):
            return bool(self.hwnd.exists and self.hwnd.is_foreground())
        hwnd = getattr(self.hwnd, "hwnd", None)
        return bool(hwnd) and (
            hwnd == win32gui.GetForegroundWindow()
            or hwnd == getattr(getattr(self.executor, "interaction", None), "background_route_hwnd", None)
        )

    def _handle_drive_blocked(self, *, refused=False) -> bool:
        """Pause or stop first. Report local focus loss without ever activating the window."""
        cancelled, paused = _drive_control_state(self)
        if cancelled:
            raise TaskDisabledException()
        if paused:
            self.executor.sleep(0.1)
            if _drive_control_state(self)[0]:
                raise TaskDisabledException()
            return True
        if isinstance(self.executor.interaction, GameInteraction):
            require_foreground(getattr(self.hwnd, "hwnd", None))
            if refused:
                raise RouteFocusError(self.tr("游戏窗口已失去焦点。"))
        return False

    def _route_turn(self, dx, dy):
        allowed = self._can_drive()
        turned = allowed and self.active_and_send_mouse_delta(dx=dx, dy=dy, activate=False, steps=3, delay=0.002)
        if not turned:
            self._handle_drive_blocked(refused=allowed)
        return turned

    def _face_departure(self, locator, *, line=None, direction=None) -> bool:
        # A stationary rider's chevron keeps its old heading while the view cone turns.
        rotation = locator.area.projection.rotation_deg
        turn_origin = None
        settled_heading = None
        stable_since = 0.0
        stable_samples = 0
        for frame in self.loop(time_out=2.4, raise_if_time_out=False):
            here = locator.locate(frame)
            if here is None:
                return False
            bearing = direction
            if bearing is None:
                if line is None:
                    return False
                target = line.steer(here, 6.0)
                if math.dist(here, target) < 1:
                    return False
                bearing = _turn(target[0] - here[0], target[1] - here[1])
            camera = minimap_heading(frame, camera=True)
            if camera is None:
                settled_heading = None
                continue
            camera -= rotation
            error = _angle(bearing - camera)
            if abs(error) < 5:
                return True
            now = self.active_time()
            if turn_origin is not None:
                # A missing reading or a jittering cone is not evidence of a lost turn.
                if settled_heading is None or abs(_angle(camera - settled_heading)) > 1:
                    settled_heading, stable_since, stable_samples = camera, now, 1
                    continue
                stable_samples += 1
                if abs(_angle(camera - turn_origin)) < 2:
                    if stable_samples < 3 or now - stable_since < 0.55:
                        continue
                elif now - stable_since < 0.18:
                    continue
            dx = round(np.clip(error * 8.5, -460, 460))
            if not self._route_turn(dx, 0):
                return False
            turn_origin = settled_heading = camera
            stable_since, stable_samples = now, 1
            self.sleep(0.09)
        return False

    def _coast_to_hover(self, locator, pose, keys):
        """On take-off the mount travels a few metres in its previous facing by itself."""
        best = math.inf
        keys.set()
        started = last_progress = self.active_time()
        for frame in self.loop(time_out=5, raise_if_time_out=False):
            here = locator.locate(frame)
            if here is None:
                keys.set()
                continue
            distance = math.dist(here, pose.xz)
            if distance < 1.6:
                return True
            if distance < best - 0.35:
                best, last_progress = distance, self.active_time()
            if self.active_time() - started > 2.2 and self.active_time() - last_progress > 0.75:
                break
        return False

    def _face_takeoff(self, locator, poses, keys):
        # T launches along the body's facing, even when the camera faces another direction.
        if len(poses) < 2:
            return
        origin = poses[0].xz
        # A single early fix can still reflect the mounting animation. Aim along
        # the first stretch, respecting the same bends as the flight controller.
        forward = RecordedLine(poses[:8]).steer(origin, 6.0)
        if math.dist(forward, origin) < 2.5:
            return
        desired = _turn(forward[0] - origin[0], forward[1] - origin[1])
        self._face_departure(locator, direction=desired)
        try:
            for frame in self.loop(time_out=0.85, raise_if_time_out=False):
                arrow = minimap_heading(frame)
                if arrow is not None and abs(_angle(desired - arrow + locator.area.projection.rotation_deg)) <= 14:
                    break
                keys.set("w")
        finally:
            keys.set()

    def _follow_line(
        self,
        locator,
        poses,
        keys,
        flight=None,
        *,
        after_transition=False,
        align_departure=False,
        stop_at_end=False,
        dismount_at=None,
        coast_seconds=0.0,
        allow_sprint=False,
        jump_on_stall=False,
        cruise_pause=None,
        arrival_radius=1.15,
    ):
        land_at_release = False
        if flight and dismount_at is not None and not poses[-1].lift:
            incoming = np.subtract(poses[-1].xz, poses[-2].xz)
            carry = np.subtract(dismount_at, poses[-1].xz)
            length, distance = np.linalg.norm(incoming), np.linalg.norm(carry)
            if length > 0.45 and 0 < distance <= 8 and incoming @ carry >= 0.72 * length * distance:
                # The first on-foot fix measures where T carried a moving rider.
                # If the early release is missed, stop at that measured point. The
                # following on-foot leg verifies the landing, even if the view turned.
                poses = [*poses, RoutePose(dismount_at, True)]
                land_at_release = stop_at_end = True
        line = RecordedLine(poses)
        if align_departure and (flight or line.lengths[-1] > 12):
            self._face_departure(locator, line=line)
        now = last_motion = last_fix = self.active_time()
        sampled_at = now
        sample_position = locator.position
        speed = 5.0
        course = None
        best = -math.inf
        next_sprint_at = now
        last_key_refresh = now
        last_turn = now - 0.12
        steering = RouteSteering(flight is not None)
        braking = False
        clearance_until = 0.0
        tried_clearance = False
        backoff_edge = None
        backoff_until = 0.0
        brake_course = None
        brake_probe = brake_until = 0.0
        precise = line.lengths[-1] <= 12
        missed_edge = None
        camera_yaw, sector, changed_at = None, 0, now
        jump_attempts = {}
        jump_until = 0.0
        travel_time = 14 + line.lengths[-1] / 1.5
        finish_by = now + travel_time
        cutscene_allowance = 60.0
        pause_allowance = 15.0 if cruise_pause is not None else 0.0
        for frame in self.loop(time_out=travel_time + cutscene_allowance + pause_allowance, raise_if_time_out=False):
            here = locator.locate(frame, radius=33)
            now = self.active_time()
            if now >= finish_by:
                break
            if here is None:
                if now - last_fix > 0.13:
                    keys.set()
                if now - last_fix <= 3:
                    continue
                lost = RouteNavigationError(self.tr("小地图定位中断超过 3 秒，已停止移动。"))
                if not self.find_one(FeatureList.skip_dialog, frame=frame):
                    raise lost
                # Boss introductions hide the minimap and can turn the camera.
                # Keep keys released and resume only from a fresh position.
                self.logger.info("Waiting for the minimap after a route cutscene")
                for frame in self.loop(time_out=cutscene_allowance, raise_if_time_out=lost):
                    here = locator.locate(frame, radius=33)
                    if here is not None:
                        break
                now = self.active_time()
                finish_by += now - last_fix
                sampled_at = last_motion = now
                sample_position, speed, course = here, 0.0, None
                camera_yaw, sector, braking = None, 0, False
                steering = RouteSteering(flight is not None)
            last_fix = now
            if after_transition:
                line.join_after_mount_change(here)
                after_transition = False
            displacement = math.dist(here, sample_position)
            moving_fix = False
            if now - sampled_at >= 0.23:
                elapsed = now - sampled_at
                if displacement > 0.55:
                    course = _turn(here[0] - sample_position[0], here[1] - sample_position[1])
                    moving_fix = True
                speed = 0.5 * speed + 0.5 * min(35.0, displacement / elapsed)
                sample_position, sampled_at = here, now
            lookahead = min(8.5, max(3.2, speed * (1.0 if flight else 0.78)))
            target = line.steer(here, lookahead)
            remaining = math.dist(poses[-1].xz, here)
            was_braking = braking
            if dismount_at is not None and course is not None and speed > 2:
                # The first on-foot fix was captured AFTER the rider pressed T. Lead the
                # HUD confirmation and the mount's carry using its measured world velocity.
                delta = np.subtract(dismount_at, here)
                ahead = min(8.0, speed * 0.82)
                forward = np.array([math.sin(math.radians(course)), math.cos(math.radians(course))])
                along_track = delta @ forward
                sideways = abs(delta[0] * forward[1] - delta[1] * forward[0])
                if (
                    line.lengths[-1] - line.progress < ahead
                    and np.linalg.norm(delta) <= ahead
                    and along_track >= -0.5
                    and sideways <= 1.9
                ):
                    keys.set()
                    return True
            if not flight:
                for i in (line.edge, line.edge + 1):
                    if not poses[i].jump or math.dist(poses[i].xz, here) > 1.9:
                        continue
                    if i not in jump_attempts or (now - max(jump_attempts[i], last_motion) >= 1.2 and speed < 0.5):
                        jump_until = now + GROUND_JUMP_PRESS_SECONDS
                        jump_attempts[i] = now
            a, b = line.xy[line.edge : line.edge + 2]
            passed = flight and (here - b) @ (b - a) >= 0 and remaining <= 2.2
            at_end = line.edge == len(poses) - 2 and (remaining <= arrival_radius or passed)
            if flight and stop_at_end and line.lengths[-1] - line.progress <= 2 and remaining <= 1.9:
                # Dense stationary fixes can be closer together than the mount's
                # smallest nudge. Let it settle inside the arrival radius.
                at_end = True
            if coast_seconds:
                # Stop even after coasting past the point. The caller rechecks the
                # stationary fix and starts any short correction from rest.
                lead = min(7.0, speed * coast_seconds, line.lengths[-1] * 0.55)
                at_end = at_end or braking or remaining <= lead
            if at_end and now >= jump_until:
                if not stop_at_end or speed <= 1.8:
                    return land_at_release
                braking = True
            edge_length = line.lengths[line.edge + 1] - line.lengths[line.edge]
            along = (line.progress - line.lengths[line.edge]) / edge_length if edge_length else 1.0
            projection = a + along * (b - a)
            cross_track = math.dist(here, projection)
            off_track = cross_track > max(4.0, 0.65 * lookahead)
            if off_track:
                # Rejoin this edge before advancing around the next obstacle or bend.
                target = projection + (target - projection) * 0.25
            progress = line.progress - cross_track
            if progress > best + 0.55:
                best, last_motion = progress, now
            elif now - max(last_motion, last_key_refresh) > 1.0 and speed < 0.5 and not braking:
                # A held key may only be down locally. Reissue the current steering
                # demand below after a stationary fix, without extending the stall limit.
                keys.set()
                last_key_refresh = now
            if now - last_motion > 6:
                keys.set()
                raise RoutePathBlocked(
                    self.tr(
                        "连续 6 秒未能沿路线前进。当前位置（{x:.1f}, {z:.1f}），下一路点（{tx:.1f}, {tz:.1f}）。"
                    ).format(x=here[0], z=here[1], tx=b[0], tz=b[1]),
                    next_index=line.edge + 1,
                )
            bearing = _turn(target[0] - here[0], target[1] - here[1])
            if missed_edge is not None and line.edge > missed_edge:
                keys.set()
                self._face_departure(locator, line=line)
                missed_edge, camera_yaw, sector = None, None, 0
                sampled_at = last_motion = self.active_time()
                sample_position, course = locator.position, None
                continue
            # Turning in place leaves the body arrow pointing the old way. Until
            # the first measured movement, steer from the newly aligned camera.
            heading = minimap_heading(frame, camera=align_departure and course is None)
            if heading is not None:
                heading -= locator.area.projection.rotation_deg
                if moving_fix and course is not None and abs(_angle(heading - course)) > 40:
                    # Another map icon can cover part of the arrow near a destination.
                    heading = course
            else:
                heading = course
            # A target behind scenery can become visible after leaving the spawn.
            # While locked, forward movement follows it and mouse turns have no effect.
            if (
                not flight
                and now - last_motion > 0.7
                and heading is not None
                and abs(_angle(bearing - heading)) > 25
                and self.has_target_lock(frame)
            ):
                keys.set()
                unlocking = False
                for check in self.loop(time_out=2, raise_if_time_out=False):
                    if check is None:
                        continue
                    if not self._can_drive():
                        self._handle_drive_blocked()
                        continue
                    if not self.has_target_lock(check):
                        if unlocking:
                            self._face_departure(locator, direction=bearing)
                            camera_yaw, sector = None, 0
                        break
                    self.middle_click(name="release target lock", down_time=0.05, after_sleep=0.35)
                    unlocking = True
                continue
            dt = min(0.19, max(0.0, now - last_turn))
            pitch, lift = 0, 0
            if flight:
                j, t = line.sample(line.progress)
                lift, pitch = flight.in_motion(frame, here, poses[j if t < 0.5 else j + 1], now)
                if (
                    not precise
                    and missed_edge is None
                    and course is not None
                    and cross_track > 3.2
                    and along >= 0.99
                    and abs(_angle(bearing - course)) > 70
                ):
                    # A sharp bend cannot be skipped. Translate back to the missed
                    # fix instead of banking in circles around it at cruising speed.
                    missed_edge, camera_yaw = line.edge, heading
                if missed_edge is not None:
                    bearing = _turn(b[0] - here[0], b[1] - here[1])
            if braking:
                reversed_course = (
                    course is not None and brake_course is not None and abs(_angle(course - brake_course)) > 100
                )
                if (speed <= 1.8 or reversed_course) and not at_end:
                    braking = False
                    precise |= flight is None and stop_at_end
            elif flight and course is not None:
                coast = max(2.0, speed * 0.48)
                if line.lengths[-1] - line.progress < coast and remaining < coast:
                    # Release forward before a tight final bend and keep the current
                    # camera heading for the last short translation.
                    if not precise:
                        camera_yaw = heading
                        precise = True
                    braking = speed > 3
            if braking and not was_braking:
                brake_course = course
                brake_probe = now + (0.15 if coast_seconds else 0.65)
                brake_until = now
            translating = precise or missed_edge is not None
            if translating and not braking:
                # A short correction can be behind the player. Keep the camera still and
                # strafe towards it; turning a moving mount through 180° traces a circle.
                view_yaw = minimap_heading(frame, camera=True)
                if view_yaw is not None:
                    view_yaw -= locator.area.projection.rotation_deg
                if view_yaw is not None and (camera_yaw is None or abs(_angle(view_yaw - camera_yaw)) < 30):
                    camera_yaw = view_yaw
                elif camera_yaw is None:
                    camera_yaw = heading if heading is not None else bearing
                elif moving_fix and course is not None and now - changed_at > 0.5:
                    camera_yaw += 0.55 * _angle(course - sector * 45 - camera_yaw)
                relative = _angle(bearing - camera_yaw)
                if abs(_angle(relative - sector * 45)) > 30:
                    sector, changed_at = round(relative / 45) % 8, now
            jumping_in_place = not flight and remaining <= 1.15 and now < jump_until
            wanted = [] if braking or jumping_in_place else list(DIRECTIONS[sector])
            if (
                braking
                and flight
                and speed > 2.2
                and course is not None
                and brake_course is not None
                and abs(_angle(course - brake_course)) < 65
            ):
                # Some mounts keep gliding after W is released. Tap against the
                # measured motion, then let the new key-up take effect before probing again.
                if now >= brake_probe:
                    brake_until = now + 0.18
                    brake_probe = brake_until + 0.4
                if now < brake_until:
                    reverse = sector + 4 if camera_yaw is None else round((course + 180 - camera_yaw) / 45)
                    wanted = list(DIRECTIONS[reverse % 8])
            stalled = now - last_motion
            on_course = heading is not None and abs(_angle(bearing - heading)) <= 50
            if (
                jump_on_stall
                and flight is None
                and wanted
                and stalled > 1.2
                and speed < 1.8
                and self._can_drive()
                and not self.has_target_lock(frame)
            ):
                # Jump once without resetting the stall timer for the detours.
                jump_on_stall = False
                jump_until = now + GROUND_JUMP_PRESS_SECONDS
            if flight and (braking or missed_edge is not None or not on_course or cross_track > 3.2 or stalled > 0.55):
                # A recorded lift belongs to the distance flown. Reusing the same
                # sample while turning back or stuck would hold Space indefinitely.
                lift = pitch = 0
            if flight and not braking and on_course and cross_track <= 3.2 and wanted == ["w"]:
                if stalled < 0.55:
                    tried_clearance = False
                    clearance_until = 0.0
                elif stalled > 1.2 and speed < 1.8 and not tried_clearance:
                    tried_clearance = True
                    clearance_until = now + 0.7
                if now < clearance_until:
                    lift = 1
                if stalled > 3.5 and tried_clearance and backoff_edge != line.edge:
                    # Holding W can pin the mount under a ledge, including when
                    # rejoining a level recording from the ground below it.
                    # Back away while rising, then climb clear before advancing again.
                    backoff_edge, backoff_until = line.edge, now + 1.55
                    last_motion = now
            if line.edge == backoff_edge and now < backoff_until:
                if now < backoff_until - 1.0:
                    keys.set("s", "space")
                else:
                    keys.set("space")
                continue
            if lift or now < jump_until:
                wanted.append("ctrl" if lift < 0 else "space")
            # Only a confirmed, advancing horizontal leg can yield control. Never interrupt
            # a clearance climb, backoff, braking pulse, turn or precise translation.
            if (
                cruise_pause is not None
                and flight
                and not translating
                and not braking
                and not pitch
                and on_course
                and cross_track <= 3.2
                and stalled < 0.55
                and wanted == ["w"]
                and keys.held == {"w"}
                and self._can_drive()
                and cruise_pause(here, keys)
            ):
                cruise_pause = None
                if not self._face_departure(locator, line=line):
                    raise RouteNavigationError(self.tr("飞行高度或视角无法复核，已停止回放。"))
                # Keep this line, progress, obstruction history and correction budget.
                resumed = self.active_time()
                finish_by += resumed - now
                last_motion += resumed - now
                sampled_at = last_fix = last_turn = resumed
                sample_position, speed, course = locator.position, 0.0, None
                steering = RouteSteering(True)
                continue
            keys.set(*wanted)
            if not self._can_drive():
                continue
            if (
                allow_sprint
                and flight is None
                and now >= next_sprint_at
                and wanted == ["w"]
                and on_course
                and not off_track
                and math.dist(here, target) > GROUND_SPRINT_TARGET_DISTANCE
                and not self.has_target_lock(frame)
                and keys.tap("lshift", while_held="w", down_time=GROUND_SPRINT_PRESS_SECONDS)
            ):
                next_sprint_at = now + random.uniform(*GROUND_SPRINT_INTERVAL_SECONDS)
            if dt >= 0.045 or pitch:
                dx = 0
                if heading is not None and not translating and not braking and "w" in wanted:
                    dx = steering.turn(now, dt, heading, bearing)
                if flight and not translating and align_departure and "w" in wanted and not braking:
                    dx = round(np.clip(dx, -1200 * dt, 1200 * dt))
                if dx or pitch:
                    sent = self._route_turn(dx, pitch)
                    if sent and dx:
                        steering.sent(self.active_time(), dx)
                last_turn = now
        keys.set()
        raise RouteNavigationError(
            self.tr("回放超时，未能到达路点（{x:.1f}, {z:.1f}）。").format(x=poses[-1].xz[0], z=poses[-1].xz[1])
        )

    def _replay_hover(self, locator, poses, keys, flight):
        # X/Z cannot measure a climb. Replay consecutive vertical inputs together:
        # waiting for each intermediate photo to match can strand the rider below
        # the very landmarks that only come into view after climbing.
        if not any(p.lift for p in poses[:-1]):
            for pose in poses[1:]:
                self._settle_flight(locator, pose, keys, flight)
            return
        for direction, group in groupby(poses[:-1], key=lambda p: p.lift):
            if not direction:
                continue
            # Untimed V3 recordings kept roughly one moving scenery sample per
            # recorder iteration. Estimate only this stationary stretch.
            seconds = sum(p.lift_seconds if p.lift_seconds is not None else UNTIMED_LIFT_SECONDS for p in group)
            previous = None
            moved = False
            next_check = 0.0
            stationary_since = None
            try:
                for frame in self.loop(time_out=seconds, raise_if_time_out=False):
                    here = locator.locate(frame)
                    if not self._can_drive():
                        keys.set()
                        if self._handle_drive_blocked():
                            continue
                        raise RouteFocusError(self.tr("游戏窗口已失去焦点。"))
                    if here is None or math.dist(here, poses[0].xz) > 3.2:
                        raise RouteNavigationError(self.tr("飞行高度或视角无法复核，已停止回放。"))
                    keys.set("space" if direction > 0 else "ctrl")
                    now = self.active_time()
                    if seconds >= 1 and not moved and now >= next_check:
                        # Separate observations enough to see parallax even at high FPS.
                        next_check = now + 0.20
                        current = Scenery(scene_image(frame))
                        match = previous.match(current) if previous else None
                        moved = bool(match and match.rotation_and_parallax()[1] > 1.5)
                        if not match or moved:
                            stationary_since = None
                        elif stationary_since is None:
                            stationary_since = now
                        elif now - stationary_since >= 0.45:
                            # Re-press only after matching stationary scenery. The
                            # original duration remains the upper bound on lift.
                            keys.set()
                            stationary_since = None
                        previous = current
            finally:
                keys.set()
            if seconds >= 1 and not moved:
                raise RouteNavigationError(self.tr("飞行高度或视角无法复核，已停止回放。"))

    def _settle_flight(self, locator, pose, keys, flight):
        """Only a hover or a mode change needs stationary altitude confirmation."""
        keys.set()
        probe = None
        lift = pose.lift
        for frame in self.loop(time_out=14, raise_if_time_out=False):
            here = locator.locate(frame)
            if here is None:
                keys.set()
                continue
            if math.dist(here, pose.xz) > 3.2:
                keys.set()
                here = self._resting_position(locator)
                separation = math.dist(here, pose.xz)
                if 3.2 < separation <= 8:
                    # A short continuous flight can coast through the same hover
                    # point in both directions. Recheck at rest after each nudge.
                    bearing = _turn(pose.xz[0] - here[0], pose.xz[1] - here[1])
                    self._face_departure(locator, direction=bearing)
                    self._pulse(("w",), min(0.30, separation / 20))
                    self._resting_position(locator)
                elif separation > 8:
                    self._follow_line(
                        locator, [replace(pose, xz=here), pose], keys, flight, align_departure=True, stop_at_end=True
                    )
                    keys.set()
                probe = None
                continue
            match = flight.scenery(pose, frame) if pose.scene else None
            if not match:
                keys.set()
                continue
            rotation, parallax = match.rotation_and_parallax()
            if max(abs(rotation)) > 9:
                keys.set()
                dx, dy = np.clip(-1.7 * rotation, -180, 180)
                self._route_turn(round(dx), round(dy))
                continue
            if parallax <= 3.2:
                keys.set()
                return
            now = self.active_time()
            if probe:
                anchor, since, direction = probe
                steps = anchor.vertical_steps(match)
                if steps is not None:
                    if abs(steps) < 0.3:
                        keys.set()
                        return
                    lift = direction if steps > 0 else -direction
                    probe = None
                elif now - since >= 0.4:
                    keys.set()
                    continue
            if probe is None:
                lift = lift or 1
                probe = match, now, lift
            keys.set("space" if lift > 0 else "ctrl")
        keys.set()
        raise RouteNavigationError(self.tr("飞行高度或视角无法复核，已停止回放。"))

    def _landed(self, locator):
        landing = LandingCheck()
        for frame in self.loop(time_out=9, raise_if_time_out=False):
            if locator.locate(frame) is not None and landing.landed(frame, self.active_time()):
                return
        raise RouteNavigationError(self.tr("飞行高度或视角无法复核，已停止回放。"))

    def _resting_position(self, locator):
        anchor = None
        since = self.active_time()
        for frame in self.loop(time_out=4, raise_if_time_out=False):
            here = locator.locate(frame)
            if here is None:
                anchor = None
            elif anchor is None or math.dist(anchor, here) > 0.35:
                anchor, since = here, self.active_time()
            elif self.active_time() - since >= 0.24:
                return here
        raise RouteNavigationError(self.tr("未能从小地图确认角色已停稳，已停止回放。"))

    def replay_segment(self, route, index, path, *, locator=None, take_off=None):
        if locator is None:
            target, origin = _segment_target(route, index)
            locator = self._position_at(target, origin)
            # Editor playback needs keyboard focus only after validating the starting position.
            if self._control and not self._can_drive():
                self._control.check()
                if not self.hwnd.bring_to_front() or not self._can_drive():
                    raise RouteNavigationError(self.tr("游戏窗口已失去焦点。"))
        first = path[0]
        if not self._set_mounted(first.flying):
            raise RouteNavigationError(self.tr("未能确认骑乘状态。"))
        start = 0
        with RouteKeys(self.executor.interaction, self._can_drive, on_blocked=self._handle_drive_blocked) as keys:
            while start < len(path):
                mode = path[start].flying
                end = start + 1
                while end < len(path) and path[end].flying == mode:
                    end += 1
                if start:
                    keys.set()
                    if mode:
                        self._face_takeoff(locator, path[start:end], keys)
                    if mode and take_off is not None:
                        confirmed = take_off()
                        take_off = None
                    else:
                        confirmed = self._set_mounted(mode)
                    if not confirmed:
                        raise RouteNavigationError(self.tr("未能确认骑乘状态。"))
                    if not mode:
                        self._landed(locator)
                poses = list(path[start:end])
                flight = FlightControl() if mode else None
                # Starting within the site's radius may still put us several metres off
                # the recorded path. Join its actual first coordinate from the current fix.
                if len(poses) == 1 or (start == 0 and math.dist(locator.position, poses[0].xz) > 1.15):
                    poses.insert(0, replace(poses[0], xz=locator.position, jump=False))
                if start == 0 and flight:
                    if poses[0] is not first:
                        self._follow_line(locator, poses[:2], keys, flight)
                        poses.pop(0)
                    self._settle_flight(locator, first, keys, flight)
                    keys.set()
                begin = 0
                for i, j in _flight_hovers(poses):
                    coasting = (
                        start
                        and begin == 0
                        and math.dist(poses[0].xz, poses[i].xz) < 12
                        and self._coast_to_hover(locator, poses[i], keys)
                    )
                    if begin < i and not coasting:
                        self._follow_line(
                            locator,
                            poses[begin : i + 1],
                            keys,
                            flight,
                            after_transition=bool(start and begin == 0),
                            align_departure=True,
                            stop_at_end=True,
                        )
                    self._replay_hover(locator, poses[i : j + 1], keys, flight)
                    keys.set()
                    begin = j
                if begin < len(poses) - 1:
                    release = path[end].xz if flight and end < len(path) else None
                    # A stationary dismount needs braking. The next leg verifies
                    # landing and X/Z even when lighting obscures the last air photo.
                    self._follow_line(
                        locator,
                        poses[begin:],
                        keys,
                        flight,
                        after_transition=bool(start and begin == 0),
                        align_departure=not flight or begin > 0,
                        stop_at_end=bool(flight and (release is None or math.dist(release, poses[-1].xz) <= 1.15)),
                        dismount_at=release,
                        allow_sprint=flight is None,
                    )
                keys.set()
                if flight and end == len(path) and begin < len(poses) - 1:
                    self._settle_flight(locator, poses[-1], keys, flight)
                    keys.set()
                start = end
            destination = path[-1]
            for attempt in range(2):
                here = self._resting_position(locator)
                if math.dist(here, destination.xz) <= 2.0:
                    return
                if attempt == 0:
                    correction = [replace(destination, xz=here, jump=False), replace(destination, jump=False)]
                    self._follow_line(locator, correction, keys, flight, stop_at_end=bool(flight))
                    keys.set()
                    if flight and destination.scene:
                        self._settle_flight(locator, destination, keys, flight)
                        keys.set()
        raise RouteNavigationError(
            self.tr("停稳后的坐标（{x:.1f}, {z:.1f}）超出目标（{tx:.1f}, {tz:.1f}）的到达范围。").format(
                x=here[0], z=here[1], tx=destination.xz[0], tz=destination.xz[1]
            )
        )

    def rejoin_segment(self, route, index, path):
        # A point action can end far from the recorded departure, even below its ledge.
        target, origin = _segment_target(route, index)
        locator = MinimapLocator(map_catalog()[target.area_id], origin)
        for frame in self.loop(time_out=3, raise_if_time_out=False):
            here = locator.locate(frame, radius=100)
            if here is not None:
                break
        else:
            raise RouteNavigationError(self.tr("请前往所选路段的起点，并确认小地图地形可见。"))
        take_off = None
        if not path[0].flying and math.dist(here, path[0].xz) > 2:
            airborne = next((i for i, pose in enumerate(path) if pose.flying), None)
            # Short takeoff runs can span two ground fixes. Walking back to their
            # first fix after leaving a ledge can lead into the cliff.
            if airborne and all(not p.jump and math.dist(p.xz, path[airborne].xz) <= 4 for p in path[:airborne]):
                approach = (RoutePose(here, False), RoutePose(here, True))
                take_off = (
                    self._take_off_beyond_point
                    if math.dist(here, path[airborne].xz) > POINT_RADIUS
                    else self._take_off_near_point
                )
                path = (*approach, *path[airborne:])
            else:
                self._join_ground_path(
                    locator, path[0].xz, jump_on_stall=self.scheduler is not None and self.scheduler.jump_on_rejoin
                )
        self.replay_segment(route, index, path, locator=locator, take_off=take_off)

    def _join_ground_path(self, locator, target, *, jump_on_stall=False):
        # A tree can obstruct the straight approach from where the action ended.
        for sideways in (0, 6, -6):
            here = locator.position
            dx, dz = target[0] - here[0], target[1] - here[1]
            distance = math.hypot(dx, dz)
            if distance <= 2:
                return
            points = [here, target]
            if sideways:
                ox, oz = sideways * dz / distance, -sideways * dx / distance
                points[1:1] = [(here[0] + ox, here[1] + oz), (target[0] + ox, target[1] + oz)]
            bearing = math.degrees(math.atan2(points[1][0] - here[0], points[1][1] - here[1]))
            self._face_departure(locator, direction=bearing)
            try:
                with RouteKeys(
                    self.executor.interaction, self._can_drive, on_blocked=self._handle_drive_blocked
                ) as keys:
                    self._follow_line(
                        locator,
                        [RoutePose(p, False) for p in points],
                        keys,
                        jump_on_stall=jump_on_stall and sideways == 0,
                    )
                return
            except RouteFocusError:
                raise
            except RouteNavigationError:
                if sideways == -6 or not self._can_drive() or locator.locate(self.next_frame()) is None:
                    raise

    def _take_off_near_point(self):
        # A large mount needs more clearance than the on-foot character beside a cliff.
        steps = iter(("d", "w", "a"))
        presses = 0
        for frame in self.loop(time_out=10, raise_if_time_out=False):
            if frame is None:
                continue
            riding = self._riding(frame)
            if riding is True:
                return True
            if riding is not False or not (self._map_hud(frame) or party_and_minimap_visible(frame)):
                continue
            if not self._can_drive():
                if self._handle_drive_blocked():
                    continue
                break
            if presses >= 2 and (step := next(steps, None)):
                self._pulse((step,), 0.70)
                presses = 0
                continue
            self.send_key("t", down_time=0.09, after_sleep=0.85)
            presses += 1
        return False

    def _take_off_beyond_point(self):
        if not self._take_off_near_point():
            return False
        # Starting below the recorded launch can leave the rider facing a rock wall.
        # Back out from under its lip and gain height before steering back to the route.
        self._pulse(("s", "space"), 0.8)
        self._pulse(("space",), 4.5)
        return True
