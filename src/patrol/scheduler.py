"""Flight primitives and extension hooks shared by local and workshop patrols."""

import math
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial

import numpy as np
from ok.task.exceptions import FinishedException, TaskDisabledException

from src.combat.team_manager import TeamManager
from src.core.base_mixin.map_mixin import (
    MapArrivalTimeout,
    MapLocalizationError,
    MapLockedError,
    MapUnavailableError,
    WaypointLockedError,
)
from src.core.strategies import builtin_strategy
from src.data.game_map import map_catalog
from src.data.map_images import request_map
from src.image.kibo_hunt import ShinyBadge, ShinyConfirmation, draw_shiny_badges
from src.image.route_navigation import MinimapLocator, minimap_heading
from src.image.shiny_detector import patrol_badges
from src.patrol.calibrator import StationaryCalibrator
from src.patrol.distance_reader import (
    BadgePlacement,
    FieldBadgeReading,
    crop_distance_patch,
    make_ocr_recognizer,
    parse_distance_text,
    read_field_badge_readings,
)
from src.patrol.progress import Discoveries, Progress, marker_bearing, marker_position, save_report
from src.patrol.store import Patrol
from src.patrol.target_tracker import (
    HudActivity,
    PatrolTargetSession,
    TargetSource,
    assign_one_to_one,
    camera_world_heading,
)
from src.route.navigation import (
    DIRECTIONS,
    ROUTE_INPUT_ERRORS,
    FlightControl,
    RouteFocusError,
    RouteKeys,
    RouteNavigationError,
    RoutePathBlocked,
)
from src.route.store import RoutePose

_MAX_CORRECTIONS = 99
_POSITION_TOLERANCE = 0.35


@dataclass
class SubrouteState:
    failures: int = 0
    track: list[tuple[float, float]] = field(default_factory=list)
    error: str = ""
    finished: bool = False


@dataclass
class PatrolCheckpoint:
    """Data for one queue slot. Never retain a scheduler, loaded package or locator."""

    plan: Patrol | None = None
    custom: bool = False
    skipped: bool = False
    replay_safe: bool = True
    # Tied to this queue occurrence, independent of JSON checkpoints and temporary paths.
    strategy_id: str | None = None
    # Before the first trusted load, charge setup failures to the first attempt.
    subroutes: list[SubrouteState] = field(default_factory=lambda: [SubrouteState()])
    pending_subroutes: deque[int] = field(default_factory=lambda: deque([0]))
    completed: set[int] = field(default_factory=set)
    discoveries: Discoveries = field(default_factory=Discoveries)
    started: datetime | None = None
    elapsed: float = 0.0
    progress: Progress | None = None
    target_indices: dict[tuple[int, int], int] = field(default_factory=dict)
    reported_targets: dict[tuple[int, int], tuple[str, tuple[float, float]]] = field(default_factory=dict)

    def bind(self, plan, custom):
        if self.plan is not None:
            if (
                self.custom == custom
                and self.plan.builtin == plan.builtin
                and replace(self.plan, directory=plan.directory) == plan
            ):
                return
            self.completed.clear()
            self.discoveries = Discoveries()
            self.progress = self.started = None
            self.elapsed = 0.0
            self.target_indices.clear()
            self.reported_targets.clear()
            self.subroutes = [SubrouteState()]
        self.plan = plan
        self.custom = custom
        self.subroutes.extend(SubrouteState() for _ in plan.subroutes[1:])
        self.pending_subroutes = deque(range(1 if custom else len(plan.subroutes)))

    @property
    def tracks(self):
        if self.plan is None:
            return []
        return [(sub.area_id, state.track) for sub, state in zip(self.plan.subroutes, self.subroutes, strict=True)]

    @property
    def failed_subroutes(self):
        if self.custom:
            return ()
        return tuple((i, state.error) for i, state in enumerate(self.subroutes, 1) if state.finished and state.error)

    def finish_report(self, task, session):
        result = replace(task.progress, started=self.started, finished=datetime.now().astimezone())
        previous = self.progress
        task.progress = self.progress = result
        options = {"tracks": self.tracks, "finished": result.finished}
        targets = []
        if session is not None:
            targets = [t for area in result.plan.areas for t in session.export_area_targets(area)]
            if targets:
                options["session_targets"] = targets
        indices = self.discoveries.export_slot_state()
        old_indices, self.target_indices = self.target_indices, indices
        locations = {(t["area_id"], t["target_id"]): (t["source"], tuple(t["xz"])) for t in targets}
        reported = self.reported_targets
        tracked = set(indices.values())
        # Compare against the last written coordinates. Never reuse a transient report at termination.
        if (
            result.state == "failed"
            and result.failed_subroutes is None
            and previous is not None
            and previous.failed_subroutes is None
            and previous.report is not None
            and previous.completed == result.completed
            and indices == old_indices
            and len(previous.discoveries) == len(result.discoveries)
            and all(
                a == b or (i in tracked and a.source == b.source)
                for i, (a, b) in enumerate(zip(previous.discoveries, result.discoveries, strict=True))
            )
            and locations.keys() == reported.keys()
            and all(
                source == reported[k][0] and math.dist(xz, reported[k][1]) <= 15
                for k, (source, xz) in locations.items()
            )
        ):
            task.progress = self.progress = replace(result, report=previous.report, finished=previous.finished)
            return

        track = self.subroutes[result.subroute or 0].track
        try:
            try:
                folder = save_report(result, self.started, self.elapsed, track, **options)
            except OSError:
                if result.state != "completed":
                    raise
                task.logger.warning("Patrol report write failed, retrying in one second")
                task.executor.sleep(1)
                folder = save_report(result, self.started, self.elapsed, track, **options)
            self.reported_targets = locations
            task.progress = self.progress = replace(result, report=folder)
            task.info_set(task.tr("巡游报告"), str(folder))
        except (TaskDisabledException, FinishedException, *ROUTE_INPUT_ERRORS):
            raise
        except Exception as exc:
            # Reporting must neither replay completed actions nor mask a flight error/stop.
            task.progress = replace(task.progress, error=f"{result.error} {exc}".strip())
            task.logger.exception("Cannot save patrol report")


