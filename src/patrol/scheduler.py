"""Flight primitives and extension hooks shared by local and workshop patrols."""

import math
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import datetime

import numpy as np
from ok.task.exceptions import FinishedException, TaskDisabledException

from src.core.base_mixin.map_mixin import MapLocalizationError
from src.data.game_map import map_catalog
from src.data.map_images import request_map
from src.image.kibo_hunt import ShinyBadge, draw_shiny_badges, special_kibo_badges
from src.image.route_navigation import MinimapLocator, minimap_heading
from src.patrol.progress import Discoveries, Progress, marker_bearing, marker_position, save_report
from src.route.navigation import DIRECTIONS, FlightControl, RouteKeys, RouteNavigationError
from src.route.store import RoutePose

_ARRIVAL_RADIUS = 10.0
_MAX_CORRECTIONS = 99
_POSITION_TOLERANCE = 0.35


@dataclass
class PatrolCheckpoint:
    """Data for one queue slot. Never retain a scheduler, loaded package or locator."""

    progress: Progress | None = None
    tracks: tuple[tuple[int, list[tuple[float, float]]], ...] = ()
    started: datetime | None = None
    elapsed: float = 0.0


@dataclass
class _ShinyScan:
    """Keep per-badge evidence without changing the public detect/mark pair."""

    frame: np.ndarray
    badges: tuple[ShinyBadge, ...] = ()
    pending: dict[tuple[tuple[float, float], str], deque[ShinyBadge]] = field(default_factory=dict)
    map_matches: set[int] = field(default_factory=set)
    field_matches: set[int] = field(default_factory=set)
    saved: bool = False


class _TrackingLocator(MinimapLocator):
    """Notify on the exact frame used for steering, including turns and settling."""

    def __init__(self, area, origin, observe):
        super().__init__(area, origin)
        self.observe = observe

    def locate(self, frame, *, radius=24):
        position = super().locate(frame, radius=radius)
        if position is not None:
            self.observe(frame, position)
        return position


