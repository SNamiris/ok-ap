"""自然停稳点视锥闭环水平归中与有条件定向/补扫器（适配云游戏高延迟）。

设计要点：
1. 仅在坐骑已停稳、移动键全部释放的状态下调用，绝不在飞行途中直接抢占鼠标。
2. 全程闭环使用实际观测到的相机世界朝向（minimap_heading(camera=True) - rotation_deg），
   绝不使用开环鼠标增量生成正式坐标。
3. 跨步观测合簇严格使用全局一对一匹配，满足「同帧独立浮标绝不合并」「无链式合并」不变式。
4. 支持严谨早停条件、总时间预算、EDGE_TOP/EDGE_BOTTOM 退路与随时响应暂停/取消/失焦。
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace

import numpy as np

from src.patrol.distance_reader import BadgePlacement, FieldBadgeReading, consensus_distance
from src.patrol.target_tracker import (
    AreaTargetTracker,
    CameraGeometry,
    FieldObservation,
    TrackedTarget,
    assign_one_to_one,
    circular_mean_deg,
    project_polar_xz,
    screen_horizontal_offset_deg,
    wrap180,
)


@dataclass(frozen=True)
class CalibratorConfig:
    """停稳点闭环定标参数。"""

    max_duration_s: float = 6.0  # 单次停稳点总时间预算（超时保留未解候选至下一停稳点）
    turn_timeout_s: float = 1.4  # 单步转向稳定超时（兼容云游戏 300ms+ 延迟）
    settle_stable_frames: int = 2  # 转向后连续角度稳定帧数
    center_tolerance_px: float = 42.0  # 960x540 下认为“已归中”的水平偏移容差（约 +-3.7°）
    step_overlap_ratio: float = 0.70  # 扫视步长 = 0.7 * 安全内区总宽度（留足重叠余量）
    mouse_gain_px_per_deg: float = 8.5  # 对齐 navigation.py:_face_departure 的水平鼠标增益
    max_turn_px: int = 460
    max_missing_location_s: float = 3.0


@dataclass(frozen=True)
class CalibrationOutcome:
    """单次停稳点定标结果摘要。"""

    updated_targets: tuple[TrackedTarget, ...]
    steps_taken: int
    coverage_deg: int
    completed_early: bool
    aborted_reason: str = ""
    vertical_edge_unresolved: bool = False


class CoveredArcs:
    """以 1° 精度追踪本次停稳扫视实际观测覆盖的世界方位角区。"""

    def __init__(self) -> None:
        self._covered = [False] * 360

    def mark(self, center_deg: float, half_width_deg: float) -> None:
        half = max(1, math.floor(half_width_deg))
        center = round(center_deg) % 360
        for offset in range(-half, half + 1):
            self._covered[(center + offset) % 360] = True

    @property
    def covered_degrees(self) -> int:
        return sum(self._covered)

    def is_full(self, *, min_degrees: int = 345) -> bool:
        return self.covered_degrees >= min_degrees

    def next_target_deg(self, current_deg: float, direction: int, step_deg: float) -> float | None:
        """沿 direction (+1 顺时针 / -1 逆时针) 寻找最近的未覆盖目标角。"""
        if self.is_full():
            return None
        cur = round(current_deg) % 360
        step = max(15, round(step_deg))
        # 先探测目标步进角附近是否未覆盖，否则搜索整圆首个未覆盖点。
        for probe in range(step, 360, max(10, step // 2)):
            cand = (cur + direction * probe) % 360
            if not self._covered[cand]:
                return float(cand)
        for offset in range(1, 360):
            cand = (cur + direction * offset) % 360
            if not self._covered[cand]:
                return float(cand)
        return None


def _merge_step_observations(
    clusters: list[list[FieldObservation]],
    step_obs: Sequence[FieldObservation],
) -> None:
    """把同一步内的多个互斥安全内区观测一对一并入扫视簇，杜绝同帧合并与链式合并。"""
    if not step_obs:
        return
    if not clusters:
        for obs in step_obs:
            clusters.append([obs])
        return

    costs: list[list[float]] = []
    for obs in step_obs:
        row = []
        for cluster in clusters:
            ref_bearing = circular_mean_deg([c.world_bearing_deg for c in cluster])
            ref_dist = sorted(c.hud_distance_m for c in cluster)[len(cluster) // 2]
            ang_diff = abs(wrap180(obs.world_bearing_deg - ref_bearing))
            dist_diff = abs(obs.hud_distance_m - ref_dist)
            dist_tol = max(12.0, 0.06 * ref_dist)
            ang_tol = 6.5
            if ang_diff <= ang_tol and dist_diff <= dist_tol:
                row.append(0.5 * (ang_diff / ang_tol) + 0.5 * (dist_diff / dist_tol))
            else:
                row.append(1e12)
        costs.append(row)

    assign = assign_one_to_one(costs)
    for r, c in assign.pairs:
        if r not in assign.ambiguous_rows:
            clusters[c].append(step_obs[r])
    for r in assign.unmatched_rows:
        if r not in assign.ambiguous_rows:
            clusters.append([step_obs[r]])


def _consolidate_cluster(cluster: Sequence[FieldObservation], player_xz: tuple[float, float]) -> FieldObservation:
    """将一个扫视簇的多次观测收敛为单条稳健观测（圆周角中位数 + 距离中位数）。"""
    if len(cluster) == 1:
        return cluster[0]
    inner = [c for c in cluster if not c.bottom_bound]
    cluster = inner or cluster
    centered_obs = [c for c in cluster if c.centered]
    pool = centered_obs if centered_obs else cluster
    bearing = circular_mean_deg([c.world_bearing_deg for c in pool])
    hud_d = sorted(c.hud_distance_m for c in pool)[len(pool) // 2]
    horiz_d = sorted(c.horizontal_distance_m for c in pool)[len(pool) // 2]
    return FieldObservation(
        player_xz=player_xz,
        world_bearing_deg=bearing,
        hud_distance_m=hud_d,
        horizontal_distance_m=horiz_d,
        estimated_xz=project_polar_xz(player_xz, bearing, horiz_d),
        centered=bool(centered_obs),
        seconds=pool[-1].seconds,
        bottom_bound=not inner,
    )


@dataclass(frozen=True)
class _View:
    camera: float
    position: tuple[float, float]
    readings: tuple[FieldBadgeReading, ...]


def _distance_consensus(samples: list[tuple[FieldBadgeReading, ...]]) -> tuple[FieldBadgeReading, ...]:
    """按位置一对一配对，检测器交换输出顺序或漏掉一只时也不串读。"""
    latest = samples[-1]
    votes = [[r.distance_m] if r.distance_m is not None and not r.ambiguous else [] for r in latest]
    for previous in samples[:-1]:
        costs = [
            [math.dist(r.center_ref, p.center_ref) / 8 if r.placement == p.placement else math.inf for p in previous]
            for r in latest
        ]
        match = assign_one_to_one(costs)
        for i, j in match.pairs:
            old = previous[j]
            if i not in match.ambiguous_rows and not old.ambiguous and old.distance_m is not None:
                votes[i].append(old.distance_m)
    return tuple(
        replace(r, distance_m=None if r.ambiguous else consensus_distance(v))
        for r, v in zip(latest, votes, strict=True)
    )


def _front_bottom_bearings(previous: _View | None, current: _View) -> dict[int, float]:
    """只接受实测转向与 u 位移反号、且夹住中心线的底边轨迹。反向移动是背后翻转。"""
    if previous is None:
        return {}
    turn = wrap180(current.camera - previous.camera)
    if not 3 <= abs(turn) <= 40:
        return {}
    before = [r for r in previous.readings if r.placement is BadgePlacement.EDGE_BOTTOM and r.distance_m is not None]
    after = [
        (i, r)
        for i, r in enumerate(current.readings)
        if r.placement is BadgePlacement.EDGE_BOTTOM and r.distance_m is not None
    ]
    costs = [[abs((r.distance_m or 0) - (p.distance_m or 0)) / 6 for p in before] for _, r in after]
    match = assign_one_to_one(costs)
    bearings = {}
    for i, j in match.pairs:
        if i in match.ambiguous_rows:
            continue
        idx, reading = after[i]
        u0 = before[j].center_ref[0] - 480
        u1 = reading.center_ref[0] - 480
        if (u1 - u0) * turn >= 0 or abs(u1 - u0) < 5:
            continue
        if u0 * u1 <= 0 or min(abs(u0), abs(u1)) <= 10:
            # 用实测的两个视锥方向插值；贴边像素不服从针孔模型。
            fraction = max(0.0, min(1.0, u0 / (u0 - u1)))
            bearings[idx] = (previous.camera + fraction * turn) % 360
    return bearings


class StationaryCalibrator:
    """所有取帧、转向反馈和静止采样共享任务的暂停感知循环。"""

    def __init__(
        self,
        *,
        loop: Callable,
        locate: Callable[[np.ndarray], tuple[float, float] | None],
        camera_world_heading: Callable[[np.ndarray], float | None],
        turn_camera: Callable[[int], bool],
        can_move: Callable[[], bool],
        active_time: Callable[[], float],
        read_field_badges: Callable[[np.ndarray], tuple[FieldBadgeReading, ...]],
        geom: CameraGeometry | None = None,
        config: CalibratorConfig | None = None,
    ):
        self._loop = loop
        self._locate = locate
        self._camera_heading = camera_world_heading
        self._turn_camera = turn_camera
        self._can_move = can_move
        self._active_time = active_time
        self._read_field_badges = read_field_badges
        self.geom = geom or CameraGeometry()
        self.config = config or CalibratorConfig()

    def calibrate(
        self,
        tracker: AreaTargetTracker,
        *,
        hint_side: BadgePlacement | None = None,
    ) -> CalibrationOutcome:
        clusters: list[list[FieldObservation]] = []
        try:
            outcome = self._scan(tracker, hint_side, clusters)
        finally:
            # Even an interrupted turn must not discard earlier, independently confirmed views.
            # Use only stored observations here. No frame, clock, callbacks or input during unwind.
            consolidated = [_consolidate_cluster(c, c[-1].player_xz) for c in clusters]
            updated = tracker.apply_field_observations(consolidated, max((c[-1].seconds for c in clusters), default=0))
        return replace(outcome, updated_targets=updated)

    def _scan(self, tracker, hint_side, clusters) -> CalibrationOutcome:
        cfg = self.config
        started = last_fix = self._active_time()
        deadline = started + cfg.max_duration_s
        arcs = CoveredArcs()
        samples: list[tuple[FieldBadgeReading, ...]] = []
        seen_frames: set[int] = set()
        previous: _View | None = None
        stable: float | None = None
        stable_count = 0
        goal: float | None = None
        commanded_from: float | None = None
        turn_deadline = deadline
        direction = -1 if hint_side is BadgePlacement.EDGE_LEFT else 1
        step = 2 * self.geom.inner_half_fov_deg * cfg.step_overlap_ratio
        steps = peak_count = 0
        centered_once = probed_bottom = early = vertical = False
        reason = ""
        checked_missing_cone = False
        if not self._can_move():
            return CalibrationOutcome((), 0, 0, False, aborted_reason="cannot_move")

        for frame in self._loop(time_out=cfg.max_duration_s, raise_if_time_out=False):
            now = self._active_time()
            if not self._can_move():
                reason = "cannot_move"
                break
            if now >= deadline:
                break
            position = self._locate(frame) if frame is not None else None
            if frame is None or position is None:
                if now - last_fix >= cfg.max_missing_location_s:
                    reason = "location_lost"
                    break
                continue
            last_fix = now
            if goal is not None and now >= turn_deadline:
                reason = "turn_timeout"
                break
            camera = self._camera_heading(frame)
            if camera is None:
                if previous is None and hint_side is None and not checked_missing_cone:
                    checked_missing_cone = True
                    if not self._read_field_badges(frame):
                        early = True
                        break
                continue
            # 云端可重复返回相同内容的不同数组，不能把同一张截图算作两次独立读数。
            fingerprint = hash(frame[::4, ::4].tobytes())
            if fingerprint in seen_frames:
                continue
            seen_frames.add(fingerprint)
            if commanded_from is not None and abs(wrap180(camera - commanded_from)) < 2:
                continue  # 等待实际转动，绝不对延迟到达的旧帧重复发命令。
            if stable is None or abs(wrap180(camera - stable)) > 1.5:
                stable = camera
                stable_count = 0
                samples.clear()
            stable_count += 1
            if goal is not None and abs(wrap180(goal - camera)) > 3:
                # 云端转动可能分几帧完成，稳定后才做下一次闭环修正。
                if stable_count < cfg.settle_stable_frames:
                    continue
                if not self._turn(camera, goal, deadline):
                    reason = "turn_failed"
                    break
                commanded_from, stable = camera, None
                samples.clear()
                continue

            readings = self._read_field_badges(frame)
            if not readings and previous is None and hint_side is None and not samples:
                early = True
                break
            samples.append(readings)
            if len(samples) < max(2, cfg.settle_stable_frames):
                continue
            agreed = _distance_consensus(samples)
            if len(samples) < 3 and (
                len(agreed) < max(map(len, samples)) or any(r.distance_m is None and not r.ambiguous for r in agreed)
            ):
                continue

            view = _View(circular_mean_deg([stable, camera]), position, agreed)
            arcs.mark(view.camera, self.geom.inner_half_fov_deg)
            peak_count = max(peak_count, len(agreed))
            association = tracker.associate_frame(position, view.camera, agreed)
            bottom = _front_bottom_bearings(previous, view)
            observations = []
            resolved = set()
            for i, reading in enumerate(agreed):
                centered = abs(reading.center_ref[0] - 480) <= cfg.center_tolerance_px
                obs = tracker.make_observation(
                    position,
                    bottom.get(i, view.camera),
                    reading,
                    self._active_time(),
                    centered=centered or i in bottom,
                    front_bottom=i in bottom,
                )
                if obs is not None:
                    observations.append(obs)
                    resolved.add(i)
            _merge_step_observations(clusters, observations)
            unknown = association.unmatched_field
            # A second baseline can refine even a recognized bottom marker. Do not re-probe
            # an already surveyed position or a minimap lock.
            refine = []
            for i, target_id in association.matched_field:
                target = tracker.get(target_id)
                bound = target.single_bound() if target else None
                if (
                    bound
                    and agreed[i].placement is BadgePlacement.EDGE_BOTTOM
                    and math.dist(position, bound.player_xz) >= 25
                ):
                    refine.append(i)
            if previous is None and any(agreed[i].placement is BadgePlacement.EDGE_LEFT for i in unknown):
                direction = -1
            unresolved = [agreed[i] for i in (*unknown, *refine) if i not in resolved]
            vertical = any(r.placement in (BadgePlacement.EDGE_TOP, BadgePlacement.EDGE_BOTTOM) for r in unresolved)
            if arcs.is_full():
                break

            goal = None
            if not centered_once:
                for i in unknown:
                    r = agreed[i]
                    if r.is_inner and abs(r.center_ref[0] - 480) > cfg.center_tolerance_px:
                        goal = view.camera + screen_horizontal_offset_deg(r.center_ref[0], self.geom)
                        centered_once = True
                        break
            if goal is None and not probed_bottom:
                for r in unresolved:
                    if r.placement is BadgePlacement.EDGE_BOTTOM and abs(r.center_ref[0] - 480) <= 100:
                        offset = r.center_ref[0] - 480
                        goal = view.camera + (
                            8 if abs(offset) <= 10 else math.copysign(max(8, abs(offset) / 5), offset)
                        )
                        probed_bottom = True
                        break
            if goal is None:
                if not unresolved and not association.ambiguous_field and len(agreed) >= peak_count:
                    early = True
                    break
                goal = arcs.next_target_deg(view.camera, direction, step)
            if goal is None or self._active_time() >= deadline:
                break
            if not self._turn(view.camera, goal, deadline):
                reason = "turn_failed"
                break
            steps += 1
            previous = view
            commanded_from, stable = view.camera, None
            samples.clear()
            turn_deadline = min(deadline, self._active_time() + cfg.turn_timeout_s)

        return CalibrationOutcome((), steps, arcs.covered_degrees, early, reason, vertical)

    def _turn(self, camera: float, goal: float, deadline: float) -> bool:
        if not self._can_move() or self._active_time() >= deadline:
            return False
        limit = self.config.max_turn_px
        dx = round(wrap180(goal - camera) * self.config.mouse_gain_px_per_deg)
        return self._turn_camera(max(-limit, min(limit, dx)))
