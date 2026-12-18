"""巡游特殊奇波定位基础框架测试（距离读数、高低差补偿、6目标高对抗仿真与云游戏闭环定标）。"""

from __future__ import annotations

import json
import math
import random
import unittest
from concurrent.futures import Future
from contextlib import chdir, nullcontext
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cv2
import numpy as np
from ok.task.exceptions import FinishedException, TaskDisabledException
from PIL import Image, ImageColor
from PySide6.QtWidgets import QApplication

from src.account import store as accounts
from src.account.session import bind_session
from src.gui.patrol_tab import PatrolTab
from src.image.kibo_hunt import special_kibo_badges
from src.image.route_navigation import MinimapLocator
from src.image.shiny_detector import ShinyBadge, patrol_badges
from src.patrol import PatrolPoint, PatrolScheduler, PatrolStore
from src.patrol.calibrator import CalibrationOutcome, CalibratorConfig, CoveredArcs, StationaryCalibrator
from src.patrol.distance_reader import (
    BadgePlacement,
    FieldBadgeReading,
    classify_badge_placement,
    consensus_distance,
    find_overlapping_distance_badges,
    make_ocr_recognizer,
    mask_edge_arrow,
    parse_distance_text,
    read_field_badge_readings,
)
from src.patrol.progress import FIELD, Discoveries, Discovery, Progress, save_report
from src.patrol.queue_adapter import patrol_plan
from src.patrol.scheduler import PatrolCheckpoint, _CruiseProbe, _TrackingLocator
from src.patrol.target_tracker import (
    AreaTargetTracker,
    CameraGeometry,
    FieldObservation,
    HudActivity,
    PatrolTargetSession,
    TargetSource,
    assign_one_to_one,
    camera_world_heading,
    circular_mean_deg,
    estimate_horizontal_distance,
    project_polar_xz,
    screen_horizontal_offset_deg,
    triangulate_horizontal_rays,
    world_bearing,
    wrap180,
)
from src.route.base_scheduler import RoutePause
from src.route.navigation import RouteInputReleaseError, RouteNavigationError, RouteNavigationMixin, RoutePathBlocked
from src.route.task import BaseRouteTask
from src.super_queue.model import Plan
from src.super_queue.shiny import ShinyGuard
from src.tasks.onetime.run_patrol_task import RunPatrolTask
from tests.test_patrol import patrol_host

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "kibo"


def _make_badge(cx: float, cy: float, *, w: float = 19.0, h: float = 21.0, minimap: bool = False) -> ShinyBadge:
    return ShinyBadge(cx - w / 2.0, cy - h / 2.0, w, h, 0.9, minimap)


def _sim_reading(
    player_xz: tuple[float, float],
    player_y: float,
    camera_world_deg: float,
    target_xyz: tuple[float, float, float],
    geom: CameraGeometry,
    *,
    distance_noise_m: float = 0.0,
    bearing_noise_deg: float = 0.0,
    override_distance_m: int | None = None,
    ambiguous: bool = False,
) -> FieldBadgeReading:
    tx, ty, tz = target_xyz
    horiz = math.dist(player_xz, (tx, tz))
    dy = player_y - ty  # 向下看为正
    dist_3d = math.hypot(horiz, dy)
    hud_dist = dist_3d if geom.hud_distance_is_3d else horiz
    true_bearing = (world_bearing(player_xz, (tx, tz)) + bearing_noise_deg) % 360.0
    rel_deg = wrap180(true_bearing - camera_world_deg)
    pitch_deg = math.degrees(math.atan2(dy, max(1.0, horiz)))
    delta_pitch = pitch_deg - geom.cruise_pitch_deg

    if abs(rel_deg) <= geom.inner_half_fov_deg and -18.0 <= delta_pitch <= 18.0:
        u = 480.0 + geom.focal_x_ref * math.tan(math.radians(rel_deg))
        v = 270.0 + geom.focal_y_ref * math.tan(math.radians(delta_pitch))
        placement = BadgePlacement.INNER
        has_arrow = False
    elif delta_pitch > 18.0 and abs(rel_deg) <= geom.inner_half_fov_deg:
        u = max(175.0, min(785.0, 480.0 + geom.focal_x_ref * math.tan(math.radians(rel_deg))))
        v = 440.0
        placement = BadgePlacement.EDGE_BOTTOM
        has_arrow = True
    elif rel_deg < 0:
        u, v = 168.0, 270.0
        placement = BadgePlacement.EDGE_LEFT
        has_arrow = True
    else:
        u, v = 792.0, 270.0
        placement = BadgePlacement.EDGE_RIGHT
        has_arrow = True

    if ambiguous:
        measured_d = None
    elif override_distance_m is not None:
        measured_d = override_distance_m
    else:
        measured_d = max(1, round(hud_dist + distance_noise_m))

    return FieldBadgeReading(
        badge=_make_badge(u, v),
        center_ref=(u, v),
        center_norm=(u / 960.0, v / 540.0),
        placement=placement,
        has_edge_arrow=has_arrow,
        distance_m=measured_d,
        distance_confidence=0.98 if measured_d is not None else 0.0,
        raw_text=f"{measured_d}m" if measured_d is not None else "",
        ambiguous=ambiguous,
    )


