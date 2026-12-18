"""巡游多目标特殊奇波世界坐标跟踪器（兼容 100m/150m 与 300m/超视距全图持久）。

核心设计原则：
1. 坐标系与 ok-ap 完全对齐：世界方位角 atan2(dx, dz) 顺时针自 +Z，
   camera_world = minimap_heading(camera=True) - area.projection.rotation_deg。
2. 身份不变式：
   - 同帧独立可见的两个野外浮标绝不合并为同一个 target_id；
   - 同帧多个小地图内圈定位严格一对一升级活跃目标并锁定为 minimap；
   - 认领门限（防重复触发定标）与更新门限（写入正式坐标）严格分离；
   - 存在次优匹配歧义（如同侧等距双目标）时暂缓坐标更新，不强行错配。
3. 高低差处理（面向 <= 20m 水平精度）：
   - HUD 实测为 3D 斜距，仿真可切换到 2D 水平距；
   - 3D 斜距下使用「单点垂直像素俯角 cos(beta) 补偿 + 双点纯水平射线交会（视差 >= 15°）」双保险，
     无需三变量非线性优化即可压低大高差偏差。
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from src.patrol.distance_reader import BadgePlacement, FieldBadgeReading

_INF = 1e12


class TargetSource(StrEnum):
    MINIMAP = "minimap"
    FIELD = "field"
    SIGHTING = "sighting"


class HudActivity(StrEnum):
    ACTIVE = "active"
    HISTORICAL = "historical"


@dataclass(frozen=True)
class CameraGeometry:
    """16:9 巡航视角实测值，焦距使用 960×540 参考坐标。"""

    focal_x_ref: float = 580.0
    focal_y_ref: float = 580.0
    cruise_pitch_deg: float = 2.0  # 常规平飞/悬停俯角（向下为正）
    hud_distance_is_3d: bool = True  # True=3D欧氏斜距，False=2D水平距（Phase 0 实测确认）
    inner_half_fov_deg: float = 25.0  # 安全内区单侧可用水平视角半宽
    edge_bottom_min_pitch_deg: float = 22.0  # 底部贴边时的最小俯角下界估计


DEFAULT_GEOMETRY = CameraGeometry()


@dataclass(frozen=True)
class FieldObservation:
    """一次可用于定位或精修的高质量单点观测。"""

    player_xz: tuple[float, float]
    world_bearing_deg: float
    hud_distance_m: float
    horizontal_distance_m: float
    estimated_xz: tuple[float, float]
    centered: bool  # 是否在光轴附近采得
    seconds: float
    bottom_bound: bool = False  # 正面下方只有水平距离上界，优先用视差交点或内区观测精修。

    def distance_to_bound(self, xz: tuple[float, float]) -> float:
        """到正面下方有限射线段的距离。避免把水平距离上界误当成精确坐标。"""
        angle = math.radians(self.world_bearing_deg)
        along = (xz[0] - self.player_xz[0]) * math.sin(angle) + (xz[1] - self.player_xz[1]) * math.cos(angle)
        if along <= 0:
            return math.inf
        closest = project_polar_xz(self.player_xz, self.world_bearing_deg, min(self.horizontal_distance_m, along))
        return math.dist(xz, closest)


@dataclass
class TrackedTarget:
    """单个特殊奇波的跨帧/跨子路线持久世界身份。"""

    target_id: int
    area_id: int
    xz: tuple[float, float]
    source: TargetSource
    first_seconds: float
    last_seen: float
    activity: HudActivity = HudActivity.ACTIVE
    locked: bool = False  # 进入小地图内圈后锁定，野外浮标仅认领不再修改坐标
    observations: list[FieldObservation] = field(default_factory=list)
    min_distance_m: float | None = None
    last_bearing_deg: float | None = None

    def is_localized(self) -> bool:
        return self.source in (TargetSource.MINIMAP, TargetSource.FIELD)

    def single_bound(self) -> FieldObservation | None:
        if not self.locked and len(self.observations) == 1 and self.observations[0].bottom_bound:
            return self.observations[0]
        return None


@dataclass(frozen=True)
class FrameAssociation:
    """单帧多目标关联输出，供飞行观察器与停稳点定标器决策。"""

    matched_field: tuple[tuple[int, int], ...]  # (reading_idx, target_id)
    unmatched_field: tuple[int, ...]  # 未被任何已知目标认领的 reading_idx
    ambiguous_field: tuple[int, ...]  # 因次优歧义或重叠文字暂缓处理的 reading_idx
    matched_minimap: tuple[tuple[int, int], ...]  # (minimap_idx, target_id)
    new_minimap: tuple[int, ...]  # 需新建目标的小地图内圈下标
    urgent_calibration_side: BadgePlacement | None = None  # 150m 濒临失效时的紧急定标方向


@dataclass(frozen=True)
class AssignmentResult:
    pairs: tuple[tuple[int, int], ...]  # (row, col)
    unmatched_rows: tuple[int, ...]
    total_cost: float
    second_best_cost: float | None
    ambiguous_rows: frozenset[int] = frozenset()

    @property
    def margin(self) -> float:
        if self.second_best_cost is None:
            return math.inf
        return self.second_best_cost - self.total_cost


def wrap180(angle_deg: float) -> float:
    return (angle_deg + 180.0) % 360.0 - 180.0


def world_bearing(origin: tuple[float, float], target: tuple[float, float]) -> float:
    """世界水平方位角：顺时针自世界 +Z，范围 [0, 360)。"""
    return math.degrees(math.atan2(target[0] - origin[0], target[1] - origin[1])) % 360.0


def camera_world_heading(minimap_camera_deg: float, rotation_deg: float) -> float:
    """将 minimap_heading(frame, camera=True) 转为世界坐标相机朝向 [0, 360)。"""
    return (minimap_camera_deg - rotation_deg) % 360.0


def circular_mean_deg(angles_deg: Sequence[float]) -> float:
    """圆周角均值，正确处理 359° / 0° / 1° 跨零点统计。"""
    if not angles_deg:
        raise ValueError("angles_deg must not be empty")
    sin_sum = sum(math.sin(math.radians(a)) for a in angles_deg)
    cos_sum = sum(math.cos(math.radians(a)) for a in angles_deg)
    if abs(sin_sum) < 1e-12 and abs(cos_sum) < 1e-12:
        return angles_deg[0] % 360.0
    deg = math.degrees(math.atan2(sin_sum, cos_sum)) % 360.0
    return 0.0 if deg >= 360.0 - 1e-9 else deg


def screen_horizontal_offset_deg(u_ref: float, geom: CameraGeometry = DEFAULT_GEOMETRY) -> float:
    """安全内区浮标相对相机光轴的水平偏角（右侧为正，单位：度）。"""
    return math.degrees(math.atan2(u_ref - 480.0, geom.focal_x_ref))


def estimate_horizontal_distance(
    hud_distance_m: float,
    v_ref: float,
    placement: BadgePlacement,
    geom: CameraGeometry = DEFAULT_GEOMETRY,
) -> float:
    """结合垂直像素俯角，把 HUD 3D 距离投影为 2D 水平距离。"""
    if not geom.hud_distance_is_3d:
        return float(hud_distance_m)
    if placement is BadgePlacement.EDGE_BOTTOM:
        pitch_deg = geom.edge_bottom_min_pitch_deg
    elif placement is BadgePlacement.EDGE_TOP:
        pitch_deg = 0.0
    else:
        delta_pitch_deg = math.degrees(math.atan2(v_ref - 270.0, geom.focal_y_ref))
        pitch_deg = max(-45.0, min(75.0, geom.cruise_pitch_deg + delta_pitch_deg))
    return max(1.0, float(hud_distance_m) * math.cos(math.radians(pitch_deg)))


def project_polar_xz(
    player_xz: tuple[float, float],
    world_bearing_deg: float,
    horizontal_distance_m: float,
) -> tuple[float, float]:
    rad = math.radians(world_bearing_deg)
    return (
        player_xz[0] + horizontal_distance_m * math.sin(rad),
        player_xz[1] + horizontal_distance_m * math.cos(rad),
    )


def triangulate_horizontal_rays(
    p1: tuple[float, float],
    bearing1_deg: float,
    p2: tuple[float, float],
    bearing2_deg: float,
    hud_d1_m: float,
    hud_d2_m: float,
    *,
    min_parallax_deg: float = 15.0,
    distance_slack_m: float = 18.0,
) -> tuple[float, float] | None:
    """纯 2D 水平双射线求交（完全不受高低差影响），并用 3D 斜距上界做物理校验。"""
    parallax = abs(wrap180(bearing2_deg - bearing1_deg))
    if parallax < min_parallax_deg or abs(180.0 - parallax) < min_parallax_deg:
        return None
    r1, r2 = math.radians(bearing1_deg), math.radians(bearing2_deg)
    d1x, d1z = math.sin(r1), math.cos(r1)
    d2x, d2z = math.sin(r2), math.cos(r2)
    det = d1x * (-d2z) - d1z * (-d2x)
    if abs(det) < 1e-6:
        return None
    bx, bz = p2[0] - p1[0], p2[1] - p1[1]
    t1 = (bx * (-d2z) - bz * (-d2x)) / det
    t2 = (d1x * bz - d1z * bx) / det
    if t1 <= 0.0 or t2 <= 0.0:
        return None
    # 物理约束：2D 水平距离不可能大于 3D 斜距（留出测距与定位误差余量）。
    if t1 > hud_d1_m + distance_slack_m or t2 > hud_d2_m + distance_slack_m:
        return None
    return (p1[0] + t1 * d1x, p1[1] + t1 * d1z)


def _solve_assignment_dp(
    costs: Sequence[Sequence[float]], unmatched_cost: float
) -> tuple[list[tuple[int, int]], float]:
    """小规模（<=12列）精确位掩码 DP 全局最小权一对一匹配（允许行未匹配）。"""
    n_rows = len(costs)
    n_cols = len(costs[0]) if n_rows else 0
    if n_rows == 0:
        return [], 0.0
    if n_cols == 0:
        return [], n_rows * unmatched_cost

    # dp[mask] = (best_cost, parent_mask, matched_col_or_-1)
    dp: dict[int, float] = {0: 0.0}
    parents: list[dict[int, tuple[int, int]]] = []
    for r in range(n_rows):
        nxt: dict[int, float] = {}
        step_parent: dict[int, tuple[int, int]] = {}
        row = costs[r]
        for mask, cur_cost in dp.items():
            # 选项 1：本行不匹配
            c_unmatched = cur_cost + unmatched_cost
            if c_unmatched < nxt.get(mask, _INF):
                nxt[mask] = c_unmatched
                step_parent[mask] = (mask, -1)
            # 选项 2：匹配到尚未占用的列
            for c in range(n_cols):
                if mask & (1 << c):
                    continue
                edge = row[c]
                if edge >= unmatched_cost:
                    continue
                nmask = mask | (1 << c)
                cand = cur_cost + edge
                if cand < nxt.get(nmask, _INF):
                    nxt[nmask] = cand
                    step_parent[nmask] = (mask, c)
        dp = nxt
        parents.append(step_parent)

    best_mask, best_cost = min(dp.items(), key=lambda kv: kv[1])
    pairs: list[tuple[int, int]] = []
    mask = best_mask
    for r in range(n_rows - 1, -1, -1):
        prev_mask, col = parents[r][mask]
        if col >= 0:
            pairs.append((r, col))
        mask = prev_mask
    pairs.reverse()
    return pairs, best_cost


def _solve_hungarian(costs: Sequence[Sequence[float]], unmatched_cost: float) -> tuple[list[tuple[int, int]], float]:
    """纯 Python Kuhn-Munkres，处理 >12 列的极少数大表场景（零 scipy 依赖）。"""
    n_rows = len(costs)
    n_cols = len(costs[0]) if n_rows else 0
    if n_rows == 0:
        return [], 0.0
    size = n_rows + n_cols
    mat = [[unmatched_cost] * size for _ in range(size)]
    for r in range(n_rows):
        for c in range(n_cols):
            mat[r][c] = min(costs[r][c], unmatched_cost)
        for c in range(n_cols, size):
            mat[r][c] = unmatched_cost
    for r in range(n_rows, size):
        for c in range(size):
            mat[r][c] = 0.0

    u = [0.0] * (size + 1)
    v = [0.0] * (size + 1)
    p = [0] * (size + 1)
    way = [0] * (size + 1)
    for i in range(1, size + 1):
        p[0] = i
        j0 = 0
        minv = [math.inf] * (size + 1)
        used = [False] * (size + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = math.inf
            j1 = 0
            for j in range(1, size + 1):
                if not used[j]:
                    cur = mat[i0 - 1][j - 1] - u[i0] - v[j]
                    if cur < minv[j]:
                        minv[j] = cur
                        way[j] = j0
                    if minv[j] < delta:
                        delta = minv[j]
                        j1 = j
            for j in range(size + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break

    pairs: list[tuple[int, int]] = []
    total = 0.0
    row_to_col = {p[j] - 1: j - 1 for j in range(1, size + 1) if p[j] > 0}
    for r in range(n_rows):
        c = row_to_col.get(r, n_cols)
        if c < n_cols and costs[r][c] < unmatched_cost:
            pairs.append((r, c))
            total += costs[r][c]
        else:
            total += unmatched_cost
    return pairs, total


def assign_one_to_one(
    costs: Sequence[Sequence[float]],
    *,
    unmatched_cost: float = 1.0,
    compute_second_best: bool = True,
) -> AssignmentResult:
    """全局一对一最小权匹配，并计算次优解成本用于歧义检测。"""
    n_rows = len(costs)
    n_cols = len(costs[0]) if n_rows else 0
    solver = _solve_assignment_dp if n_cols <= 12 else _solve_hungarian
    best_pairs, best_cost = solver(costs, unmatched_cost)
    matched_rows = {r for r, _ in best_pairs}
    unmatched_rows = tuple(r for r in range(n_rows) if r not in matched_rows)

    second_best: float | None = None
    ambiguous_rows = set()
    if compute_second_best and best_pairs:
        # 逐条禁用最优解中的每条匹配边，取次优分配代价。
        for ban_r, ban_c in best_pairs:
            modified = [list(row) for row in costs]
            modified[ban_r][ban_c] = _INF
            alternative, alt_cost = solver(modified, unmatched_cost)
            if alt_cost - best_cost < 0.12:
                ambiguous_rows.update(r for r, _ in set(best_pairs) ^ set(alternative))
            if second_best is None or alt_cost < second_best:
                second_best = alt_cost
    return AssignmentResult(
        pairs=tuple(best_pairs),
        unmatched_rows=unmatched_rows,
        total_cost=best_cost,
        second_best_cost=second_best,
        ambiguous_rows=frozenset(ambiguous_rows),
    )


def fuse_observations_2d(observations: Sequence[FieldObservation]) -> tuple[float, float]:
    """稳健 2D 多观测融合：高权优先近距/双点纯水平射线交会，低权抑制超远拉偏。"""
    if not observations:
        raise ValueError("observations must not be empty")
    if len(observations) == 1:
        return observations[0].estimated_xz

    # 1. 优先从大基线（>=25m）、大视差（>=15°）的观测对中提取纯 2D 水平射线交点（零高差误差）。
    ray_points: list[tuple[tuple[float, float], float]] = []
    for i in range(len(observations)):
        for j in range(i + 1, len(observations)):
            o1, o2 = observations[i], observations[j]
            baseline = math.dist(o1.player_xz, o2.player_xz)
            if baseline < 25.0:
                continue
            pt = triangulate_horizontal_rays(
                o1.player_xz,
                o1.world_bearing_deg,
                o2.player_xz,
                o2.world_bearing_deg,
                o1.hud_distance_m,
                o2.hud_distance_m,
            )
            if pt is None:
                continue
            parallax = abs(wrap180(o2.world_bearing_deg - o1.world_bearing_deg))
            # 视差越接近 90°、距离越近，射线交点越精准。
            avg_d = max(40.0, 0.5 * (o1.hud_distance_m + o2.hud_distance_m))
            # 奇波进入 <100m 加载范围后可能漫游十几米；小视差下动目标射线交点会被 1/sin(θ) 放大漂移。
            # 对非底边贴边观测校验交点与两条极坐标单点的一致性，超限则弃用交点并退回近距高权极坐标融合。
            ray_tol = max(25.0, 0.08 * avg_d)
            if (not o1.bottom_bound and math.dist(pt, o1.estimated_xz) > ray_tol) or (
                not o2.bottom_bound and math.dist(pt, o2.estimated_xz) > ray_tol
            ):
                continue
            weight = 2.5 * math.sin(math.radians(min(90.0, parallax))) * (200.0 / avg_d) ** 2
            ray_points.append((pt, weight))

    # 2. 单点极坐标观测按距离反比加权（归中观测权重翻倍）。
    candidates: list[tuple[tuple[float, float], float]] = list(ray_points)
    for obs in observations:
        if obs.bottom_bound and ray_points:
            continue
        d = max(40.0, obs.hud_distance_m)
        w = (0.25 if obs.bottom_bound else 1.8 if obs.centered else 1.0) * (150.0 / d) ** 2
        candidates.append((obs.estimated_xz, w))

    # 3. 以加权中位数作为稳健初值，剔除偏离 >35m 的异常外点后做加权平均。
    xs = sorted(pt[0] for pt, _ in candidates)
    zs = sorted(pt[1] for pt, _ in candidates)
    med = (xs[len(xs) // 2], zs[len(zs) // 2])
    inliers = [(pt, w) for pt, w in candidates if math.dist(pt, med) <= 35.0]
    if not inliers:
        inliers = candidates
    w_sum = sum(w for _, w in inliers)
    return (
        sum(pt[0] * w for pt, w in inliers) / w_sum,
        sum(pt[1] * w for pt, w in inliers) / w_sum,
    )


class AreaTargetTracker:
    """单个大区（area_id）内的多目标特殊奇波状态机。"""

    def __init__(self, area_id: int, geom: CameraGeometry | None = None):
        self.area_id = area_id
        self.geom = geom or CameraGeometry()
        self.targets: list[TrackedTarget] = []
        self._next_id = 1

    def get(self, target_id: int) -> TrackedTarget | None:
        for target in self.targets:
            if target.target_id == target_id:
                return target
        return None

    def mark_all_historical(self) -> None:
        """会话重建/重登时把 HUD 活跃态降级为历史候选，绝不丢弃已定位坐标。"""
        for target in self.targets:
            target.activity = HudActivity.HISTORICAL
            # A rim bearing is relative to the last player position. Even a fast
            # teleport can invalidate it before the usual four-second timeout.
            target.last_bearing_deg = None

    def age_hud(self, now: float) -> None:
        for target in self.targets:
            if now - target.last_seen > 30:
                target.activity = HudActivity.HISTORICAL

    def register_rim_sightings(self, position, bearings, seconds, occupied):
        """小地图边缘只有方位。先认领已定位目标，剩余的保留带方位的粉星。"""
        candidates = [t for t in self.targets if t.target_id not in occupied]
        costs = []
        for angle in bearings:
            row = []
            for t in candidates:
                if t.is_localized():
                    # 实测游戏小地图外环在 ~100m 仍可见；叠加远距误差与加载后漫游，放宽到 135m。
                    if math.dist(position, t.xz) > 135:
                        row.append(_INF)
                        continue
                    expected = world_bearing(position, t.xz)
                    limit = 26.0
                elif t.last_bearing_deg is not None and seconds - t.last_seen < 4:
                    expected = t.last_bearing_deg
                    limit = 60.0
                else:
                    row.append(_INF)
                    continue
                row.append(abs(wrap180(angle - expected)) / limit)
            costs.append(row)
        match = assign_one_to_one(costs)
        for i, j in match.pairs:
            target = candidates[j]
            target.activity = HudActivity.ACTIVE
            target.last_seen = seconds
            if not target.is_localized():
                target.last_bearing_deg = bearings[i]
        for i in match.unmatched_rows:
            target = TrackedTarget(
                self._next_id,
                self.area_id,
                position,
                TargetSource.SIGHTING,
                seconds,
                seconds,
                last_bearing_deg=bearings[i],
            )
            self._next_id += 1
            self.targets.append(target)
            yield target

    @staticmethod
    def _rim_cost(target, position, xz, seconds):
        if target.last_bearing_deg is None or seconds - target.last_seen >= 4 or math.dist(position, xz) > 135:
            return _INF
        # 提高未定位粉星的基础代价，确保同时存在已定位青星时优先升级青星，避免遗留孤立青星。
        return abs(wrap180(world_bearing(position, xz) - target.last_bearing_deg)) / 38 + 0.55

    def _expected_field_cost(
        self,
        reading: FieldBadgeReading,
        target: TrackedTarget,
        player_xz: tuple[float, float],
        camera_world_deg: float | None,
        *,
        for_update: bool,
    ) -> float:
        """计算单个画面浮标与单个已知目标的归一化匹配代价（>=1.0 视为拒绝）。"""
        if not target.is_localized():
            return _INF
        if target.activity is HudActivity.HISTORICAL and (reading.distance_m is None or not reading.is_inner):
            return _INF
        horiz_pred = math.dist(player_xz, target.xz)
        bearing_pred = world_bearing(player_xz, target.xz)

        # 距离项：更新门限比认领门限更严格。
        dist_cost = 0.0
        if reading.distance_m is not None:
            # 3D 斜距一般略大于水平距，但不会远小于水平距。
            if reading.distance_m + (16.0 if for_update else 22.0) < horiz_pred:
                return _INF
            tol = max(18.0, 0.08 * reading.distance_m) if for_update else max(28.0, 0.11 * reading.distance_m)
            diff = abs(reading.distance_m - horiz_pred)
            if diff > tol:
                return _INF
            dist_cost = diff / tol
        else:
            # 读不出距离时只允许认领（防止遮挡误停），绝不允许更新坐标。
            if for_update:
                return _INF
            dist_cost = 0.45

        # 方位/侧向项
        angle_cost = 0.25
        if camera_world_deg is not None and horiz_pred >= 8.0:
            rel_pred = wrap180(bearing_pred - camera_world_deg)
            if reading.is_inner:
                obs_bearing = (camera_world_deg + screen_horizontal_offset_deg(reading.center_ref[0], self.geom)) % 360
                ang_err = abs(wrap180(obs_bearing - bearing_pred))
                # 距离越近，20m 误差张角越大；远处严格收紧防止串号。
                ang_tol = max(
                    10.0 if for_update else 14.0,
                    math.degrees(math.asin(min(1.0, 22.0 / max(25.0, horiz_pred)))) + (4.0 if for_update else 7.0),
                )
                if ang_err > ang_tol:
                    return _INF
                angle_cost = ang_err / ang_tol
            elif reading.placement is BadgePlacement.EDGE_LEFT:
                # 目标应落在左侧半平面（正背后 +-18° 切换敏感区放宽）。
                if rel_pred > 12.0 and abs(rel_pred) < 162.0:
                    return _INF
                angle_cost = 0.15 if rel_pred < -self.geom.inner_half_fov_deg + 8.0 else 0.40
            elif reading.placement is BadgePlacement.EDGE_RIGHT:
                if rel_pred < -12.0 and abs(rel_pred) < 162.0:
                    return _INF
                angle_cost = 0.15 if rel_pred > self.geom.inner_half_fov_deg - 8.0 else 0.40
            elif reading.placement in (BadgePlacement.EDGE_TOP, BadgePlacement.EDGE_BOTTOM):
                angle_cost = 0.25

        return 0.55 * dist_cost + 0.45 * angle_cost

    def associate_frame(
        self,
        player_xz: tuple[float, float],
        camera_world_deg: float | None,
        field_readings: Sequence[FieldBadgeReading],
        minimap_positions: Sequence[tuple[float, float]] = (),
        *,
        distance_to_next_waypoint: float | None = None,
        seconds: float = 0.0,
    ) -> FrameAssociation:
        """对单帧的小地图内圈点与野外浮标做全局一对一关联。"""
        # 1. 小地图内圈点严格一对一关联（优先于野外视图）。
        matched_minimap: list[tuple[int, int]] = []
        new_minimap: list[int] = []
        if minimap_positions and self.targets:
            mm_costs: list[list[float]] = []
            for pos in minimap_positions:
                row = []
                for target in self.targets:
                    if not target.is_localized():
                        row.append(self._rim_cost(target, player_xz, pos, seconds))
                        continue
                    d = math.dist(pos, target.xz)
                    if bound := target.single_bound():
                        d = min(d, 4 + 2 * bound.distance_to_bound(pos))
                    # 已锁定金星仅含漫游位移（32m）；未锁定青星叠加高差远距误差与加载后漫游，按测距自适应放宽至 32~46m。
                    limit = (
                        32.0 if target.locked else max(32.0, min(46.0, 26.0 + 0.09 * (target.min_distance_m or 0.0)))
                    )
                    row.append(d / limit if d <= limit else _INF)
                mm_costs.append(row)
            mm_assign = assign_one_to_one(mm_costs, unmatched_cost=1.0, compute_second_best=False)
            for r, c in mm_assign.pairs:
                matched_minimap.append((r, self.targets[c].target_id))
            new_minimap.extend(mm_assign.unmatched_rows)
        else:
            new_minimap.extend(range(len(minimap_positions)))

        # 2. 野外浮标全局一对一认领（含次优歧义检查）。
        matched_field: list[tuple[int, int]] = []
        unmatched_field: list[int] = []
        ambiguous_field: list[int] = []
        if field_readings and self.targets:
            costs = [
                [
                    self._expected_field_cost(reading, target, player_xz, camera_world_deg, for_update=False)
                    for target in self.targets
                ]
                for reading in field_readings
            ]
            result = assign_one_to_one(costs, unmatched_cost=1.0, compute_second_best=True)
            for r, c in result.pairs:
                if field_readings[r].ambiguous or r in result.ambiguous_rows:
                    ambiguous_field.append(r)
                else:
                    matched_field.append((r, self.targets[c].target_id))
            for r in result.unmatched_rows:
                if field_readings[r].ambiguous or r in result.ambiguous_rows:
                    ambiguous_field.append(r)
                else:
                    unmatched_field.append(r)
        else:
            for idx, reading in enumerate(field_readings):
                if reading.ambiguous:
                    ambiguous_field.append(idx)
                else:
                    unmatched_field.append(idx)

        # 3. 兼容 100m/150m 失效模式：若存在始终贴边且处于 105-140m 濒临消失的新目标，
        #    且距下一个途径点较远（>60m），发出紧急定标方向提示。
        urgent_side: BadgePlacement | None = None
        if distance_to_next_waypoint is not None and distance_to_next_waypoint > 60.0:
            for idx in unmatched_field:
                reading = field_readings[idx]
                if not reading.is_inner and reading.distance_m is not None and 105 <= reading.distance_m <= 140:
                    urgent_side = reading.placement
                    break

        return FrameAssociation(
            matched_field=tuple(matched_field),
            unmatched_field=tuple(unmatched_field),
            ambiguous_field=tuple(ambiguous_field),
            matched_minimap=tuple(matched_minimap),
            new_minimap=tuple(new_minimap),
            urgent_calibration_side=urgent_side,
        )

    def register_minimap_fix(
        self,
        world_xz: tuple[float, float],
        seconds: float,
        *,
        target_id: int | None = None,
    ) -> TrackedTarget:
        """写入或一对一升级为小地图内圈精准锚点。"""
        if target_id is not None:
            existing = self.get(target_id)
            if existing is not None:
                existing.xz = world_xz
                existing.source = TargetSource.MINIMAP
                existing.locked = True
                existing.activity = HudActivity.ACTIVE
                existing.last_seen = seconds
                return existing
        target = TrackedTarget(
            target_id=self._next_id,
            area_id=self.area_id,
            xz=world_xz,
            source=TargetSource.MINIMAP,
            first_seconds=seconds,
            last_seen=seconds,
            activity=HudActivity.ACTIVE,
            locked=True,
        )
        self._next_id += 1
        self.targets.append(target)
        return target

    def make_observation(
        self,
        player_xz: tuple[float, float],
        camera_world_deg: float,
        reading: FieldBadgeReading,
        seconds: float,
        *,
        centered: bool = False,
        front_bottom: bool = False,
    ) -> FieldObservation | None:
        """从单个安全内区（或归中）且有有效米数的浮标构造世界定位观测。"""
        bottom = front_bottom and centered and reading.placement is BadgePlacement.EDGE_BOTTOM
        if reading.distance_m is None or reading.ambiguous or not (reading.is_inner or bottom):
            return None
        # 内区即使接近中心也保留实测偏角，避免把相距 5° 的两个目标投到同一点。
        delta_deg = 0.0 if bottom else screen_horizontal_offset_deg(reading.center_ref[0], self.geom)
        bearing = (camera_world_deg + delta_deg) % 360.0
        horiz_d = estimate_horizontal_distance(reading.distance_m, reading.center_ref[1], reading.placement, self.geom)
        est_xz = project_polar_xz(player_xz, bearing, horiz_d)
        return FieldObservation(
            player_xz=player_xz,
            world_bearing_deg=bearing,
            hud_distance_m=float(reading.distance_m),
            horizontal_distance_m=horiz_d,
            estimated_xz=est_xz,
            centered=centered,
            seconds=seconds,
            bottom_bound=bottom,
        )

    def apply_field_observations(
        self,
        observations: Sequence[FieldObservation],
        seconds: float,
        *,
        allow_create: bool = True,
        min_distinct_baseline_m: float = 20.0,
    ) -> tuple[TrackedTarget, ...]:
        """批量提交同一批（同帧/同扫视已去重）观测，严格保证同批互斥，绝不把同批两个目标合并。"""
        if not observations:
            return ()
        updated: list[TrackedTarget] = []
        if self.targets:
            costs: list[list[float]] = []
            for obs in observations:
                row = []
                for target in self.targets:
                    if not target.is_localized():
                        row.append(self._rim_cost(target, obs.player_xz, obs.estimated_xz, seconds))
                        continue
                    dist_xz = math.dist(obs.estimated_xz, target.xz)
                    bound = target.single_bound()
                    if bound and obs.bottom_bound and math.dist(bound.player_xz, obs.player_xz) >= 25:
                        crossing = triangulate_horizontal_rays(
                            bound.player_xz,
                            bound.world_bearing_deg,
                            obs.player_xz,
                            obs.world_bearing_deg,
                            bound.hud_distance_m,
                            obs.hud_distance_m,
                        )
                        if (
                            crossing is not None
                            and max(bound.distance_to_bound(crossing), obs.distance_to_bound(crossing)) <= 5
                        ):
                            dist_xz = min(dist_xz, 6.0)
                    elif bound and not obs.bottom_bound:
                        dist_xz = min(dist_xz, 4 + bound.distance_to_bound(obs.estimated_xz))
                    elif obs.bottom_bound:
                        dist_xz = min(dist_xz, 4 + obs.distance_to_bound(target.xz))
                    # 按距离自适应匹配半径：300m 处允许 ~28m，近距保留 24m 覆盖加载后十几米漫游。
                    tol = max(24.0, min(42.0, 0.095 * obs.hud_distance_m))
                    if target.locked:
                        tol = max(24.0, tol)
                    row.append(dist_xz / tol if dist_xz <= tol else _INF)
                costs.append(row)
            assign = assign_one_to_one(costs, unmatched_cost=1.0, compute_second_best=True)
            for r, c in assign.pairs:
                if r in assign.ambiguous_rows:
                    continue
                obs = observations[r]
                target = self.targets[c]
                target.last_seen = seconds
                target.activity = HudActivity.ACTIVE
                target.last_bearing_deg = obs.world_bearing_deg
                if target.min_distance_m is None or obs.hud_distance_m < target.min_distance_m:
                    target.min_distance_m = obs.hud_distance_m
                if not target.locked:
                    target.source = TargetSource.FIELD
                    self._append_observation(target, obs, min_distinct_baseline_m)
                updated.append(target)
            unmatched_indices = tuple(r for r in assign.unmatched_rows if r not in assign.ambiguous_rows)
        else:
            unmatched_indices = tuple(range(len(observations)))

        if allow_create:
            for idx in unmatched_indices:
                obs = observations[idx]
                target = TrackedTarget(
                    target_id=self._next_id,
                    area_id=self.area_id,
                    xz=obs.estimated_xz,
                    source=TargetSource.FIELD,
                    first_seconds=seconds,
                    last_seen=seconds,
                    activity=HudActivity.ACTIVE,
                    locked=False,
                    observations=[obs],
                    min_distance_m=obs.hud_distance_m,
                    last_bearing_deg=obs.world_bearing_deg,
                )
                self._next_id += 1
                self.targets.append(target)
                updated.append(target)
        return tuple(updated)

    def _append_observation(
        self,
        target: TrackedTarget,
        obs: FieldObservation,
        min_distinct_baseline_m: float,
    ) -> None:
        # 避免超远残留浮标（>450m）反向污染已经近距（<260m）定好的目标。
        if target.min_distance_m is not None and target.min_distance_m < 260.0 and obs.hud_distance_m > 450.0:
            return
        # 同一停稳点附近重复样本仅保留更居中/更近的一条；不同位置最多留 6 条高质量样本。
        for i, prev in enumerate(target.observations):
            if math.dist(prev.player_xz, obs.player_xz) < min_distinct_baseline_m:
                if (prev.bottom_bound and not obs.bottom_bound) or (
                    obs.bottom_bound == prev.bottom_bound
                    and ((obs.centered and not prev.centered) or obs.hud_distance_m < prev.hud_distance_m)
                ):
                    target.observations[i] = obs
                    target.xz = fuse_observations_2d(target.observations)
                return
        if len(target.observations) >= 6:
            # 替换最远的一条样本（仅当新样本更近或更居中）。
            worst_i = max(range(len(target.observations)), key=lambda i: target.observations[i].hud_distance_m)
            if obs.hud_distance_m < target.observations[worst_i].hud_distance_m:
                target.observations[worst_i] = obs
        else:
            target.observations.append(obs)
        target.xz = fuse_observations_2d(target.observations)


class PatrolTargetSession:
    """整趟巡游队列共享的多区域目标会话（按 area_id 隔离）。"""

    def __init__(self, geom: CameraGeometry | None = None):
        self.geom = geom or CameraGeometry()
        self.areas: dict[int, AreaTargetTracker] = {}
        self._reported: dict[tuple[int, int], tuple[TargetSource, tuple[float, float]]] = {}

    def claim_report(self, target: TrackedTarget) -> bool:
        """相对上次报告而非上一帧判断显著修正，允许多次小幅精修累积。"""
        key = target.area_id, target.target_id
        previous = self._reported.get(key)
        if previous and previous[0] == target.source and math.dist(previous[1], target.xz) <= 15:
            return False
        self._reported[key] = target.source, target.xz
        return True

    def tracker(self, area_id: int) -> AreaTargetTracker:
        if area_id not in self.areas:
            self.areas[area_id] = AreaTargetTracker(area_id, geom=self.geom)
        return self.areas[area_id]

    def mark_session_reloaded(self) -> None:
        for area in self.areas.values():
            area.mark_all_historical()

    def export_area_targets(self, area_id: int) -> list[dict]:
        area = self.areas.get(area_id)
        if area is None:
            return []
        return [
            {
                "target_id": t.target_id,
                "area_id": t.area_id,
                "xz": [round(t.xz[0], 3), round(t.xz[1], 3)],
                "source": str(t.source),
                "locked": t.locked,
                "activity": str(t.activity),
                "min_distance_m": t.min_distance_m,
                "observations": len(t.observations),
            }
            for t in area.targets
        ]