class _CruiseProbe:
    """One non-blocking line read at a time. No frames, input or tracking state go to the worker."""

    def __init__(self, worker, recognize):
        self.worker = worker
        self.recognize = recognize
        self.pending = None
        self.previous: tuple[FieldBadgeReading, ...] = ()
        self.seen_inner: set[int] = set()
        self.cursor = 0

    def sample(self, frame, readings, now):
        costs = [[math.dist(r.center_ref, p.center_ref) / 80 for p in self.previous] for r in readings]
        match = assign_one_to_one(costs)
        prior = {j: i for i, j in match.pairs if i not in match.ambiguous_rows}
        self.seen_inner = {prior[j] for j in self.seen_inner if j in prior} | {
            i for i, r in enumerate(readings) if r.is_inner or i in match.ambiguous_rows
        }
        self.previous = readings
        if self.pending is not None:
            future, index, started = self.pending
            current = prior.get(index)
            if not future.done():
                self.pending = future, current, started
                return readings
            self.pending = None
            text, confidence = future.result()
            distance = parse_distance_text(text)
            if (
                current is not None
                and current not in self.seen_inner
                and now - started <= 0.55
                and distance
                and confidence >= 0.85
            ):
                readings = tuple(
                    replace(r, distance_m=distance, distance_confidence=confidence) if i == current else r
                    for i, r in enumerate(readings)
                )

        eligible = [i for i, r in enumerate(readings) if i not in self.seen_inner and not r.ambiguous]
        if eligible and not any(r.distance_m is not None for r in readings):
            index = eligible[self.cursor % len(eligible)]
            self.cursor += 1
            patch = crop_distance_patch(frame, readings[index].badge)
            if patch is not None:
                self.pending = self.worker.submit(self.recognize, patch.copy()), index, now
        return readings

    def finish(self, exc_type, exc, traceback):
        # Called after releasing movement keys, even for the final unsampled patch.
        if exc_type is None and self.pending is not None:
            self.pending[0].result()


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
    arrival_radius = 6.0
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
        self.discoveries = Discoveries()
        self._next_scan = self._next_switch = 0.0
        self._shiny_evidence: _ShinyScan | None = None
        self._shiny_confirmation = ShinyConfirmation()
        self._capture_source = None
        self._slot = 1
        self._switch_requested_at = None
        self._speed = self._flight_setting(plan.subroutes[0], "cruise_speed") if plan.builtin else self.cruise_speed
        self._lifting_until = None
        self._arrived = False
        self._speed_sample = None
        self._last_publish = -math.inf
        self._started = None
        self.checkpoint = PatrolCheckpoint()
        self._replaying = set()
        self.target_session: PatrolTargetSession | None = None
        self._calibrating = False
        self._cruise_paused = False
        self._switch_until = 0.0
        self._hint_side: BadgePlacement | None = None
        self._urgent_side: BadgePlacement | None = None
        self._probe: _CruiseProbe | None = None
        self._stationary_scan: _ShinyScan | None = None

    @property
    def active_calibration(self):
        return self.target_session is not None

    def _current_subroute(self):
        return self.plan.subroutes[self.subroute if self.subroute is not None else 0]

    def _seconds(self):
        return self.task.active_time() - self._started

    @property
    def tracks(self):
        return self.checkpoint.tracks

    def _flight_setting(self, sub, key):
        default = getattr(self, key)
        if not self.plan.builtin:
            return default
        return sub.options.get(key, self.plan.options.get(key, default))

    def _launch(self, sub):
        return self._flight_setting(sub, "launch_height") if sub.start_height is None else sub.start_height

    def _lift_for(self, sub, height):
        return abs(height) / self._flight_setting(sub, "ascent_speed" if height > 0 else "descent_speed")

    def lift_seconds(self, height):
        return self._lift_for(self._current_subroute(), height)

    def remaining_seconds(self):
        seconds = 0.0
        if self._lifting_until is not None:
            seconds = max(0.0, self._lifting_until - self.task.active_time())
        offset = 0
        for sub_index, sub in enumerate(self.plan.subroutes):
            first = offset
            offset += len(sub.points)
            if self.checkpoint.plan is not None and self.checkpoint.subroutes[sub_index].finished:
                continue
            # Deferred routes start from the waypoint, including all relative lifts already flown.
            flying = sub_index == self.subroute and self.position is not None
            here = self.position if flying else sub.origin
            # Keep script overrides of lift_seconds(height), including their original signature.
            lift = partial(self._lift_for, sub) if self.plan.builtin else self.lift_seconds
            speed = self._speed if flying or not self.plan.builtin else self._flight_setting(sub, "cruise_speed")
            if not flying:
                seconds += lift(self._launch(sub))
            for index, point in enumerate(sub.points, first):
                if flying and (
                    (index in self.completed and index not in self._replaying)
                    or (index == self.segment and self._arrived)
                ):
                    continue
                seconds += math.dist(here, point.xz) / speed
                seconds += lift(point.height)
                here = point.xz
        return seconds

    def _publish(self, state="running", error=""):
        self.task.progress = Progress(
            plan=self.plan,
            state=state,
            segment=self.segment,
            completed=frozenset(self.completed),
            position=self.position,
            discoveries=tuple(self.discoveries.items),
            remaining=self.remaining_seconds() if state == "running" else None,
            error=error,
            subroute=self.subroute,
            started=self.checkpoint.started,
        )
        self._last_publish = self.task.active_time()

    def execute(self, *, queue_directory=None):
        if self._started is not None or not self.plan.runnable:
            raise ValueError("Expected a fresh scheduler and at least one patrol point in each subroute")
        if not all(math.isfinite(v) and v > 0 for v in (self.ascent_speed, self.descent_speed, self.cruise_speed)):
            raise ValueError("Patrol speeds must be positive")
        if not math.isfinite(self.arrival_radius) or self.arrival_radius <= 0:
            raise ValueError("Patrol arrival radius must be positive")
        checkpoint = self.checkpoint
        queued = queue_directory is not None
        snapshot = replace(self.plan, directory=queue_directory) if queued else self.plan
        checkpoint.bind(snapshot, type(self).run is not PatrolScheduler.run)
        checkpoint.replay_safe = (
            builtin_strategy("patrol").retry_safe
            if self.plan.builtin and type(self) is PatrolScheduler
            else vars(type(self)).get("queue_replay_safe") is True
        )
        if checkpoint.custom:
            checkpoint.completed.clear()
            for state in checkpoint.subroutes:
                state.track.clear()
        self.completed = checkpoint.completed
        self.discoveries = checkpoint.discoveries
        if checkpoint.started is None:
            checkpoint.started = datetime.now().astimezone()
        # Keep the shared downloads alive through report rendering, without waiting on them.
        catalog = map_catalog()
        self._map_requests = tuple(request_map(catalog[area_id]) for area_id in self.plan.areas)
        self._started = self.task.active_time() - checkpoint.elapsed
        self._publish("starting")
        last = not queued or len(checkpoint.pending_subroutes) == 1
        try:
            if queued and not checkpoint.custom:
                self.run_subroute(checkpoint.pending_subroutes[0])
            else:
                self.run()
            if (
                last
                and not checkpoint.skipped
                and not checkpoint.custom
                and self.active_calibration
                and self.locator is not None
            ):
                self._calibrate()
        except (TaskDisabledException, FinishedException, *ROUTE_INPUT_ERRORS) as exc:
            self._publish("stopped", str(exc))
            raise
        except Exception as exc:
            self._publish("failed", str(exc))
            raise
        else:
            self.segment = None
            if not queued and not checkpoint.skipped:
                checkpoint.subroutes[-1].finished = True
                checkpoint.pending_subroutes.clear()
            if checkpoint.skipped:
                self._publish("stopped")
            elif last:
                self._publish("failed" if checkpoint.failed_subroutes else "completed")
            else:
                self._publish()
        finally:
            checkpoint.elapsed = self._seconds()
            if not queued:
                checkpoint.finish_report(self.task, self.target_session)

    def run(self):
        checkpoint = self.checkpoint
        if checkpoint.plan is None:
            checkpoint.bind(self.plan, type(self).run is not PatrolScheduler.run)
        # The last flight remains pending until the final calibration succeeds.
        pending = checkpoint.pending_subroutes
        indices = range(len(self.plan.subroutes)) if checkpoint.custom else tuple(pending)
        for index in indices:
            self.run_subroute(index)
            if checkpoint.skipped:
                return
            if not checkpoint.custom and len(pending) > 1:
                pending.popleft()
                checkpoint.subroutes[index].finished = True

    def run_subroute(self, subroute_index):
        first = self.plan.subroute_offset(subroute_index)
        indices = range(first, first + len(self.plan.subroutes[subroute_index].points))
        self._replaying = set() if self.checkpoint.custom else self.completed.intersection(indices)
        ctx = vars(self.task).get("queue_context") if not self.checkpoint.custom else None
        self.go_to_start(subroute_index)
        for index in indices:
            self.go_to_point(index)
            if ctx is not None:
                # Only a manual skip can interrupt a package. Its checkpoint stays
                # on the host so no flight state or screenshots reach the UI copy.
                ctx.progress()
                if ctx.should_yield(allow_preemption=False):
                    self.checkpoint.skipped = True
                    return

    def _select_subroute(self, subroute):
        self._shiny_confirmation = ShinyConfirmation()
        self._capture_source = None
        sub = self.plan.subroutes[subroute]
        if self.checkpoint.plan is None:
            self.checkpoint.bind(self.plan, type(self).run is not PatrolScheduler.run)
        self._hint_side = self._urgent_side = None
        self.subroute = subroute
        self.position = self.segment = self.locator = None
        if self.plan.builtin:
            self._speed = self._flight_setting(sub, "cruise_speed")
        self._speed_sample = None
        self._arrived = False
        self.track = self.checkpoint.subroutes[subroute].track
        self.track.clear()
        if self.target_session is not None:
            self.target_session.mark_session_reloaded()
        self._publish("starting")
        if len(self.plan.subroutes) > 1:
            label = sub.name or self.task.tr(sub.area.waypoint(sub.waypoint_id).name)
            self.task.info_set(self.task.tr("子路线"), f"{subroute + 1}/{len(self.plan.subroutes)} · {label}")
        return sub

    def _start_tracking(self, sub, here):
        self.position = here
        self.locator = _TrackingLocator(sub.area, here, self.observe)
        self.track.append(here)
        self._publish()

    def go_to_start(self, subroute: int = 0):
        sub = self._select_subroute(subroute)
        self._start_tracking(sub, self._teleport(sub))
        if not self.task._set_mounted(True):
            raise RouteNavigationError(self.task.tr("未能确认骑乘状态。"))
        self.task._ensure_airborne()
        self._confirm_rest()
        self.change_height(self._launch(sub))
        if self.active_calibration:
            self._calibrate()

    def _teleport(self, sub):
        try:
            return self._teleport_once(sub)
        except (MapLockedError, WaypointLockedError):
            raise
        except MapUnavailableError as exc:
            self._check_control()
            self.task.logger.warning(f"Retrying patrol teleport to {sub.waypoint_id}: {exc}")
            self.task.sleep(0.5)
            self._check_control()
            return self._teleport_once(sub)

    def _teleport_once(self, sub):
        try:
            arrival = self.task.teleport_to(sub.area_id, sub.waypoint_id)
        except (MapLocalizationError, MapArrivalTimeout) as exc:
            # A slow HUD or stacked icons can hide a successful teleport.
            # Keep the spawn check independent of the patrol point radius.
            self._check_control()
            self.task._return_map_hud()
            try:
                here = self.task._resting_position(MinimapLocator(sub.area, sub.origin))
            except RouteFocusError:
                raise
            except RouteNavigationError as check:
                raise exc from check
            if math.dist(here, sub.origin) > 3:
                raise
            return here
        if arrival.area_id != sub.area_id:
            raise RouteNavigationError(self.task.tr("地图与巡游路线不符。"))
        return arrival.x, arrival.z

    def _can_move(self):
        return not self.task.paused and self.task._can_drive()

    def _check_control(self):
        self.task.executor.check_enabled()
        if not self._can_move():
            if self.task._handle_drive_blocked() is True and self._can_move():
                return
            raise RouteFocusError(self.task.tr("游戏窗口已失去焦点。"))

    def _movement_keys(self):
        return RouteKeys(
            self.task.executor.interaction, self._can_move, on_blocked=getattr(self.task, "_handle_drive_blocked", None)
        )

    def _confirm_rest(self):
        # Never retry a movement from the last fix before a stall or HUD loss.
        try:
            return self.task._resting_position(self.locator)
        except RouteFocusError:
            raise
        except RouteNavigationError:
            self._check_control()
            return self.task._resting_position(self.locator)

    def _brake_glide(self, locator):
        """After an early exit from steering, brake only motion measured on fresh frames."""
        anchor = None
        since = self.task.active_time()
        self._next_switch = max(self._next_switch, since + 1.5)
        for frame in self.task.loop(time_out=1.5, raise_if_time_out=False):
            self._check_control()
            here = locator.locate(frame)
            now = self.task.active_time()
            if here is None or anchor is None or now - since > 0.5:
                anchor, since = here, now
                continue
            elapsed = now - since
            if elapsed < 0.18:
                continue
            distance = math.dist(here, anchor)
            if distance < max(0.65, 2.2 * elapsed):
                return
            camera = minimap_heading(frame, camera=True)
            if camera is None or distance > 24 * elapsed:
                anchor, since = here, now
                continue
            reverse = math.degrees(math.atan2(anchor[0] - here[0], anchor[1] - here[1]))
            relative = reverse - camera + locator.area.projection.rotation_deg
            self._check_control()
            with self._movement_keys() as keys:
                keys.set(*DIRECTIONS[round(relative / 45) % 8], max_hold=0.18)
                self.task.sleep(0.18)
            return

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
        if self.active_calibration:
            self._calibrate()
        self._publish()
        # Relative height changes still require the approach and lift of earlier points.
        if index not in self._replaying:
            self.on_point(index, point)
        self._replaying.discard(index)
        self.completed.add(index)
        self.segment = None
        self._publish()

    def approach(self, point):
        """Fly to the horizontal target and confirm the resting position before any lift."""
        locator = self.locator
        if locator is None:
            raise ValueError("Start the patrol before approaching a point")
        target = point.xz
        climbed = False
        realign = False
        nudge_speed = None
        with self._movement_keys() as keys:
            for attempt in range(3):
                self._check_control()
                failure = None
                if math.dist(locator.position, target) > max(8, self.arrival_radius):
                    try:
                        self._cruise(locator, target, keys)
                    except ROUTE_INPUT_ERRORS:
                        raise
                    except RouteNavigationError as exc:
                        # A calibration pause turned the camera. Do not reissue
                        # the leg after an unconfirmed realignment or lost fix.
                        if self._cruise_paused and not isinstance(exc, RoutePathBlocked):
                            raise
                        failure = exc
                    self._check_control()
                    if failure is not None:
                        self._brake_glide(locator)
                here = self._confirm_rest()
                self._check_control()
                distance = math.dist(here, target)
                if distance <= self.arrival_radius:
                    return
                if failure is None:
                    break
                if attempt == 2:
                    raise failure
                self.task.logger.warning(f"Retrying patrol approach {attempt + 1}/2 from {here}: {failure}")
                if isinstance(failure, RoutePathBlocked) and not climbed:
                    self.change_height(8)
                    climbed = True

            # Once stationary, close the remaining gap with short corrections.
            for attempt in range(_MAX_CORRECTIONS):
                self._check_control()
                held_seconds = self._nudge_towards(locator, here, target, keys, realign=realign, speed=nudge_speed)
                stopped = self._confirm_rest()
                remaining = math.dist(stopped, target)
                self.task.logger.debug(
                    f"Patrol approach {attempt + 1}: {distance:.2f} m before, {remaining:.2f} m settled"
                )
                if remaining <= self.arrival_radius:
                    return
                realign = remaining >= distance - _POSITION_TOLERANCE
                travelled = math.dist(here, stopped)
                if held_seconds > 0 and travelled > _POSITION_TOLERANCE:
                    nudge_speed = min(35.0, max(2.5, travelled / held_seconds))
                here, distance = stopped, remaining
        raise RouteNavigationError(self.task.tr("停稳后偏离巡游途径点。"))

    def _cruise(self, locator, target, keys):
        here = locator.position
        self._cruise_paused = False
        with ExitStack() as stack:
            options = {}
            if (
                self.active_calibration
                and type(self).run is PatrolScheduler.run
                and type(self).approach is PatrolScheduler.approach
                and self.segment is not None
                and math.dist(here, target) > 60
            ):
                worker = stack.enter_context(ThreadPoolExecutor(max_workers=1, thread_name_prefix="patrol-distance"))
                self._probe = _CruiseProbe(worker, make_ocr_recognizer(self.task.executor))
                stack.push(self._probe.finish)
                stack.callback(setattr, self, "_probe", None)
                stack.callback(setattr, self, "_urgent_side", None)
                self._urgent_side = None
                options["cruise_pause"] = self._pause_cruise
            try:
                self.task._follow_line(
                    locator,
                    [RoutePose(here, True), RoutePose(target, True)],
                    keys,
                    FlightControl(),
                    align_departure=True,
                    stop_at_end=True,
                    coast_seconds=self.coast_seconds,
                    arrival_radius=self.arrival_radius,
                    **options,
                )
            finally:
                # Never wait for a pending distance OCR while a movement key is held.
                keys.set()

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
        if distance <= self.arrival_radius:
            return 0.0
        # Leave room for movement after key-up. A frame showing divergence ends the pulse early.
        speed_estimate = (
            max(10.0, self._flight_setting(self._current_subroute(), "cruise_speed")) if speed is None else speed
        )
        duration = min(0.30 if speed is None else 0.60, max(0.075, distance / (2 * speed_estimate)))
        release_distance = max(self.arrival_radius, distance / 2)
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
                if not self._can_move():
                    keys.set()
                    self._check_control()
                    break
                if here is None:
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
        try:
            with self._movement_keys() as keys:
                for attempt in range(2):
                    self._lifting_until = self.task.active_time() + seconds
                    keys.set(key, max_hold=seconds)
                    if key not in keys.held and self._can_move():
                        self._lifting_until = self.task.active_time() + seconds
                        keys.set(key, max_hold=seconds)
                    if key not in keys.held:
                        raise RouteFocusError(self.task.tr("游戏窗口已失去焦点。"))
                    for frame in self.task.loop(time_out=seconds, raise_if_time_out=False):
                        here = self.locator.locate(frame)
                        remaining = self._lifting_until - self.task.active_time()
                        lost = here is None
                        if lost and not attempt:
                            # Release immediately. Time spent acquiring a new fix isn't lift time.
                            keys.set()
                            self._check_control()
                            here = self.task._resting_position(self.locator)
                        if not self._can_move():
                            keys.set()
                            self._check_control()
                            continue
                        if here is None or math.dist(anchor, here) > 3.2:
                            raise RouteNavigationError(self.task.tr("升降时无法确认原地位置。"))
                        if remaining <= 0:
                            return
                        if lost:
                            seconds = remaining
                            break
                        keys.set(key, max_hold=remaining)
                    else:
                        return
        finally:
            self._lifting_until = None

    def _camera_world(self, frame):
        heading = minimap_heading(frame, camera=True) if frame is not None else None
        return (
            None
            if heading is None
            else camera_world_heading(heading, self._current_subroute().area.projection.rotation_deg)
        )

    def _record_target(self, target, scan=None):
        session = self.target_session
        if session is None:
            return
        bearing = None
        if target.source is TargetSource.SIGHTING and target.last_bearing_deg is not None:
            bearing = (target.last_bearing_deg + self._current_subroute().area.projection.rotation_deg) % 360
        found = self.discoveries.upsert_target(
            target,
            self.segment + 1 if self.segment is not None else 0,
            self._seconds(),
            subroute=(self.subroute or 0) + 1,
            report=session.claim_report(target),
            bearing=bearing,
        )
        if found:
            if scan is not None and not scan.saved:
                scan.saved = True
                self.task.screenshot("shiny/patrol", frame=draw_shiny_badges(scan.frame, scan.badges))
            self._notify_discovery(found)

    def _observe_badges(self, scan, position, now):
        session = self.target_session
        if session is None or self.locator is None:
            return
        tracker = session.tracker(self._current_subroute().area_id)
        tracker.age_hud(now)
        scan.badges = tuple(patrol_badges(scan.frame))
        fixes, rim = [], []
        for badge in scan.badges:
            if badge.minimap:
                ear = badge.right_ear()
                xz, source = marker_position(self.locator, *ear)
                if source == "minimap":
                    fixes.append(xz)
                else:
                    rim.append(camera_world_heading(marker_bearing(*ear), self.locator.area.projection.rotation_deg))
        if fixes or rim:
            assoc = tracker.associate_frame(position, None, (), fixes, seconds=now)
            known = dict(assoc.matched_minimap)
            occupied = set()
            for i, xz in enumerate(fixes):
                target = tracker.register_minimap_fix(xz, now, target_id=known.get(i))
                occupied.add(target.target_id)
                self._record_target(target, scan)
            for target in tracker.register_rim_sightings(position, rim, now, occupied):
                self._record_target(target, scan)
        if self._calibrating:
            self._stationary_scan = scan
            return
        readings = read_field_badge_readings(scan.frame, scan.badges, read_distance=False)
        remaining = None
        if self._probe is not None and self.segment is not None and self._lifting_until is None:
            remaining = math.dist(position, self.plan.points[self.segment].xz)
            if remaining > 60:
                readings = self._probe.sample(scan.frame, readings, now)
        if not readings:
            return
        camera = self._camera_world(scan.frame)
        assoc = tracker.associate_frame(position, camera, readings, distance_to_next_waypoint=remaining)
        for _, target_id in assoc.matched_field:
            target = tracker.get(target_id)
            if target is not None:
                target.last_seen = now
                target.activity = HudActivity.ACTIVE
        unknown = assoc.unmatched_field + assoc.ambiguous_field
        if unknown:
            self._hint_side = readings[unknown[0]].placement
        self._urgent_side = assoc.urgent_calibration_side

    def _pause_cruise(self, here, keys):
        if (
            self._probe is None
            or self._urgent_side is None
            or self.segment is None
            or self._lifting_until is not None
            or self._calibrating
            or not self.active_calibration
            or keys.held != {"w"}
            or not self._can_move()
            or self.task.active_time() < self._switch_until
            or math.dist(here, self.plan.points[self.segment].xz) <= 60
        ):
            return False
        side = self._urgent_side
        self._urgent_side = self._probe = None
        keys.set()  # Release failure must unwind through RouteKeys and recovery before any camera input.
        self._cruise_paused = True
        self._calibrate(hint_side=side, brake=True)
        return True

    def _calibrate(self, *, hint_side=None, brake=False):
        session, locator = self.target_session, self.locator
        if session is None or locator is None or self._calibrating or self._lifting_until is not None:
            return
        tracker = session.tracker(self._current_subroute().area_id)
        recognize = make_ocr_recognizer(self.task.executor)

        def read(frame):
            scan = self._stationary_scan
            if scan is None or scan.frame is not frame:
                scan = _ShinyScan(frame)
                self._observe_badges(scan, locator.position, self.task.active_time())
            return read_field_badge_readings(frame, scan.badges, recognize)

        self._calibrating = True
        measuring = self._speed_sample is not None
        self._speed_sample = None
        try:
            wait = self._switch_until - self.task.active_time()
            if wait > 0:
                self.wait(wait)
            self._check_control()
            if brake:
                self.task._resting_position(locator)
            calibrator = StationaryCalibrator(
                loop=self.task.loop,
                locate=locator.locate,
                camera_world_heading=self._camera_world,
                turn_camera=lambda dx: self.task._route_turn(dx, 0),
                can_move=self._can_move,
                active_time=self.task.active_time,
                read_field_badges=read,
                geom=tracker.geom,
            )
            result = calibrator.calibrate(tracker, hint_side=hint_side or self._hint_side)
            for target in result.updated_targets:
                self._record_target(target, self._stationary_scan)
            if result.aborted_reason == "location_lost":
                raise RouteNavigationError(self.task.tr("小地图定位中断超过 3 秒，已停止移动。"))
            if result.aborted_reason in ("cannot_move", "turn_failed"):
                self._check_control()
                raise RouteFocusError(self.task.tr("游戏窗口已失去焦点。"))
            if result.completed_early or result.coverage_deg >= 345:
                self._hint_side = None
        finally:
            self._calibrating = False
            self._stationary_scan = None
            if measuring and self.segment is not None:
                self._speed_sample = (
                    self.task.active_time(),
                    math.dist(locator.position, self.plan.points[self.segment].xz),
                )

    def observe(self, frame, position):
        method = self.task.executor.method
        stream = getattr(method, "stream_frame_id", None)
        source = (id(method), stream[0] if isinstance(stream, tuple) and stream else None)
        if self._capture_source is not None and source != self._capture_source:
            # A new stream invalidates sampled headings, distance votes and
            # steering fixes. Unwind the flight before accepting another input.
            self._shiny_confirmation = ShinyConfirmation()
            self._stationary_scan = self._shiny_evidence = None
            self._probe = self._hint_side = self._urgent_side = None
            if self.target_session is not None:
                self.target_session.mark_session_reloaded()
            raise RouteNavigationError(self.task.tr("未能获取游戏画面，请重试。"))
        self._capture_source = source
        self.position = position
        if not self.track or math.dist(position, self.track[-1]) >= 0.8:
            self.track.append(position)
        now = self.task.active_time()
        self._urgent_side = None
        self._stationary_scan = None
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
                if self.active_calibration:
                    self._observe_badges(self._shiny_evidence, position, now)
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
        if self.active_calibration and self._shiny_evidence is not None:
            # The raw scan already handled standard badges. All custom yields still go to mark().
            return
        badges = self._shiny_confirmation.scan(frame, self.task.executor.method)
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
            self._notify_discovery(found)

    def _notify_discovery(self, found):
        self._publish()
        self.task.info_set(self.task.tr("特殊奇波"), len(self.discoveries.items))
        self.on_discovery(found)

    def on_frame(self, frame):
        """Called on located frames. Keep this short so steering can renew held keys."""
        # During the switch animation the game can miss movement key-up. Leave a
        # clear window for braking and vertical inputs (including Ctrl to descend).
        if (
            self._calibrating
            or self._urgent_side is not None
            or self._lifting_until is not None
            or self.segment is None
            or self.position is None
        ):
            return
        if not self._arrived and math.dist(self.position, self.plan.points[self.segment].xz) < 12:
            return
        sub = self._current_subroute()
        interval = sub.options.get("switch_interval", self.plan.options.get("switch_interval", self.switch_interval))
        now = self.task.active_time()
        if interval <= 0 or now < self._next_switch:
            return
        visible, current, count = TeamManager.team_state(frame)
        if not visible or count < 2:
            return
        if self._slot > count:
            self._slot = 1
        if current + 1 == self._slot:
            self._slot = self._slot % count + 1
            started = self._switch_requested_at
            self._switch_requested_at = None
            self._next_switch = (now if started is None else started) + interval
            if now < self._next_switch:
                return
        # Do not advance the rotation until the HUD confirms the selected slot.
        self.task.send_key(str(self._slot), down_time=0.045)
        self._switch_requested_at = now
        self._switch_until = now + 0.8
        self._next_switch = now + min(0.6, interval)

    def on_point(self, index, point):
        """Called after arrival and the configured height change."""

    def on_discovery(self, discovery):
        """Called for a new discovery or a refined location."""