class PatrolLocatorTest(unittest.TestCase):
    def test_distance_text_parsing_and_overlap_guard(self):
        self.assertEqual(parse_distance_text("16m"), 16)
        self.assertEqual(parse_distance_text(" 695M "), 695)
        self.assertEqual(parse_distance_text("1O5m"), 105)
        self.assertIsNone(parse_distance_text("0m"))
        self.assertIsNone(parse_distance_text("9999m"))
        self.assertIsNone(parse_distance_text("XINTUNE"))
        self.assertIsNone(parse_distance_text("16mt"))

        # 相距 22px 的清晰双目标（类似 shiny_separate_pair）不判重叠。
        separate = [_make_badge(342.0, 428.0), _make_badge(364.0, 434.0)]
        self.assertEqual(find_overlapping_distance_badges(separate), set())

        # 相距 7px 的重叠双目标（类似 shiny_overlapping_pair）全部拦截为歧义。
        overlapping = [_make_badge(384.0, 438.0), _make_badge(391.0, 439.0)]
        self.assertEqual(find_overlapping_distance_badges(overlapping), {0, 1})

    def test_real_fixture_placement_and_overlap_without_ocr_leak(self):
        # 真实截图验证贴边箭头检测与重叠拒绝串读（注入桩识别器检验不调用重叠框）。
        calls = []

        def fake_ocr(_crop):
            calls.append(1)
            return ("68m", 0.99)

        img_overlap = cv2.imread(str(FIXTURES / "shiny_overlapping_pair.png"))
        self.assertIsNotNone(img_overlap)
        overlap_badges = [_make_badge(384.0, 438.0), _make_badge(391.0, 439.0)]
        readings = read_field_badge_readings(img_overlap, overlap_badges, fake_ocr)
        self.assertEqual(len(readings), 2)
        self.assertTrue(all(r.ambiguous and r.distance_m is None for r in readings))
        self.assertEqual(calls, [])

        img_inner = cv2.imread(str(FIXTURES / "shiny_field.jpg"))
        self.assertIsNotNone(img_inner)
        placement, has_arrow = classify_badge_placement(_make_badge(344.0, 298.7), img_inner)
        self.assertIs(placement, BadgePlacement.INNER)
        self.assertFalse(has_arrow)

    def test_coordinate_rotations_and_circular_angles(self):
        for rot in (0.0, 90.0, 180.0):
            world_cam = camera_world_heading((120.0 + rot) % 360.0, rot)
            self.assertAlmostEqual(world_cam, 120.0, places=6)
        self.assertAlmostEqual(circular_mean_deg([359.0, 0.0, 1.0]), 0.0, places=4)
        self.assertAlmostEqual(wrap180(355.0 - 5.0), -10.0, places=6)
        # 屏幕右侧偏移应产生正顺时针角度，投影回世界坐标误差 < 1e-6。
        geom = CameraGeometry()
        delta = screen_horizontal_offset_deg(480.0 + 130.0, geom)
        self.assertGreater(delta, 0.0)
        xz = project_polar_xz((10.0, 20.0), 90.0, 100.0)
        self.assertAlmostEqual(xz[0], 110.0, places=6)
        self.assertAlmostEqual(xz[1], 20.0, places=6)

    def test_height_difference_compensation_and_two_ray_triangulation(self):
        # 极端大高差：水平距离 58.1m、高差 55m → 3D 距离 80m。
        geom = CameraGeometry(cruise_pitch_deg=12.0, hud_distance_is_3d=True)
        true_horiz = 58.1
        dy = 55.0
        true_pitch_deg = math.degrees(math.atan2(dy, true_horiz))
        v_ref = 270.0 + geom.focal_y_ref * math.tan(math.radians(true_pitch_deg - geom.cruise_pitch_deg))
        # 单点垂直像素俯角补偿：即使相机真实俯角与假设差 5°，误差仍远小于 20m。
        noisy_geom = CameraGeometry(cruise_pitch_deg=17.0, hud_distance_is_3d=True)
        est_horiz = estimate_horizontal_distance(80.0, v_ref, BadgePlacement.INNER, noisy_geom)
        self.assertLess(abs(est_horiz - true_horiz), 6.0)

        # 双点纯水平射线交会：完全不受高差 60m 影响。
        target_xz = (200.0, 300.0)
        p1, p2 = (100.0, 100.0), (260.0, 120.0)
        b1 = world_bearing(p1, target_xz)
        b2 = world_bearing(p2, target_xz)
        d1 = math.hypot(math.dist(p1, target_xz), 60.0)
        d2 = math.hypot(math.dist(p2, target_xz), 20.0)
        inter = triangulate_horizontal_rays(p1, b1, p2, b2, d1, d2)
        self.assertIsNotNone(inter)
        assert inter is not None
        self.assertLess(math.dist(inter, target_xz), 1e-6)

        # 物理校验：若交点水平距大于 3D 斜距 + 容差，应拒绝。
        self.assertIsNone(triangulate_horizontal_rays(p1, b1, p2, b2, 50.0, 50.0))

    def test_nearby_pair_at_265m_5deg_apart_never_merged(self):
        # 复现 Codex B4 反例：265m 处仅差 5°（世界间距 23.1m）的两只奇波必须保持独立。
        geom = CameraGeometry()
        tracker = AreaTargetTracker(101000, geom)
        p0 = (0.0, 0.0)
        t1_xyz = (265.0 * math.sin(math.radians(-2.5)), 0.0, 265.0 * math.cos(math.radians(-2.5)))
        t2_xyz = (265.0 * math.sin(math.radians(2.5)), 0.0, 265.0 * math.cos(math.radians(2.5)))
        r1 = _sim_reading(p0, 25.0, 0.0, t1_xyz, geom)
        r2 = _sim_reading(p0, 25.0, 0.0, t2_xyz, geom)
        obs1 = tracker.make_observation(p0, 0.0, r1, 1.0)
        obs2 = tracker.make_observation(p0, 0.0, r2, 1.0)
        assert obs1 is not None and obs2 is not None
        created = tracker.apply_field_observations([obs1, obs2], 1.0)
        self.assertEqual(len(created), 2)
        self.assertEqual(len(tracker.targets), 2)
        self.assertNotEqual(created[0].target_id, created[1].target_id)

    def test_six_targets_adversarial_simulation_precision_recall_and_no_swap(self):
        """高对抗仿真：6目标同屏 + 高度差 + 265m近邻 + OCR 215->275误读 + 重叠遮挡 + 跨子路线共享。"""
        rng = random.Random(20261214)
        geom = CameraGeometry(cruise_pitch_deg=12.0, hud_distance_is_3d=True)
        session = PatrolTargetSession(geom)
        tracker = session.tracker(101000)

        # 6 只真实特殊奇波（含不同海拔与 1 对近邻）。
        true_targets = [
            (120.0, 0.0, 180.0),
            (142.0, 8.0, 192.0),  # 距 1 号仅 25m
            (-160.0, -15.0, 210.0),
            (220.0, 12.0, -110.0),
            (-180.0, 5.0, -140.0),
            (30.0, -25.0, 285.0),
        ]

        # 模拟 4 个不同高度的停稳点，每个停稳点面向 4 个方向各扫一次（覆盖 360°）。
        waypoints = [
            ((0.0, 0.0), 30.0),
            ((90.0, 40.0), 55.0),
            ((-70.0, 80.0), 18.0),
            ((40.0, -80.0), 42.0),
        ]

        for step_idx, (player_xz, player_y) in enumerate(waypoints):
            # 模拟按 36° 有重叠步进扫满 360°（每步停稳采 3 帧滤除 12% 丢帧与 10% 单帧 +60m OCR 异常）。
            for yaw in range(0, 360, 36):
                per_target_samples: dict[int, list[FieldBadgeReading]] = {}
                for _frame_rep in range(3):
                    for tidx, (tx, ty, tz) in enumerate(true_targets):
                        if rng.random() < 0.12:
                            continue  # 随机 12% 丢帧
                        bad_d = None
                        if rng.random() < 0.10:
                            d_true = math.hypot(math.dist(player_xz, (tx, tz)), player_y - ty)
                            bad_d = round(d_true + 60.0)
                        r = _sim_reading(
                            player_xz,
                            player_y,
                            float(yaw),
                            (tx, ty, tz),
                            geom,
                            distance_noise_m=rng.uniform(-0.5, 0.5),
                            bearing_noise_deg=rng.uniform(-1.0, 1.0),
                            override_distance_m=bad_d,
                        )
                        if r.is_inner and r.distance_m is not None:
                            per_target_samples.setdefault(tidx, []).append(r)

                obs_batch = []
                for samples in per_target_samples.values():
                    agreed = consensus_distance([s.distance_m for s in samples if s.distance_m is not None])
                    if agreed is None:
                        continue
                    rep = min(samples, key=lambda s: abs((s.distance_m or 0) - agreed))
                    obs = tracker.make_observation(player_xz, float(yaw), rep, float(step_idx * 10 + 1), centered=False)
                    if obs is not None:
                        obs_batch.append(obs)
                tracker.apply_field_observations(obs_batch, float(step_idx * 10 + 1), allow_create=True)

        # 验收指标：6/6 全召回、无重复分裂、每只水平误差严格 <= 20m（目标 < 12m）。
        self.assertEqual(len(tracker.targets), len(true_targets))
        cost = [[math.dist(t.xz, (gx, gz)) for gx, _, gz in true_targets] for t in tracker.targets]
        assign = assign_one_to_one(cost, unmatched_cost=100.0, compute_second_best=False)
        self.assertEqual(len(assign.pairs), len(true_targets))
        max_err = max(cost[r][c] for r, c in assign.pairs)
        self.assertLess(max_err, 12.0, f"Max horizontal error {max_err:.2f}m exceeded target")

        # 跨路线重登降级：坐标保留、HUD 活跃态降级为 historical。
        session.mark_session_reloaded()
        self.assertTrue(all(t.activity is HudActivity.HISTORICAL for t in tracker.targets))
        self.assertEqual(len(session.export_area_targets(101000)), 6)

    def test_100m_150m_expiry_compatibility_and_minimap_1to1_upgrade(self):
        geom = CameraGeometry()
        tracker = AreaTargetTracker(101000, geom)
        # 1. 125m 贴边新目标 + 距下一途径点 120m → 触发紧急侧向定标提示。
        r_edge = _sim_reading((0.0, 0.0), 20.0, 0.0, (-125.0, 0.0, 0.0), geom)
        assoc = tracker.associate_frame((0.0, 0.0), 0.0, [r_edge], distance_to_next_waypoint=120.0)
        self.assertEqual(assoc.unmatched_field, (0,))
        self.assertIs(assoc.urgent_calibration_side, BadgePlacement.EDGE_LEFT)

        # 2. 定位后飞出 150m 标记消失 → 目标坐标依然保留在库中。
        r_centered = _sim_reading((0.0, 0.0), 20.0, 270.0, (-125.0, 0.0, 0.0), geom)
        obs = tracker.make_observation((0.0, 0.0), 270.0, r_centered, 5.0, centered=True)
        assert obs is not None
        t = tracker.apply_field_observations([obs], 5.0)[0]
        assoc_empty = tracker.associate_frame((100.0, 0.0), 90.0, [])
        self.assertEqual(assoc_empty.unmatched_field, ())
        self.assertEqual(len(tracker.targets), 1)

        # 3. 靠近后小地图内圈精确锁定并升级为 minimap，不再被远距观测偏移。
        assoc_mm = tracker.associate_frame((-110.0, 0.0), 270.0, [], minimap_positions=[(-125.0, 0.0)])
        self.assertEqual(assoc_mm.matched_minimap, ((0, t.target_id),))
        upgraded = tracker.register_minimap_fix((-125.0, 0.0), 10.0, target_id=t.target_id)
        self.assertIs(upgraded.source, TargetSource.MINIMAP)
        self.assertTrue(upgraded.locked)
        # 注入超远 650m 偏斜观测：不得移动已锁定坐标。
        far_obs = tracker.make_observation(
            (500.0, 0.0),
            270.0,
            _sim_reading((500.0, 0.0), 20.0, 270.0, (-125.0, 0.0, 0.0), geom, bearing_noise_deg=2.0),
            20.0,
        )
        assert far_obs is not None
        tracker.apply_field_observations([far_obs], 20.0, allow_create=False)
        self.assertEqual(upgraded.xz, (-125.0, 0.0))

    def test_fast_teleport_drops_old_bearing_without_losing_fix_or_claim(self):
        session = PatrolTargetSession()
        area = session.tracker(100000)
        fix = area.register_minimap_fix((400.0, 100.0), 2.0)
        (old,) = area.register_rim_sightings((0, 0), [90], 2.0, set())
        self.assertTrue(session.claim_report(fix))
        session.mark_session_reloaded()
        (new,) = area.register_rim_sightings((800, 0), [90], 2.5, set())
        self.assertNotEqual(old.target_id, new.target_id)
        self.assertIsNone(old.last_bearing_deg)
        self.assertIs(fix.activity, HudActivity.HISTORICAL)
        self.assertTrue(fix.locked)
        self.assertEqual(fix.xz, (400, 100))
        self.assertFalse(session.claim_report(fix))
        area.age_hud(24 * 3600)
        self.assertEqual(len(area.targets), 3)
        self.assertIs(area.get(fix.target_id), fix)

    def test_post_load_kibo_roaming_rejects_shifted_ray_and_avoids_duplicate(self):
        """远距静止（>100m）与近距加载后漫游 ~15m：不因小视差射线交点漂移，也不分裂或重复出金星。"""
        geom = CameraGeometry()
        tracker = AreaTargetTracker(101000, geom)
        anchor = (0.0, 160.0)
        roamed = (16.0, 160.0)  # 加载后横向漫游 16m

        # 第 1 次在 >100m 远距观测（未加载、停在刷新锚点），第 2 次靠近到 ~80m 时奇波已漫游 16m。
        p1 = (0.0, 0.0)
        p2 = (-42.0, 95.0)  # 视差约 30°，若直接射线求交会被横向 16m 放大拉偏 >30m
        r1 = _sim_reading(p1, 20.0, 0.0, (anchor[0], 0.0, anchor[1]), geom)
        b2 = math.degrees(math.atan2(roamed[0] - p2[0], roamed[1] - p2[1])) % 360.0
        r2 = _sim_reading(p2, 20.0, b2, (roamed[0], 0.0, roamed[1]), geom)
        obs1 = tracker.make_observation(p1, 0.0, r1, 1.0, centered=True)
        obs2 = tracker.make_observation(p2, b2, r2, 15.0, centered=True)
        assert obs1 is not None and obs2 is not None

        t1 = tracker.apply_field_observations([obs1], 1.0)[0]
        t2 = tracker.apply_field_observations([obs2], 15.0)[0]
        self.assertEqual(len(tracker.targets), 1)
        self.assertEqual(t2.target_id, t1.target_id)
        # 必须保持在锚点与当前漫游点附近（<= 20m），不能被漂移射线交点拉飞。
        self.assertLessEqual(math.dist(t2.xz, roamed), 16.0)
        self.assertLessEqual(math.dist(t2.xz, anchor), 16.0)

        # 锁定为金星后，后续路线再飞过时奇波又走动 16m，仍应认领为同一颗金星不重复创建。
        locked = tracker.register_minimap_fix(roamed, 20.0, target_id=t2.target_id)
        moved_again = (32.0, 160.0)
        assoc = tracker.associate_frame((30.0, 145.0), 0.0, [], minimap_positions=[moved_again])
        self.assertEqual(assoc.matched_minimap, ((0, locked.target_id),))
        self.assertEqual(assoc.new_minimap, ())

    def test_felis_live_moving_kibo_rim_and_24m_roam_stay_single_target(self):
        """复现弗利斯 009 瀑布湖实机轨迹：177m 底边青星 -> 96m 接近外环 -> 24m 受惊位移 -> 119m 离开外环，全程仅 1 目标。"""
        tracker = AreaTargetTracker(101000)
        # 1. 途径点 2（高空 +75m）：177m 底边贴边定标到 (500.9, -30.68)。
        obs = FieldObservation(
            player_xz=(337.13, -41.28),
            world_bearing_deg=86.3,
            hud_distance_m=177.0,
            horizontal_distance_m=164.1,
            estimated_xz=(500.9, -30.68),
            centered=True,
            seconds=108.19,
            bottom_bound=True,
        )
        (t1,) = tracker.apply_field_observations([obs], 108.19)
        self.assertEqual(len(tracker.targets), 1)

        # 2. 第 7 段接近至 90m（距青星 96.2m）：外环浮标应认领 t1，不得新建粉星。
        created_rim = list(tracker.register_rim_sightings((515.96, 64.36), [199.2], 223.78, set()))
        self.assertEqual(created_rim, [])
        self.assertEqual(len(tracker.targets), 1)

        # 3. 第 7 段进入内圈 (488.16, -21.09)：直接升级锁定 t1。
        assoc1 = tracker.associate_frame(
            (499.55, 18.01), 180.0, [], minimap_positions=[(488.16, -21.09)], seconds=229.48
        )
        self.assertEqual(assoc1.matched_minimap, ((0, t1.target_id),))
        tracker.register_minimap_fix((488.16, -21.09), 229.48, target_id=t1.target_id)

        # 4. 6 秒后奇波沿湖岸向北移动 24.4m 至 (493.74, 2.51)：仍应认领为 t1，不得分裂第二颗金星。
        assoc2 = tracker.associate_frame((501.53, -1.45), 170.0, [], minimap_positions=[(493.74, 2.51)], seconds=235.14)
        self.assertEqual(assoc2.matched_minimap, ((0, t1.target_id),))
        self.assertEqual(assoc2.new_minimap, ())
        tracker.register_minimap_fix((493.74, 2.51), 235.14, target_id=t1.target_id)

        # 5. 第 8 段飞离至 96m 外（距金星 119.3m）：外环浮标仍认领 t1，不得遗留粉星。
        depart_rim = list(tracker.register_rim_sightings((520.73, -113.68), [340.0], 248.36, set()))
        self.assertEqual(depart_rim, [])
        self.assertEqual(len(tracker.targets), 1)
        self.assertTrue(tracker.targets[0].locked)

        # 6. 复现 10:56 实测：174m 远距青星 (499.86, -31.07) 与北移 23m 的内圈金星 (491.57, 1.81) 相距 33.91m，仍应 1 对 1 升级。
        tracker2 = AreaTargetTracker(101000)
        obs2 = FieldObservation(
            player_xz=(338.73, -39.07),
            world_bearing_deg=87.1,
            hud_distance_m=174.0,
            horizontal_distance_m=161.3,
            estimated_xz=(499.86, -31.07),
            centered=True,
            seconds=53.77,
            bottom_bound=True,
        )
        (t2,) = tracker2.apply_field_observations([obs2], 53.77)
        assoc3 = tracker2.associate_frame(
            (502.96, 26.85), 180.0, [], minimap_positions=[(491.57, 1.81)], seconds=174.55
        )
        self.assertEqual(assoc3.matched_minimap, ((0, t2.target_id),))
        self.assertEqual(assoc3.new_minimap, ())

    def test_stationary_calibrator_handles_cloud_delay_missing_cone_and_3_rear_targets(self):
        """模拟云游戏延迟转向 + 偶发视锥 None + 3 只背身目标，验证闭环扫视全部精准入库。"""
        geom = CameraGeometry()
        tracker = AreaTargetTracker(101000, geom)
        player_xz = (0.0, 0.0)
        rear_targets = [
            (0.0, 0.0, -210.0),  # 正南 180°
            (-160.0, 5.0, -140.0),  # 西南 ~228°
            (150.0, -5.0, -160.0),  # 东南 ~137°
        ]

        state = {"cam": 0.0, "pending_dx": 0.0, "delay_frames": 0, "t": 0.0, "frame_idx": 0}
        dummy_frame = cv2.UMat(10, 10, cv2.CV_8UC3).get()

        def active_time() -> float:
            return state["t"]

        def turn_camera(dx: int) -> bool:
            state["pending_dx"] += dx
            state["delay_frames"] = 2  # 模拟云游戏 2 帧延迟才生效
            return True

        def loop(time_out, **kwargs):
            for _ in range(math.ceil(time_out / 0.08)):
                state["t"] += 0.08
                state["frame_idx"] += 1
                if state["delay_frames"] > 0:
                    state["delay_frames"] -= 1
                    if state["delay_frames"] == 0 and state["pending_dx"]:
                        state["cam"] = (state["cam"] + state["pending_dx"] / 8.5) % 360.0
                        state["pending_dx"] = 0.0
                dummy_frame.fill(state["frame_idx"])
                yield dummy_frame

        def camera_heading(_frame) -> float | None:
            # 模拟每 9 帧偶发 1 次视锥识别失败返回 None。
            if state["frame_idx"] % 9 == 0:
                return None
            return state["cam"]

        def read_badges(_frame):
            return tuple(_sim_reading(player_xz, 20.0, state["cam"], t, geom) for t in rear_targets)

        calibrator = StationaryCalibrator(
            loop=loop,
            locate=lambda _f: player_xz,
            camera_world_heading=camera_heading,
            turn_camera=turn_camera,
            can_move=lambda: True,
            active_time=active_time,
            read_field_badges=read_badges,
            geom=geom,
            config=CalibratorConfig(max_duration_s=12.0),
        )
        outcome = calibrator.calibrate(tracker)
        self.assertEqual(outcome.aborted_reason, "")
        self.assertEqual(len(tracker.targets), 3)
        self.assertGreaterEqual(outcome.coverage_deg, 250)
        for tx, _, tz in rear_targets:
            best = min(math.dist(t.xz, (tx, tz)) for t in tracker.targets)
            self.assertLess(best, 10.0)

    def test_covered_arcs_wraparound(self):
        arcs = CoveredArcs()
        arcs.mark(350.0, 20.0)
        self.assertEqual(arcs.covered_degrees, 41)
        nxt = arcs.next_target_deg(350.0, 1, 35.0)
        self.assertIsNotNone(nxt)

    def test_calibrated_ellipse_and_green_arrow(self):
        geom = CameraGeometry()
        self.assertEqual(geom, CameraGeometry(580, 580, 2, True, 25, 22))
        for nx, ny, placement in (
            (0.74, 0.70, BadgePlacement.EDGE_RIGHT),
            (0.26, 0.70, BadgePlacement.EDGE_LEFT),
            (0.70, 0.26, BadgePlacement.EDGE_TOP),
            (0.70, 0.74, BadgePlacement.EDGE_BOTTOM),
            (0.79, 0.50, BadgePlacement.INNER),
        ):
            self.assertIs(classify_badge_placement(_make_badge(nx * 960, ny * 540))[0], placement)
        patch_image = np.zeros((24, 48, 3), np.uint8)
        patch_image[:, 20] = 255
        patch_image[:, 21] = (65, 255, 65)
        masked = mask_edge_arrow(patch_image)
        self.assertTrue(np.all(masked[:, 20] == 255))
        self.assertTrue(np.all(masked[:, 21] == 110))
        self.assertIsNone(parse_distance_text("40ml"))
        for name, count, placement, overlap in (
            ("shiny_flight.png", 1, BadgePlacement.EDGE_BOTTOM, False),
            ("shiny_separate_pair.png", 2, BadgePlacement.EDGE_BOTTOM, False),
            ("shiny_overlapping_pair.png", 2, BadgePlacement.EDGE_BOTTOM, True),
            ("shiny_field.jpg", 1, BadgePlacement.INNER, False),
        ):
            frame = cv2.imread(str(FIXTURES / name))
            assert frame is not None
            readings = read_field_badge_readings(frame, tuple(patrol_badges(frame)), read_distance=False)
            self.assertEqual(len(readings), count)
            self.assertTrue(all(r.placement is placement and r.ambiguous == overlap for r in readings))
            if overlap:
                self.assertEqual(sum(not b.minimap for b in special_kibo_badges(frame)), 1)
                ocr = Mock()
                read_field_badge_readings(frame, tuple(patrol_badges(frame)), ocr)
                ocr.assert_not_called()

    def simulate(self, values, reader, *, heading=True, position=(0.0, 0.0)):
        tracker = AreaTargetTracker(101000)
        state = SimpleNamespace(now=0.0, angle=0.0, turns=[])

        def loop(time_out, *, raise_if_time_out):
            self.assertFalse(raise_if_time_out)
            for value in values:
                state.now += 0.1
                yield np.full((8, 8, 3), value, np.uint8)

        def turn(dx):
            state.turns.append(dx)
            state.angle = (state.angle + dx / 8.5) % 360
            return True

        calibrator = StationaryCalibrator(
            loop=loop,
            locate=lambda f: position,
            camera_world_heading=lambda f: state.angle if heading else None,
            turn_camera=turn,
            can_move=lambda: True,
            active_time=lambda: state.now,
            read_field_badges=lambda f: reader(int(f[0, 0, 0]), state.angle),
        )
        return tracker, state, calibrator.calibrate(tracker)

    def test_cloud_duplicate_frames_do_not_vote_and_missing_heading_never_projects(self):
        def read(value, angle):
            return (
                _sim_reading(
                    (0, 0), 10, angle, (0, 0, 215), CameraGeometry(), override_distance_m=275 if value == 1 else 215
                ),
            )

        for values, heading in (([1, 1, 1], True), ([1, 2, 3], False)):
            tracker, state, _ = self.simulate(values, read, heading=heading)
            self.assertFalse(tracker.targets)
            self.assertFalse(state.turns)
        tracker, _, result = self.simulate([1, 1, 1, 2, 3], read)
        self.assertTrue(result.completed_early)
        self.assertEqual(tracker.targets[0].min_distance_m, 215)
        _, _, lost = self.simulate(range(40), read, position=None)
        self.assertEqual(lost.aborted_reason, "location_lost")

    def test_bottom_probe_uses_measured_rotation_and_rejects_rear_flip(self):
        for sign in (-1, 1):

            def read(value, angle):
                r = _sim_reading((0, 0), 36, 0, (0, 0, 67), CameraGeometry())
                self.assertIs(r.placement, BadgePlacement.EDGE_BOTTOM)
                self.assertIsNone(AreaTargetTracker(1).make_observation((0, 0), 0, r, 0, centered=True))
                return (replace(r, center_ref=(480 + sign * angle * 5, 445)),)

            tracker, state, outcome = self.simulate([1, 2, 3, 4], read)
            self.assertGreater(state.turns[0], 0)
            if sign == 1:
                self.assertFalse(tracker.targets)
                self.assertTrue(outcome.vertical_edge_unresolved)
            else:
                (target,) = tracker.targets
                self.assertTrue(target.observations[0].bottom_bound)
                self.assertAlmostEqual(target.xz[1], 76 * math.cos(math.radians(22)))
                r = _sim_reading((50, 0), 0, world_bearing((50, 0), (0, 67)), (0, 0, 67), tracker.geom)
                fix = tracker.make_observation((50, 0), world_bearing((50, 0), (0, 67)), r, 3)
                assert fix is not None
                tracker.apply_field_observations([fix], 3)
                self.assertEqual(len(tracker.targets), 1)
                self.assertLess(math.dist(target.xz, (0, 67)), 1)

    def test_control_exceptions_propagate_from_sampling_and_ocr(self):
        for error in (
            TaskDisabledException(),
            FinishedException(),
            RouteInputReleaseError("release"),
            RoutePause("pause", None),
        ):
            with self.subTest(error=type(error)):
                with self.assertRaises(type(error)):
                    self.simulate([1], Mock(side_effect=error))
                with self.assertRaises(type(error)):
                    make_ocr_recognizer(SimpleNamespace(ocr_lib=Mock(side_effect=error)))(np.zeros((4, 4, 3), np.uint8))

    def test_probe_does_not_wait_or_reuse_stale_inner_or_ambiguous_evidence(self):
        frame = np.zeros((540, 960, 3), np.uint8)
        (edge,) = read_field_badge_readings(frame, [_make_badge(770, 270)])
        (inner,) = read_field_badge_readings(frame, [_make_badge(740, 270)])
        future = Future()
        worker = Mock()
        worker.submit.return_value = future
        probe = _CruiseProbe(worker, Mock())
        probe.sample(frame, (edge,), 0)
        self.assertIsNone(probe.sample(frame, (edge,), 0.1)[0].distance_m)
        worker.submit.assert_called_once()
        future.set_result(("125m", 0.98))
        self.assertEqual(probe.sample(frame, (edge,), 0.2)[0].distance_m, 125)
        probe.sample(frame, (inner,), 0.3)
        self.assertIsNone(probe.sample(frame, (edge,), 0.4)[0].distance_m)
        worker.submit.assert_called_once()
        probe = _CruiseProbe(worker, Mock())
        probe.sample(frame, (edge,), 1)
        self.assertIsNone(probe.sample(frame, (edge,), 2)[0].distance_m)
        for distance, remaining in ((104, 120), (141, 120), (123, 60)):
            reading = replace(edge, distance_m=distance)
            assoc = AreaTargetTracker(1).associate_frame((0, 0), 0, [reading], distance_to_next_waypoint=remaining)
            self.assertIsNone(assoc.urgent_calibration_side)


class PatrolIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(chdir(self.enterContext(TemporaryDirectory())))
        self.enterContext(
            patch("src.tasks.onetime.super_queue_task.shiny_guard", ShinyGuard(Path.cwd() / "holds.json"))
        )
        offline = Future()
        offline.set_result(None)
        self.enterContext(patch("src.gui.patrol_map.request_map", return_value=offline))
        self.enterContext(patch("src.patrol.scheduler.request_map", return_value=offline))
        self.store = PatrolStore()
        plan = self.store.create("Locator", 200000, 2000001)
        self.x, self.z = self.here = plan.origin
        self.plan = self.store.update(
            plan, points=(PatrolPoint(self.x + 5, self.z),), start_height=0, options={"switch_interval": 0}
        )
        self.task = task = Mock(tr=str, paused=False)
        self.session = PatrolTargetSession()
        self.now = self.camera = 0.0
        self.held = set()
        self.sequence = 0
        task.teleport_to.return_value = SimpleNamespace(area_id=plan.area_id, x=self.x, z=self.z)
        task.active_time.side_effect = lambda: self.now
        task._can_drive.return_value = True
        task._set_mounted.return_value = True
        task._face_departure.return_value = True
        task._resting_position.side_effect = lambda locator: locator.locate(self.frame())
        task.executor.interaction = SimpleNamespace(
            send_key_down=lambda key, **kw: self.held.add(key), send_key_up=self.held.remove
        )
        task.next_frame.side_effect = self.frame
        task.loop = self.loop
        task._route_turn.side_effect = self.turn
        task._watch_frames.return_value = nullcontext()

        def locate(locator, frame, **kwargs):
            locator.position = self.here
            return self.here

        self.enterContext(patch.object(MinimapLocator, "locate", locate))
        self.badges = self.enterContext(patch("src.patrol.scheduler.patrol_badges", return_value=()))
        self.ocr = self.enterContext(
            patch("src.patrol.scheduler.make_ocr_recognizer", return_value=Mock(return_value=("125m", 0.99)))
        )
        self.enterContext(
            patch(
                "src.patrol.scheduler.minimap_heading",
                side_effect=lambda *a, **kw: self.camera + plan.area.projection.rotation_deg,
            )
        )

    def frame(self):
        self.sequence += 1
        frame = np.zeros((540, 960, 3), np.uint8)
        frame[0, 0, 0] = self.sequence % 256
        return frame

    def loop(self, time_out, **kwargs):
        for _ in range(math.ceil(time_out * 10)):
            self.now += 0.1
            if "w" in self.held:
                self.here = self.here[0] + 1.2, self.z
            yield self.frame()

    def turn(self, dx, dy):
        self.assertFalse(self.held)
        self.assertEqual(dy, 0)
        self.assertEqual(self.task.progress.state, "running")
        self.camera = (self.camera + dx / 8.5) % 360
        return True

    def scheduler(self, plan=None):
        scheduler = PatrolScheduler(self.task, plan or self.plan)
        scheduler.target_session = self.session
        return scheduler

    def test_off_legacy_json_and_strict_queue_snapshot(self):
        self.badges.return_value = (_make_badge(480, 270),)
        scheduler = PatrolScheduler(self.task, self.plan)
        # The upstream detector requires a second distinct observation.
        scheduler.scan_interval = 0
        with patch("src.image.kibo_hunt.special_kibo_badges", self.badges):
            scheduler.execute()
        doc = json.loads((self.task.progress.report / "report.json").read_bytes())
        self.assertEqual(
            set(doc),
            {
                "patrol",
                "started",
                "finished",
                "active_seconds",
                "status",
                "error",
                "position",
                "completed_segments",
                "current_segment",
                "discoveries",
                "track",
                "map",
            },
        )
        (found,) = doc["discoveries"]
        self.assertEqual(set(found), {"xz", "source", "segment", "seconds", "area_id", "subroute", "bearing"})
        self.assertEqual(found["source"], "sighting")
        self.ocr.assert_not_called()
        self.task._route_turn.assert_not_called()
        for value in (Mock(), 1, False, True):
            task = RunPatrolTask(Mock(), SimpleNamespace(tr=str))
            key = self.plan.directory.name
            task.config = {task.route_config_key: [key, key], "超视距定位": value}
            snapshots = []

            def entry(folder):
                snapshots.append((host._target_session, host._checkpoint))
                task.config["超视距定位"] = value is not True

            host = patrol_host(executor=task.executor)
            host.run_patrol = entry
            host.ensure_main = Mock()
            task.info_set = Mock()
            task.run()
            self.assertEqual(len(snapshots), 2)
            self.assertIs(snapshots[0][0], snapshots[1][0])
            self.assertEqual(isinstance(snapshots[0][0], PatrolTargetSession), value is True)
            self.assertIsNot(snapshots[0][1], snapshots[1][1])
            self.assertIsNone(host._target_session)
            self.assertIsNone(host._checkpoint)

    def test_real_stationary_loop_at_start_after_lift_and_finish_with_session_dedup(self):
        self.plan = replace(self.plan, start_height=2.4, points=(PatrolPoint(self.x + 5, self.z, -2.4),))

        def badges(frame):
            u = 480 + 580 * math.tan(math.radians(12 - self.camera))
            return (_make_badge(u, 270),)

        self.badges.side_effect = badges
        scheduler = self.scheduler()
        events = []
        original = StationaryCalibrator.calibrate

        def record(calibrator, tracker, **kwargs):
            self.assertFalse(self.held)
            self.assertIsNone(scheduler._lifting_until)
            self.assertIsNone(scheduler._speed_sample)
            events.append((scheduler.segment, scheduler._arrived))
            return original(calibrator, tracker, **kwargs)

        with patch.object(StationaryCalibrator, "calibrate", record):
            scheduler.execute()
        self.assertEqual(events, [(None, False), (0, True), (None, True)])
        self.task._route_turn.assert_called_once()
        (found,) = self.task.progress.discoveries
        self.assertEqual(found.source, "field")
        self.assertLess(math.dist(found.xz, project_polar_xz(self.plan.origin, 12, 125)), 1)
        self.assertFalse(self.held)
        other = self.scheduler()
        other.execute()
        doc = json.loads((self.task.progress.report / "report.json").read_bytes())
        self.assertEqual(doc["discoveries"], [])
        self.assertEqual(len(doc["session_targets"]), 1)
        self.assertEqual(doc["session_targets"][0]["source"], "field")

    def test_queue_final_calibration_retries_only_the_last_subroute_and_keeps_actions(self):
        key = self.plan.directory.name
        plan = self.store.merge("Both", [key, key])
        task = patrol_host(plan, calibration=True)
        task._window_open = task._can_drive = Mock(return_value=True)
        task.teleport_to = self.task.teleport_to
        task._set_mounted = task._ensure_airborne = task._resting_position = Mock(return_value=True)
        task.next_frame = self.task.next_frame
        task.logger = Mock()
        actions, events = [], []

        def calibrate(scheduler):
            events.append((scheduler.subroute, scheduler.segment, scheduler._arrived))
            if len(events) == 5:
                raise RoutePathBlocked("finish")

        with (
            patch.object(BaseRouteTask, "ensure_main"),
            patch.object(PatrolScheduler, "_calibrate", calibrate),
            patch.object(PatrolScheduler, "approach", return_value=None),
            patch.object(PatrolScheduler, "on_point", lambda _, index, point: actions.append(index)),
        ):
            task.run()
        self.assertEqual(
            events,
            [
                (0, None, False),
                (0, 0, True),
                (1, None, False),
                (1, 1, True),
                (1, None, True),
                (1, None, False),
                (1, 1, True),
                (1, None, True),
            ],
        )
        self.assertEqual(actions, [0, 1])
        assert task.progress is not None
        self.assertEqual(task.progress.state, "completed")
        self.assertEqual(task.progress.completed, {0, 1})
        task.executor.sleep.assert_called_once_with(1)

    def test_queue_identity_is_shared_across_groups_but_never_across_accounts_or_launches(self):
        self.enterContext(patch.object(accounts, "_STORE_PATH", str(Path.cwd() / "accounts.json")))
        self.enterContext(patch.object(accounts, "_CACHE_MTIME", accounts._UNSET))
        self.enterContext(patch.object(accounts, "_CACHE_DATA", accounts._new_store()))
        accounts.sync_account_list_text("A\nB")
        first, second = accounts.registered_accounts()
        task = patrol_host()
        task.ensure_main = Mock()
        member = patrol_plan({"巡游队列": [self.plan.directory.name], "超视距定位": True}).members[0]
        plan = Plan((member, member.copy_row(), member.copy_row()), repeat=False, production=False)
        sessions, checkpoints, owners = [], [], []

        def visit(folder):
            owners.append(task.current_account_id)
            sessions.append(task._target_session)
            checkpoints.append(task._checkpoint)

        task.run_patrol = visit
        for identity in (first, second, first):
            # Each launch has one fixed identity. Even a return to A starts new tracking.
            bind_session(task, identity)
            task.pending_plan = plan
            task.run()
            self.assertIsNone(task._patrol_context)
        self.assertEqual(owners, [first] * 3 + [second] * 3 + [first] * 3)
        self.assertEqual(len(sessions), 9)
        self.assertEqual(len(set(map(id, checkpoints))), 9)
        for offset in (0, 3, 6):
            self.assertIs(sessions[offset], sessions[offset + 1])
            self.assertIs(sessions[offset], sessions[offset + 2])
        self.assertEqual(len(set(map(id, sessions))), 3)

    def test_capture_change_invalidates_votes_not_world_targets(self):
        tracker = self.session.tracker(self.plan.area_id)
        locked = tracker.register_minimap_fix(self.here, 0)
        scheduler = self.scheduler()
        scheduler._started = 0
        scheduler.locator = MinimapLocator(self.plan.area, self.here)
        self.task.executor.method.stream_frame_id = ("track-1", 1)
        scheduler.observe(self.frame(), self.here)
        scheduler._hint_side = BadgePlacement.EDGE_RIGHT
        self.task.executor.method.stream_frame_id = ("track-2", 1)
        with self.assertRaises(RouteNavigationError):
            scheduler.observe(self.frame(), self.here)
        self.assertIsNone(scheduler._hint_side)
        self.assertIs(locked.activity, HudActivity.HISTORICAL)
        self.assertTrue(locked.locked)
        self.assertEqual(locked.xz, self.here)

    def test_abandoned_subroute_keeps_claimed_target_through_deferral_and_duplicate_slots(self):
        task = patrol_host(self.plan, self.plan, calibration=True)
        task._window_open = task._can_drive = Mock(return_value=True)
        task.logger = Mock()
        slots, sessions = [], []
        reports = []

        def fly(scheduler, index):
            session = scheduler.target_session
            sessions.append(session)
            slots.append(scheduler.checkpoint)
            tracker = session.tracker(self.plan.area_id)
            fix = tracker.targets[0] if tracker.targets else tracker.register_minimap_fix(self.here, len(slots))
            scheduler._record_target(fix)
            if scheduler.checkpoint is slots[0]:
                raise RoutePathBlocked("unreachable")
            scheduler.completed.add(0)

        def report(progress, *args, **kwargs):
            reports.append(progress)
            return Path("report")

        with (
            patch.object(BaseRouteTask, "ensure_main"),
            patch.object(PatrolScheduler, "run_subroute", fly),
            patch.object(PatrolTargetSession, "mark_session_reloaded") as reload_session,
            patch("src.patrol.scheduler.save_report", report),
        ):
            task.run()
        reload_session.assert_not_called()
        self.assertEqual(len(slots), 7)
        self.assertIsNot(slots[0], slots[3])
        self.assertIs(slots[0], slots[-1])
        self.assertTrue(all(session is sessions[0] for session in sessions))
        self.assertEqual([result.state for result in reports], ["failed", "completed", "failed"])
        self.assertEqual(len(reports[0].discoveries), 1)
        self.assertFalse(reports[1].discoveries)
        self.assertEqual(reports[2].discoveries, reports[0].discoveries)
        self.assertEqual(reports[2].failed_subroutes, ((1, "unreachable"),))
        self.assertEqual(len(slots[0].target_indices), 1)
        self.assertFalse(slots[3].target_indices)

    def test_custom_meta_detect_and_on_frame_are_independent_of_target_tracking(self):
        (self.plan.directory / "meta.py").write_text(
            "from src.patrol import PatrolScheduler\n"
            "class Workshop(PatrolScheduler):\n"
            "    def detect(self, frame):\n"
            "        yield from super().detect(frame)\n"
            "        yield self.locator.position, 'sighting'\n"
            "    def on_frame(self, frame):\n"
            "        self.task.hook(self._calibrating)\n"
            "        super().on_frame(frame)\n"
            "    def approach(self, point):\n"
            "        self.task.custom_approach()\n"
            "META = {'scheduler': Workshop}\n",
            encoding="utf-8",
        )
        self.task._target_session = self.session
        self.badges.return_value = (_make_badge(480, 270),)
        self.ocr.return_value.return_value = ("4m", 0.99)
        RunPatrolTask.run_patrol(self.task, self.plan.directory)
        self.task.hook.assert_any_call(True)
        self.task.custom_approach.assert_called_once()
        self.task._follow_line.assert_not_called()
        self.assertEqual([d.source for d in self.task.progress.discoveries], ["sighting", "field"])

    def test_multisubroute_checkpoint_and_failure_jitter_suppression(self):
        plan = self.store.merge("Same area", [self.plan.directory.name, self.plan.directory.name])
        checkpoint = PatrolCheckpoint()
        tracker = self.session.tracker(plan.area_id)
        fix = tracker.register_minimap_fix(self.here, 0)

        def fail(scheduler, index, point):
            scheduler._record_target(fix)
            scheduler.mark(fix.xz, "sighting")
            if index == 1:
                raise RoutePathBlocked("retry")

        with (
            patch.object(PatrolScheduler, "on_point", fail),
            patch("src.patrol.scheduler.save_report", return_value=Path("partial")) as save,
        ):
            for offset in (0, 0.5, 1):
                fix.xz = self.x + offset, self.z
                scheduler = self.scheduler(plan)
                scheduler.checkpoint = checkpoint
                with self.assertRaises(RoutePathBlocked):
                    scheduler.execute()
                self.assertEqual(checkpoint.target_indices, {(plan.area_id, fix.target_id): 0})
                self.assertEqual(len(self.task.progress.discoveries), 2)
                self.assertEqual(self.task.progress.discoveries[0].xz, fix.xz)
            save.assert_called_once()
            self.assertEqual(save.call_args.kwargs["session_targets"][0]["target_id"], fix.target_id)
            self.assertEqual(self.task.teleport_to.call_count, 4)
        items = Discoveries()
        items.restore_slot_state(self.task.progress.discoveries, checkpoint.target_indices)
        items.add((self.x + 100, self.z), "sighting", 1, 30, area_id=plan.area_id)
        self.assertEqual(len(items.items), 3)
        self.assertEqual(items.export_slot_state(), checkpoint.target_indices)

    def test_minimap_upgrade_survives_duplicate_slots_and_never_merges_custom_points(self):
        tracker = self.session.tracker(self.plan.area_id)
        obs = tracker.make_observation(
            self.here, 0, _sim_reading(self.here, 0, 0, (self.x, 0, self.z + 8), tracker.geom), 0
        )
        assert obs is not None
        (target,) = tracker.apply_field_observations([obs], 0)
        first, second, third = self.scheduler(), self.scheduler(), self.scheduler()
        for scheduler in (first, second, third):
            scheduler._started = 0
        first._record_target(target)
        second._record_target(target)
        self.assertFalse(second.discoveries.items)
        second._record_target(tracker.register_minimap_fix(self.here, 1, target_id=target.target_id))
        second.mark(self.here, "minimap")
        third._record_target(target)
        self.assertEqual(first.discoveries.items[0].source, "field")
        self.assertEqual([item.source for item in second.discoveries.items], ["minimap", "minimap"])
        self.assertFalse(third.discoveries.items)
        other = self.session.tracker(100000).register_minimap_fix(self.here, 2)
        self.assertEqual(other.target_id, target.target_id)
        self.assertTrue(self.session.claim_report(other))

    def test_field_color_live_legend_and_session_extent(self):
        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        tab = PatrolTab(self.store)
        self.addCleanup(tab.close)
        tab.resize(950, 700)
        tab.show()
        app.processEvents()
        item = Discovery((self.x, self.z + 20), "field", 1, 1, self.plan.area_id, 1)
        progress = Progress(self.plan, "running", 0, frozenset(), self.here, (item,), None)
        task = SimpleNamespace(enabled=True, running=False, progress=progress)
        tab.executor = Mock(current_task=task)
        tab.executor.get_task_by_class.return_value = task
        tab._sync()
        tab.canvas.fit()
        self.assertIn("青星", tab.hint.text())
        self.assertIn("特殊奇波 1", tab.status.text())
        pos = tab.canvas.to_screen(item.xz).toPoint()
        pixmap = tab.canvas.grab()
        self.assertEqual(pixmap.toImage().pixelColor(pos * pixmap.devicePixelRatio()).name(), FIELD)
        args = (progress, datetime.now(), 1, [])
        plain = save_report(*args, session_targets=[])
        full = save_report(*args, session_targets=[{"xz": [9999, 9999]}])
        self.assertNotIn("session_targets", json.loads((plain / "report.json").read_bytes()))
        self.assertEqual((plain / "map.png").read_bytes(), (full / "map.png").read_bytes())
        with Image.open(full / "map.png") as image:
            self.assertIn(ImageColor.getrgb(FIELD), {color for _, color in image.getcolors(1 << 20) or []})

    def prepare_cruise(self):
        point = PatrolPoint(self.x + 105, self.z)
        scheduler = self.scheduler(replace(self.plan, points=(point,)))
        scheduler._started = 0
        scheduler.locator = _TrackingLocator(self.plan.area, self.here, scheduler.observe)
        scheduler.segment = 0
        scheduler._speed_sample = 0.0, 105.0
        scheduler._publish()
        self.badges.return_value = (_make_badge(792, 270),)
        self.task._follow_line.side_effect = lambda *args, **kw: RouteNavigationMixin._follow_line(
            self.task, *args, **kw
        )
        self.enterContext(
            patch("src.route.navigation.minimap_heading", return_value=90 + self.plan.area.projection.rotation_deg)
        )
        future = Future()
        future.set_result(("125m", 0.97))
        worker = self.enterContext(patch("src.patrol.scheduler.ThreadPoolExecutor"))
        worker.return_value.__enter__.return_value.submit.return_value = future
        return scheduler, point

    def test_urgent_cruise_releases_once_settles_realigns_and_preserves_speed(self):
        scheduler, point = self.prepare_cruise()
        samples = []

        def calibrate(tracker, *, hint_side):
            self.assertFalse(self.held)
            self.assertIs(hint_side, BadgePlacement.EDGE_RIGHT)
            self.assertIsNone(scheduler._speed_sample)
            self.assertEqual(self.task._resting_position.call_count, 1)
            self.assertGreater(math.dist(self.here, point.xz), 60)
            samples.append(scheduler._speed)
            self.now += 5.9
            return CalibrationOutcome((), 1, 50, True)

        with patch.object(StationaryCalibrator, "calibrate", side_effect=calibrate) as calibrator:
            scheduler.approach(point)
        self.assertEqual(samples, [12])
        self.assertAlmostEqual(scheduler._speed, 12, delta=1)
        self.assertIsNone(scheduler._probe)
        self.assertFalse(self.held)
        self.assertLessEqual(math.dist(self.here, point.xz), 10)
        calibrator.assert_called_once()
        self.task._follow_line.assert_called_once()
        # The upstream 6 m tolerance can require an extra close-range nudge.
        self.assertEqual(sum("line" in c.kwargs for c in self.task._face_departure.call_args_list), 2)
        self.assertLessEqual(math.dist(self.here, point.xz), scheduler.arrival_radius)
        self.ocr.return_value.assert_not_called()

    def test_rejected_release_never_calibrates_or_turns(self):
        scheduler, point = self.prepare_cruise()
        self.task.executor.interaction.send_key_up = Mock(return_value=False)
        with (
            patch.object(StationaryCalibrator, "calibrate") as calibrator,
            self.assertRaises(RouteInputReleaseError) as error,
        ):
            scheduler.approach(point)
        self.assertEqual(error.exception.pending, {"w"})
        calibrator.assert_not_called()
        self.task._route_turn.assert_not_called()
        self.task._resting_position.assert_not_called()
        self.assertIsNone(scheduler._probe)

    def test_initial_departure_unconfirmed_does_not_abort_cruise(self):
        scheduler, point = self.prepare_cruise()
        self.task._face_departure.side_effect = lambda *a, **kw: self.task._face_departure.call_count > 1
        with patch.object(StationaryCalibrator, "calibrate", return_value=CalibrationOutcome((), 0, 0, True)):
            scheduler.approach(point)
        self.assertFalse(self.held)
        self.assertEqual(sum("line" in c.kwargs for c in self.task._face_departure.call_args_list), 2)
        self.assertLessEqual(math.dist(self.here, point.xz), scheduler.arrival_radius)

    def test_switch_and_height_guards_custom_approach_and_realign_failure(self):
        scheduler, point = self.prepare_cruise()
        scheduler._probe = Mock()
        scheduler._urgent_side = BadgePlacement.EDGE_RIGHT
        keys = Mock(held={"w"})
        scheduler._switch_until = 1
        self.assertFalse(scheduler._pause_cruise(self.here, keys))
        scheduler._switch_until = 0
        scheduler._lifting_until = 1
        self.assertFalse(scheduler._pause_cruise(self.here, keys))
        scheduler._lifting_until = None
        for held in ({"space"}, {"w", "space"}, {"s", "space"}, {"ctrl"}, set()):
            keys.held = held
            self.assertFalse(scheduler._pause_cruise(self.here, keys))
        keys.set.assert_not_called()
        scheduler._probe = None
        scheduler.change_height(-4)
        self.task._route_turn.assert_not_called()
        self.ocr.assert_not_called()
        self.assertFalse(self.held)
        self.task._face_departure.side_effect = [True, False]
        with (
            patch.object(StationaryCalibrator, "calibrate", return_value=CalibrationOutcome((), 0, 0, True)),
            self.assertRaises(RouteNavigationError),
        ):
            scheduler.approach(point)
        self.assertFalse(self.held)
        self.assertEqual(self.task._face_departure.call_count, 2)

        class Custom(PatrolScheduler):
            def approach(self, point):
                super().approach(point)

        custom = Custom(self.task, scheduler.plan)
        custom.target_session = self.session
        custom.locator = scheduler.locator
        custom.segment = 0
        self.task._follow_line.side_effect = TaskDisabledException()
        with self.assertRaises(TaskDisabledException):
            custom.approach(point)
        self.assertNotIn("cruise_pause", self.task._follow_line.call_args.kwargs)

    def test_stop_keeps_session_and_suppresses_only_default_switch(self):
        scheduler = self.scheduler(replace(self.plan, options={"switch_interval": 0.2}))
        tracker = self.session.tracker(self.plan.area_id)
        tracker.register_minimap_fix(self.here, 0)

        def stop(tracker, **kwargs):
            scheduler.segment = 0
            scheduler._arrived = True
            scheduler.on_frame(self.frame())
            raise RoutePause("pause", None)

        with patch.object(StationaryCalibrator, "calibrate", side_effect=stop), self.assertRaises(RoutePause):
            scheduler.execute()
        self.assertFalse(scheduler._calibrating)
        self.task.send_key.assert_not_called()
        doc = json.loads((self.task.progress.report / "report.json").read_bytes())
        self.assertEqual(doc["status"], "stopped")
        self.assertEqual(len(doc["session_targets"]), 1)
        self.assertFalse(doc["discoveries"])

    def test_high_altitude_bounds_use_parallax_even_when_estimates_are_far_apart(self):
        tracker = self.session.tracker(self.plan.area_id)
        for i, position in enumerate(((0, 0), (40, 40))):
            bearing = world_bearing(position, (0, 40))
            reading = _sim_reading(position, 90, bearing, (0, 0, 40), tracker.geom)
            fix = tracker.make_observation(position, bearing, reading, i, centered=True, front_bottom=True)
            assert fix is not None
            tracker.apply_field_observations([fix], i)
            if i == 0:
                self.assertGreater(math.dist(fix.estimated_xz, (0, 40)), 40)
                self.assertEqual(tracker.associate_frame(position, bearing, (), [(0, 40)]).matched_minimap, ((0, 1),))
        (target,) = tracker.targets
        self.assertLess(math.dist(target.xz, (0, 40)), 0.1)
        self.assertEqual(len(target.observations), 2)
        tracker.age_hud(40)
        self.assertIs(target.activity, HudActivity.HISTORICAL)
        self.assertEqual(len(self.session.export_area_targets(self.plan.area_id)), 1)

    def test_rim_and_inner_pair_keep_ids_and_map_bearings(self):
        scheduler = self.scheduler()
        scheduler._started = 0
        scheduler.locator = MinimapLocator(self.plan.area, self.here)
        scheduler.locator.scale = 1.6 * scheduler.locator.ratio

        def observe(ears):
            self.now += 1
            self.badges.return_value = tuple(ShinyBadge(x - 8, y - 4, 12.5, 13.5, 0.9, True) for x, y in ears)
            scheduler.observe(self.frame(), self.here)

        observe([(96, 36), (108, 52)])
        first, second = scheduler.discoveries.items
        self.assertNotEqual(first.bearing, second.bearing)
        self.assertEqual((first.source, second.source), ("sighting", "sighting"))
        observe([(108, 52), (96, 36)])
        observe([(94, 55), (87, 46)])
        self.assertEqual([item.source for item in scheduler.discoveries.items], ["minimap", "minimap"])
        self.assertEqual(
            scheduler.discoveries.export_slot_state(), {(self.plan.area_id, 1): 0, (self.plan.area_id, 2): 1}
        )

    def test_no_pause_during_stall_climb_or_backward_escape(self):
        scheduler, point = self.prepare_cruise()
        held = []

        def stalled(time_out, **kwargs):
            for _ in range(48):
                self.now += 0.1
                if self.now < 1:
                    self.badges.return_value = ()
                else:
                    self.badges.return_value = (_make_badge(792, 270),)
                held.append(set(self.held))
                yield self.frame()
            raise TaskDisabledException()

        self.task.loop = stalled
        with patch.object(StationaryCalibrator, "calibrate") as calibrator, self.assertRaises(TaskDisabledException):
            scheduler.approach(point)
        self.assertIn({"w", "space"}, held)
        self.assertIn({"s", "space"}, held)
        self.assertFalse(self.held)
        calibrator.assert_not_called()

    def test_legacy_and_stable_discoveries_keep_separate_indices_after_resume(self):
        tracker = self.session.tracker(self.plan.area_id)
        target = tracker.register_minimap_fix(self.here, 0)
        items = Discoveries()
        items.add(self.here, "sighting", 0, 0, area_id=self.plan.area_id)
        items.upsert_target(target, 1, 1)
        copy = Discoveries()
        copy.restore_slot_state(items.items, items.export_slot_state())
        copy.add(self.here, "minimap", 2, 2, area_id=self.plan.area_id)
        self.assertEqual(len(copy.items), 3)
        self.assertEqual(copy.export_slot_state(), {(self.plan.area_id, 1): 1})
        self.assertTrue(self.session.claim_report(target))
        for delta in (1, 8, 15):
            target.xz = (self.x + delta, self.z)
            self.assertFalse(self.session.claim_report(target))
        target.xz = (self.x + 16, self.z)
        self.assertTrue(self.session.claim_report(target))

    def test_cancel_mid_sweep_saves_only_confirmed_observations(self):
        scheduler = self.scheduler()
        self.badges.return_value = (_make_badge(620, 270), _make_badge(792, 270))
        self.task._route_turn.side_effect = TaskDisabledException("stop after two samples")
        with self.assertRaises(TaskDisabledException):
            scheduler.execute()
        doc = json.loads((self.task.progress.report / "report.json").read_bytes())
        self.assertEqual(doc["status"], "stopped")
        (target,) = doc["session_targets"]
        self.assertEqual(target["source"], "field")
        self.assertEqual(target["min_distance_m"], 125)
        self.assertEqual(self.task._route_turn.call_count, 1)
        self.assertFalse(self.held)

    def test_default_switch_waits_for_safe_window_but_custom_hook_receives_frames(self):
        scheduler = self.scheduler(replace(self.plan, options={"switch_interval": 0.2}))
        scheduler._started = 0
        scheduler.locator = _TrackingLocator(self.plan.area, self.here, scheduler.observe)
        scheduler.segment = 0
        scheduler._arrived = True
        scheduler.position = self.here
        with patch("src.patrol.scheduler.TeamManager.team_state", return_value=(True, 2, 3)):
            scheduler.on_frame(self.frame())
        self.task.send_key.assert_called_once()
        scheduler.on_frame = Mock(wraps=scheduler.on_frame)
        scheduler._calibrate()
        self.assertGreaterEqual(self.now, 0.8)
        self.assertGreater(scheduler.on_frame.call_count, 1)
        self.task.send_key.assert_called_once()
        self.assertFalse(scheduler._calibrating)


if __name__ == "__main__":
    unittest.main()