class PatrolScheduler:
    """Override individual hooks, go_to_point or the entire run. Indices are zero-based."""

    ascent_speed = 8.0
    descent_speed = 8.0
    cruise_speed = 12.0
    coast_seconds = 0.7
    launch_height = 12.0
    switch_interval = 1.5
    scan_interval = 0.18

    def __init__(self, task, plan):
        self.task = task
        self.plan = plan
        self.locator: MinimapLocator | None = None
        self.subroute: int | None = None
        self.segment = None
        self.completed = set()
        self.position = None
        self.track = []
        self.tracks: list[tuple[int, list[tuple[float, float]]]] = []
        self.discoveries = Discoveries()
        self._next_scan = self._next_switch = 0.0
        self._shiny_evidence: _ShinyScan | None = None
        self._slot = 1
        self._speed = self.cruise_speed
        self._lifting_until = None
        self._arrived = False
        self._speed_sample = None
        self._last_publish = -math.inf
        self._started = None
        self.checkpoint = PatrolCheckpoint()
        self._replaying = frozenset()

    def _current_subroute(self):
        return self.plan.subroutes[self.subroute if self.subroute is not None else 0]

    def _seconds(self):
        return self.task.active_time() - self._started

    def _resume(self) -> bool:
        previous = self.checkpoint.progress
        if previous is None or replace(previous.plan, directory=self.plan.directory) != self.plan:
            return False
        # Only the standard traversal guarantees an ordered prefix of points.
        if type(self).run is not PatrolScheduler.run:
            return False
        self._replaying = previous.completed
        self.completed.update(previous.completed)
        self.tracks.extend(self.checkpoint.tracks)
        self.discoveries.items.extend(previous.discoveries)
        self.discoveries.last_seen.update(dict.fromkeys(range(len(previous.discoveries)), -math.inf))
        return True

    def lift_seconds(self, height):
        speed = self.ascent_speed if height > 0 else self.descent_speed
        return abs(height) / speed

    def remaining_seconds(self):
        seconds = 0.0
        if self._lifting_until is not None:
            seconds = max(0.0, self._lifting_until - self.task.active_time())
        offset = 0
        for sub_index, sub in enumerate(self.plan.subroutes):
            pending = [
                (offset + local_i, point)
                for local_i, point in enumerate(sub.points)
                if (offset + local_i) not in self.completed
                and not ((offset + local_i) == self.segment and self._arrived)
            ]
            offset += len(sub.points)
            if not pending:
                continue
            if sub_index == self.subroute and self.position is not None:
                here = self.position
            else:
                here = sub.origin
                if self.subroute is None or sub_index > self.subroute:
                    start_height = self.launch_height if sub.start_height is None else sub.start_height
                    seconds += self.lift_seconds(start_height)
            for _, point in pending:
                seconds += math.dist(here, point.xz) / self._speed
                seconds += self.lift_seconds(point.height)
                here = point.xz
        return seconds

    def _publish(self, state="running", error=""):
        self.task.progress = Progress(
            self.plan,
            state,
            self.segment,
            frozenset(self.completed),
            self.position,
            tuple(self.discoveries.items),
            self.remaining_seconds() if state == "running" else None,
            error=error,
            subroute=self.subroute,
        )
        self._last_publish = self.task.active_time()

    def execute(self):
        if self._started is not None or not self.plan.runnable:
            raise ValueError("Expected a fresh scheduler and at least one patrol point in each subroute")
        if not all(math.isfinite(v) and v > 0 for v in (self.ascent_speed, self.descent_speed, self.cruise_speed)):
            raise ValueError("Patrol speeds must be positive")
        # Keep the shared downloads alive through report rendering, without waiting on them.
        catalog = map_catalog()
        self._map_requests = tuple(request_map(catalog[area_id]) for area_id in self.plan.areas)
        started = datetime.now().astimezone()
        self._started = self.task.active_time()
        if self._resume() and self.checkpoint.started is not None:
            self._started -= self.checkpoint.elapsed
            started = self.checkpoint.started
        self._publish("starting")
        try:
            self.run()
        except (TaskDisabledException, FinishedException) as exc:
            self._publish("stopped", str(exc))
            raise
        except Exception as exc:
            self._publish("failed", str(exc))
            raise
        else:
            self.segment = None
            self._publish("completed")
        finally:
            self._finish_report(started)

    def _finish_report(self, started):
        result = self.task.progress
        previous = self.checkpoint.progress
        if result.state == "failed":
            self.checkpoint.started = started
            self.checkpoint.elapsed = self._seconds()
            # Keep tracks for completed subroutes. Retrying a partial flight starts a new line.
            self.checkpoint.tracks = tuple(self.tracks[: self.subroute or 0])
            self.checkpoint.progress = result
            # Do not fill the disk with identical failed attempts during an outage.
            if (
                previous is not None
                and previous.report is not None
                and replace(previous.plan, directory=result.plan.directory) == result.plan
                and previous.completed == result.completed
                and previous.discoveries == result.discoveries
            ):
                self.task.progress = self.checkpoint.progress = replace(result, report=previous.report)
                return

        try:
            elapsed = self._seconds()
            try:
                folder = save_report(result, started, elapsed, self.track, tracks=self.tracks)
            except OSError:
                if result.state != "completed":
                    raise
                # A busy file should only retry the write, never the flight.
                self.task.logger.warning("Patrol report write failed, retrying in one second")
                self.task.executor.sleep(1)
                folder = save_report(result, started, elapsed, self.track, tracks=self.tracks)
            self.task.progress = replace(result, report=folder)
            if result.state == "failed":
                self.checkpoint.progress = self.task.progress
            self.task.info_set(self.task.tr("巡游报告"), str(folder))
        except (TaskDisabledException, FinishedException):
            raise
        except Exception as exc:
            # A report failure must neither replay completed actions nor mask a flight error/stop.
            self.task.progress = replace(self.task.progress, error=f"{result.error} {exc}".strip())
            self.task.logger.exception("Cannot save patrol report")

    def run(self):
        offset = 0
        for sub_index, sub in enumerate(self.plan.subroutes):
            if all(offset + i in self._replaying for i in range(len(sub.points))):
                offset += len(sub.points)
                continue
            self.go_to_start(sub_index)
            for local_index in range(len(sub.points)):
                self.go_to_point(offset + local_index)
            offset += len(sub.points)

    def go_to_start(self, subroute: int = 0):
        sub = self.plan.subroutes[subroute]
        self.subroute = subroute
        self.segment = None
        if len(self.plan.subroutes) > 1:
            label = sub.name or self.task.tr(sub.area.waypoint(sub.waypoint_id).name)
            self.task.info_set(self.task.tr("子路线"), f"{subroute + 1}/{len(self.plan.subroutes)} · {label}")
        try:
            arrival = self.task.teleport_to(sub.area_id, sub.waypoint_id)
        except MapLocalizationError:
            # Stacked teleport icons can cover the regional map arrow. Verify the
            # actual arrival on the HUD before accepting the expected spawn.
            self.task._return_map_hud()
            locator = MinimapLocator(sub.area, sub.origin)
            self.position = self.task._resting_position(locator)
            if math.dist(self.position, sub.origin) > 3:
                raise
        else:
            if arrival.area_id != sub.area_id:
                raise RouteNavigationError(self.task.tr("地图与巡游路线不符。"))
            self.position = arrival.x, arrival.z
        self.locator = _TrackingLocator(sub.area, self.position, self.observe)
        current_track = [self.position]
        self.track = current_track
        self.tracks.append((sub.area_id, current_track))
        self._publish()
        if not self.task._set_mounted(True):
            raise RouteNavigationError(self.task.tr("未能确认骑乘状态。"))
        self.task._ensure_airborne()
        self.task._resting_position(self.locator)
        self.change_height(self.launch_height if sub.start_height is None else sub.start_height)

    def _can_move(self):
        return not self.task.paused and self.task._can_drive()

    def go_to_point(self, index):
        if self.locator is None or not 0 <= index < len(self.plan.points):
            raise ValueError("Start the patrol and choose a valid point")
        sub_index, _ = self.plan.subroute_of(index)
        self.subroute = sub_index
        point = self.plan.points[index]
        self.segment = index
        self._arrived = False
        if index not in self._replaying:
            self.completed.discard(index)
        self._speed_sample = self.task.active_time(), math.dist(self.locator.position, point.xz)
        self._publish()
        self.task.info_set(self.task.tr("途径点"), f"{index + 1}/{len(self.plan.points)}")
        self.approach(point)
        self._speed_sample = None
        self._arrived = True
        self.change_height(point.height)
        # Observe once at rest even on short legs where the entire approach was
        # inside the braking zone. This also lets the default action resume.
        self.locator.locate(self.task.next_frame())
        self._publish()
        # Relative height changes still require the approach and lift of earlier points.
        if index not in self._replaying:
            self.on_point(index, point)
        self.completed.add(index)
        self.segment = None
        self._publish()

    def approach(self, point):
        """Fly to the horizontal target and confirm the resting position before any lift."""
        locator = self.locator
        if locator is None:
            raise ValueError("Start the patrol before approaching a point")
        x, z = locator.position
        here = x, z
        target = point.xz
        realign = False
        nudge_speed = None
        with RouteKeys(self.task.executor.interaction, self._can_move) as keys:
            if math.dist(here, target) > _ARRIVAL_RADIUS:
                self.task._follow_line(
                    locator,
                    [RoutePose(here, True), RoutePose(target, True)],
                    keys,
                    FlightControl(),
                    align_departure=True,
                    stop_at_end=True,
                    coast_seconds=self.coast_seconds,
                )
                keys.set()
            here = self.task._resting_position(locator)
            distance = math.dist(here, target)
            if distance <= _ARRIVAL_RADIUS:
                return

            # Once stationary, close the remaining gap with short corrections.
            for attempt in range(_MAX_CORRECTIONS):
                held_seconds = self._nudge_towards(locator, here, target, keys, realign=realign, speed=nudge_speed)
                stopped = self.task._resting_position(locator)
                remaining = math.dist(stopped, target)
                self.task.logger.debug(
                    f"Patrol approach {attempt + 1}: {distance:.2f} m before, {remaining:.2f} m settled"
                )
                if remaining <= _ARRIVAL_RADIUS:
                    return
                realign = remaining >= distance - _POSITION_TOLERANCE
                travelled = math.dist(here, stopped)
                if held_seconds > 0 and travelled > _POSITION_TOLERANCE:
                    nudge_speed = min(35.0, max(2.5, travelled / held_seconds))
                here, distance = stopped, remaining
        raise RouteNavigationError(self.task.tr("停稳后偏离巡游途径点。"))

    def _nudge_towards(self, locator, origin, target, keys, *, realign, speed):
        bearing = math.degrees(math.atan2(target[0] - origin[0], target[1] - origin[1]))
        camera = None if realign else minimap_heading(self.task.next_frame(), camera=True)
        if camera is None:
            if not self.task._face_departure(locator, direction=bearing):
                self.task.logger.debug("Patrol correction skipped: camera alignment unconfirmed")
                return 0.0
            direction = ("w",)
        else:
            relative = bearing - camera + locator.area.projection.rotation_deg
            direction = DIRECTIONS[round(relative / 45) % 8]

        distance = math.dist(locator.position, target)
        if distance <= _ARRIVAL_RADIUS:
            return 0.0
        # Leave room for movement after key-up. A frame showing divergence ends the pulse early.
        speed_estimate = max(10.0, self.cruise_speed) if speed is None else speed
        duration = min(0.30 if speed is None else 0.60, max(0.075, distance / (2 * speed_estimate)))
        release_distance = max(_ARRIVAL_RADIUS, distance / 2)
        best = distance
        self.task.logger.debug(
            f"Patrol correction: {direction}, bearing {bearing:.0f}, camera {camera}, {duration:.2f} s"
        )
        started = self.task.active_time()
        try:
            keys.set(*direction, max_hold=duration)
            if not all(key in keys.held for key in direction):
                return 0.0
            for frame in self.task.loop(time_out=duration, raise_if_time_out=False):
                here = locator.locate(frame)
                if here is None or not self._can_move():
                    break
                remaining = math.dist(here, target)
                if remaining <= release_distance or remaining > best + _POSITION_TOLERANCE:
                    break
                best = min(best, remaining)
        finally:
            keys.set()
        return min(duration, self.task.active_time() - started)

    def change_height(self, height):
        """Approximate relative metres from calibrated mount speed. Release all horizontal keys first."""
        if not height:
            return
        if self.locator is None:
            raise ValueError("Start the patrol before changing height")
        seconds = self.lift_seconds(height)
        key = "space" if height > 0 else "ctrl"
        anchor = self.locator.position
        self._lifting_until = self.task.active_time() + seconds
        try:
            with RouteKeys(self.task.executor.interaction, self._can_move) as keys:
                keys.set(key, max_hold=seconds)
                if key not in keys.held:
                    raise RouteNavigationError(self.task.tr("游戏窗口已失去焦点。"))
                for frame in self.task.loop(time_out=seconds, raise_if_time_out=False):
                    here = self.locator.locate(frame)
                    if here is None or math.dist(anchor, here) > 3.2 or not self._can_move():
                        raise RouteNavigationError(self.task.tr("升降时无法确认原地位置。"))
                    remaining = self._lifting_until - self.task.active_time()
                    if remaining > 0:
                        keys.set(key, max_hold=remaining)
        finally:
            self._lifting_until = None

    def observe(self, frame, position):
        self.position = position
        if not self.track or math.dist(position, self.track[-1]) >= 0.8:
            self.track.append(position)
        now = self.task.active_time()
        if self._speed_sample and self.segment is not None:
            previous, distance = self._speed_sample
            elapsed = now - previous
            if elapsed >= 2:
                remaining = math.dist(position, self.plan.points[self.segment].xz)
                measured = max(1.0, (distance - remaining) / elapsed)
                self._speed = 0.55 * self._speed + 0.45 * measured
                self._speed_sample = now, remaining
        if now >= self._next_scan:
            self._next_scan = now + self.scan_interval
            previous_evidence = self._shiny_evidence
            self._shiny_evidence = _ShinyScan(frame)
            try:
                for xz, source in self.detect(frame):
                    self.mark(xz, source)
            finally:
                self._shiny_evidence = previous_evidence
        if now - self._last_publish >= 0.15:
            self._publish()
        if self._can_move():
            self.on_frame(frame)

    def detect(self, frame):
        if self.locator is None:
            return
        badges = tuple(special_kibo_badges(frame))
        scan = self._shiny_evidence
        if scan is not None:
            scan.badges = badges
        for badge in badges:
            if badge.minimap:
                xz, source = marker_position(self.locator, *badge.right_ear())
            else:
                xz, source = self.locator.position, "sighting"
            if scan is not None:
                scan.pending.setdefault(((xz[0], xz[1]), source), deque[ShinyBadge]()).append(badge)
            yield xz, source

    def wait(self, seconds):
        """Hover while continuing localization, discovery and the configured frame action."""
        if self.locator is None:
            raise ValueError("Start the patrol before hovering")
        last_fix = self.task.active_time()
        for frame in self.task.loop(time_out=seconds, raise_if_time_out=False):
            if self.locator.locate(frame) is not None:
                last_fix = self.task.active_time()
            elif self.task.active_time() - last_fix > 3:
                raise RouteNavigationError(self.task.tr("小地图定位中断超过 3 秒，已停止移动。"))

    def mark(self, xz, source="minimap"):
        sub = self._current_subroute()
        count = len(self.discoveries.items)
        scan = self._shiny_evidence
        pending = scan.pending.get((tuple(xz), source)) if scan is not None else None
        bearing = matched = None
        if scan is not None and pending:
            badge = pending.popleft()
            if badge.minimap:
                bearing = marker_bearing(*badge.right_ear())
                matched = scan.map_matches
            else:
                matched = scan.field_matches
        found = self.discoveries.add(
            xz,
            source,
            self.segment + 1 if self.segment is not None else 0,
            self._seconds(),
            area_id=sub.area_id,
            subroute=(self.subroute + 1 if self.subroute is not None else 1),
            bearing=bearing,
            matched=matched,
        )
        if found:
            if len(self.discoveries.items) > count and scan is not None and matched is not None and not scan.saved:
                scan.saved = True
                self.task.screenshot("shiny/patrol", frame=draw_shiny_badges(scan.frame, scan.badges))
            self._publish()
            self.task.info_set(self.task.tr("特殊奇波"), len(self.discoveries.items))
            self.on_discovery(found)

    def on_frame(self, frame):
        """Called on located frames. Keep this short so steering can renew held keys."""
        # During the switch animation the game can miss movement key-up. Leave a
        # clear window for braking and vertical inputs (including Ctrl to descend).
        if self._lifting_until is not None or self.segment is None or self.position is None:
            return
        if not self._arrived and math.dist(self.position, self.plan.points[self.segment].xz) < 12:
            return
        sub = self._current_subroute()
        interval = sub.options.get("switch_interval", self.plan.options.get("switch_interval", self.switch_interval))
        now = self.task.active_time()
        if interval > 0 and now >= self._next_switch:
            self._next_switch = now + interval
            self.task.send_key(str(self._slot), down_time=0.045)
            self._slot = self._slot % 3 + 1

    def on_point(self, index, point):
        """Called after arrival and the configured height change."""

    def on_discovery(self, discovery):
        """Called for a new discovery or a refined location."""
