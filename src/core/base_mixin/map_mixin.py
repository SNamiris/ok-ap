"""Map navigation and verified fast travel, shared by game tasks."""

import math
import unicodedata
from contextlib import suppress
from difflib import SequenceMatcher
from itertools import chain

from ok import Box
from opencc import OpenCC

from src.core.base_mixin._typing import TaskMixinBase
from src.core.base_mixin.runtime_mixin import FocusRecoveryFailed, RuntimeMixin
from src.data.game_map import Waypoint, map_catalog
from src.data.page import page_main, page_menu
from src.image.button_detector import ButtonThresholds
from src.image.map_location import MapView, PlayerPosition, locate_map_view, locate_player, player_arrow
from src.image.route_navigation import party_and_minimap_visible
from src.image.stability import hamming_distance, perceptual_hash
from src.interaction.child_session import is_child_session_interaction, is_child_session_window
from src.interaction.game_interaction import GameInteraction
from src.interaction.key import InputReleaseError, release_held_input
from src.interaction.mouse import (
    InputFocusError,
    active_and_send_mouse_delta,
    click_down,
    click_up,
    require_foreground,
    smooth_drag,
)


class MapUnavailableError(RuntimeError):
    """The requested map action could not be verified on screen."""


class MapLockedError(MapUnavailableError):
    """The game explicitly reported that the requested region is locked."""


class WaypointLockedError(MapUnavailableError):
    """The selected waypoint is locked or offers tracking only."""


class MapLocalizationError(MapUnavailableError):
    """Too little terrain or player-marker evidence for a reliable position."""


class MapArrivalTimeout(MapUnavailableError):
    """Travel was requested, but the HUD did not stabilize within the wait."""


_SIMPLIFY = OpenCC("t2s")
TITLE = (0.015, 0.009, 0.24, 0.079)
WORLD_BUTTON = (0.86, 0.915, 0.995, 0.985)
PANEL_TITLE = (0.782, 0.028, 0.992, 0.097)
PANEL_ACTIONS = (0.754, 0.835, 0.991, 0.976)
MARKER_LIST = (0.595, 0.475, 0.805, 0.765)
SWITCH_NOTICES = (0.16, 0.18, 0.84, 0.82)
# Keep both ends clear of map controls even at the maximum pan of ±33% width and ±30% height.
PAN_STARTS = ((0.405, 0.42), (0.555, 0.56), (0.565, 0.41))
PAN_MIN_MOTION = 8 / 1080  # Fraction of the frame height.
PAN_IDLE_SECONDS = 18
PAN_TOTAL_SECONDS = 90
POSITION_READ_SECONDS = 12
MAX_MAP_FOCUS_RECOVERIES = 2
HOME_SIGNS = {70103: "ranch", 70104: "house", 70105: "garden", 70106: "square"}
# World-map badges in the supported client. Prefer the actual label; always verify the resulting atlas.
WORLD_BADGES = {100000: (0.47, 0.47), 101000: (0.585, 0.67), 200000: (0.418, 0.70)}
TRAVEL_STYLE = ButtonThresholds.for_button(
    name="map_travel",
    text_hsv=((0, 0, 170), (180, 100, 255)),
    backdrop_hsv=((0, 0, 24), (180, 100, 110)),
    min_backdrop_ratio=0.65,
    center_x_range=(0.12, 0.88),
)


def _label(text):
    # OCR can mix traditional and simplified characters in the same map label.
    text = _SIMPLIFY.convert(unicodedata.normalize("NFKC", text))
    return "".join(c for c in text.casefold() if c.isalnum())


def _named_box(boxes, names, other_names=()):
    targets = {_label(name) for name in names if name}
    alternatives = {_label(name) for name in other_names if name}
    scores = []
    for box in boxes:
        label = _label(box.name)
        if not label or not targets or label in alternatives:
            continue
        score = max(SequenceMatcher(None, label, target).ratio() for target in targets)
        if score >= 0.83 and (
            label in targets
            or all(score - SequenceMatcher(None, label, other).ratio() >= 0.10 for other in alternatives)
        ):
            scores.append((score, box))
    scores.sort(key=lambda item: item[0], reverse=True)
    if scores and (len(scores) == 1 or scores[0][0] - scores[1][0] >= 0.10):
        return scores[0][1]
    return None


def _map_focus_recovery(task: TaskMixinBase, area, deadline):
    """固定读图开始时的设备和窗口，局部恢复也计入原操作时限。"""
    device, window = task.executor.interaction, task.hwnd

    def recover(error: InputFocusError):
        if task.executor.interaction is not device or task.hwnd is not window:
            raise FocusRecoveryFailed(task.tr("游戏窗口或输入设备已变化，请重新连接。")) from error
        remaining = deadline - task.active_time()
        if remaining <= 0:
            raise error
        task.recover_input_focus(
            error,
            lambda fresh: locate_map_view(fresh, area) is not None,
            time_out=min(RuntimeMixin.FOCUS_RECOVERY_TIMEOUT, remaining),
        )

    return recover


class MapMixin(TaskMixinBase):
    def _map_names(self, kind, entry):
        return [entry.name, *self.lang.map_names.matchers_for_all_locales(f"{kind}_{entry.id}")]

    def _map_text(self, frame, key, region):
        matches = self.lang.map_ui.matchers_for_all_locales(key)
        return self.ocr(*region, frame=frame, match=matches) if matches else []

    def _map_hud(self, frame):
        return frame is not None and self._ui_page_appear_in_frame(page_main, frame)

    def map_panel_visible(self, frame) -> bool:
        """地图标题、进出家园弹窗或可配准的地图地形允许按 Esc 返回。"""
        return bool(
            self._map_text(frame, "region_title", TITLE)
            or self._map_text(frame, "world_title", TITLE)
            or self._map_text(frame, "leave_home", (0.31, 0.44, 0.69, 0.55))
            or self._map_text(frame, "enter_home", (0.31, 0.44, 0.69, 0.55))
            or locate_map_view(frame) is not None
        )

    def _return_map_hud(self):
        """Unwind only recognized map screens and their overlays, one Esc per observed transition."""
        for frame in self.loop(time_out=9, raise_if_time_out=False):
            if frame is None:
                continue
            if self.is_loading_screen(frame):
                # A previous travel request can still be loading when the route retries.
                return self._arrival_hud()
            if self._map_hud(frame):
                return
            if self.map_panel_visible(frame) or self._ui_page_appear_in_frame(page_menu, frame):
                self.send_key("esc", down_time=0.08, after_sleep=0.45)
            elif party_and_minimap_visible(frame):
                return
            else:
                self.sleep(0.12)
        raise MapUnavailableError("Could not return from the map to the game HUD")

    def _region_view(self, area, *, switching=False, prior_locks=None):
        """地图入口、世界地图和区域地形逐帧核实。切换后不再点击旧地图的坐标。"""
        for frame in self.loop(time_out=16 if switching else 7, raise_if_time_out=False):
            if frame is None or self.is_loading_screen(frame):
                continue
            if view := locate_map_view(frame, area):
                return view
            if not switching:
                continue
            if prior_locks is not None:
                for notice in self._map_text(frame, "locked", SWITCH_NOTICES):
                    if not any(
                        old.name == notice.name and math.dist(old.center(), notice.center()) < notice.height
                        for old in prior_locks
                    ):
                        raise MapLockedError(f"Map {area.id} is locked")
            if self._map_text(frame, "world_title", TITLE):
                labels = self.ocr(0.10, 0.16, 0.90, 0.84, frame=frame)
                h, w = frame.shape[:2]
                if label := _named_box(labels, self._map_names("area", area)):
                    x, y = label.center()
                elif area.id in WORLD_BADGES:
                    bx, by = WORLD_BADGES[area.id]
                    x, y = round(w * bx), round(h * by)
                else:
                    raise MapUnavailableError(f"No world-map entry for {area.name}")
                locks = self._map_text(frame, "locked", SWITCH_NOTICES)
                for lock in locks:
                    lx, ly = lock.center()
                    if abs(lx - x) < 0.065 * w and -0.09 * h < ly - y < 0.055 * h:
                        raise MapLockedError(f"Map {area.id} is locked")
                if prior_locks is None:
                    prior_locks = locks
                self.click(x, y, after_sleep=0.6)
            elif prior_locks is None and (button := self._map_text(frame, "world_title", WORLD_BUTTON)):
                self.click(button[0], after_sleep=0.45)
        raise MapLocalizationError(f"Could not register terrain for map {area.id}")

    def _open_player_map(self):
        self._return_map_hud()
        next_press = 0
        for frame in self.loop(time_out=9, raise_if_time_out=False):
            if frame is None or self.is_loading_screen(frame):
                continue
            if self._map_text(frame, "region_title", TITLE) or self._map_text(frame, "world_title", WORLD_BUTTON):
                # 按 M 可能直接打开上次的详情，遮住世界地图入口。
                if self._map_text(frame, "track", PANEL_ACTIONS) or self._map_text(frame, "travel", PANEL_ACTIONS):
                    self.send_key("esc", down_time=0.08, after_sleep=0.4)
                    continue
                return
            if self.active_time() >= next_press and (self._map_hud(frame) or party_and_minimap_visible(frame)):
                self.send_key("m", down_time=0.09)
                next_press = self.active_time() + 1.7
            self.sleep(0.12)
        raise MapUnavailableError("M did not open the player's map")

    def _read_map_position(self, area=None):
        previous = None
        started = self.active_time()
        recover = _map_focus_recovery(self, area, started + POSITION_READ_SECONDS)
        pan_count = 0
        recoveries = 0
        before_pan = None
        zoomed = None
        for frame in self.loop(time_out=POSITION_READ_SECONDS, raise_if_time_out=False):
            if frame is None or self.is_loading_screen(frame):
                previous = None
                continue
            view = locate_map_view(frame, area)
            pose = locate_player(frame, view, recentered=not (pan_count or recoveries)) if view else None
            if (
                pose
                and previous
                and previous.area_id == pose.area_id
                and math.hypot(previous.x - pose.x, previous.z - pose.z) < 0.60
                and abs((previous.heading_deg - pose.heading_deg + 180) % 360 - 180) < 8
            ):
                return pose
            previous = pose
            if pose:
                continue
            try:
                if view and (button := player_arrow(frame, offscreen=True)):
                    h, w = frame.shape[:2]
                    self.click_relative(button[0] / w, button[1] / h, after_sleep=0.45)
                    continue
                if (
                    (zoomed is not None and hamming_distance(zoomed, perceptual_hash(frame)) > 5)
                    or self.active_time() - started <= (7 if pan_count else 3.5)
                    or not self._map_text(frame, "region_title", TITLE)
                ):
                    continue
                # Terrain registration can itself be missing here. Compare the map image before retrying.
                current = perceptual_hash(frame)
                unchanged = before_pan is not None and hamming_distance(before_pan, current) <= 5
                if pan_count == 0 or (unchanged and pan_count < len(PAN_STARTS)):
                    h, w = frame.shape[:2]
                    self._pan_map(w, h, 0.16 * w, -0.12 * h, origin=PAN_STARTS[pan_count])
                    before_pan = current
                    pan_count += 1
                else:
                    # Separate nearby markers that continued to obscure the arrow after panning.
                    self.click_relative(0.607, 0.933, after_sleep=0.45)
                    zoomed = current
            except InputFocusError as exc:
                if recoveries >= MAX_MAP_FOCUS_RECOVERIES:
                    raise
                recover(exc)
                recoveries += 1
                # 半次拖动也可能改变地图中心，旧位置与图像指纹都已失效。
                previous = before_pan = zoomed = None
                pan_count = 0
        raise MapLocalizationError("Player arrow and terrain did not yield two consistent observations")

    def _on_arrival_map(self, position: PlayerPosition) -> None:
        """Optional task actions on the verified destination map before returning to the HUD."""

    def get_player_position(self, *, arriving_at: Waypoint | None = None) -> PlayerPosition:
        """Read the player's actual area, X/Z and world yaw. Finish on the game HUD."""
        try:
            self._open_player_map()
            position = self._read_map_position()
            if arriving_at is not None and map_catalog()[position.area_id].scene_id == arriving_at.target_scene_id:
                self._on_arrival_map(position)
        except MapArrivalTimeout:
            raise
        except MapUnavailableError:
            with suppress(MapUnavailableError):
                self._return_map_hud()
            raise
        else:
            self._return_map_hud()
            return position

    def _arrival_hud(self, *, first_frame=None, area=None, point=None):
        """加载前只重试同一目标。进入加载或到达新场景后只核实 HUD。"""
        check_after = 0.0
        since = None
        loading = False
        sign = HOME_SIGNS.get(point.id) if point else None
        initial = () if first_frame is None else (first_frame,)
        for frame in chain(initial, self.loop(time_out=65, raise_if_time_out=False)):
            now = self.active_time()
            if frame is None:
                since = None
            elif self.is_loading_screen(frame):
                loading = True
                since = None
            elif now >= check_after:
                hud = self._map_hud(frame) or party_and_minimap_visible(frame)
                if point and not loading and sign and hud and (choice := self._map_text(frame, sign, MARKER_LIST)):
                    self.click_with_alt(choice[0])
                    check_after = self.active_time() + 1
                    since = None
                elif hud:
                    if since is None:
                        since = now
                    if now - since >= 1.0:
                        return
                else:
                    since = None
                    if point and not sign and not loading and (button := self._travel_button(frame, area, point)):
                        self.click(button)
                        check_after = self.active_time() + 1
            self.sleep(0.12)
        raise MapArrivalTimeout("The game HUD did not appear after travel")

    def _enter_map_home(self, home):
        self._return_map_hud()
        submitted = False
        for frame in self.loop(time_out=30, raise_if_time_out=False):
            if frame is None:
                continue
            if self.is_loading_screen(frame):
                if submitted:
                    self._arrival_hud()
                    break
                continue
            if self._map_text(frame, "leave_home", (0.31, 0.44, 0.69, 0.55)):
                break
            if self._map_text(frame, "locked", (0.20, 0.2, 0.80, 0.66)):
                raise MapLockedError(f"Home {home.id} is locked")
            if self._map_text(frame, "enter_home", (0.31, 0.44, 0.69, 0.55)):
                confirm = self.ocr(
                    0.56,
                    0.58,
                    0.73,
                    0.65,
                    frame=frame,
                    match=self.lang.example.matchers_for_all_locales("confirm_button"),
                )
                if confirm:
                    self.click(confirm[0], after_sleep=0.35)
                    submitted = True
            elif not submitted and self._map_hud(frame):
                self.send_key("h", down_time=0.09, after_sleep=0.5)
        else:
            raise MapUnavailableError("Could not confirm home entry")
        self._open_player_map()
        return self._region_view(home)

    def open_region_map(self, area_id: int) -> MapView:
        """Open the requested area. Entering home changes the actual scene."""
        area = map_catalog()[area_id]
        self._open_player_map()
        # Give the terrain time to fade in. The world button remains usable in full fog.
        for frame in self.loop(time_out=3, raise_if_time_out=False):
            if frame is None:
                continue
            if view := locate_map_view(frame):
                if view.area.id == area.id:
                    return view
                break
        if area.is_home:
            return self._enter_map_home(area)

        return self._region_view(area, switching=True)

    def _pan_map(self, w, h, dx, dy, *, origin=PAN_STARTS[0]):
        start = round(origin[0] * w), round(origin[1] * h)
        end = start[0] + round(dx), start[1] + round(dy)
        interaction = getattr(getattr(self, "executor", None), "interaction", None)
        if interaction is not None and (
            is_child_session_window(self.hwnd) or is_child_session_interaction(interaction)
        ):
            if self.hwnd is None or not self.hwnd.bring_to_front():
                raise MapUnavailableError("Could not focus the game to pan its map")
            self.move(*start)
            self.sleep(0.15)
            try:
                if interaction.mouse_down(*start, key="left") is False:
                    return
                self.sleep(0.15)
                if hasattr(interaction, "smooth_drag"):
                    interaction.smooth_drag(start, end, duration=0.45)
                else:
                    interaction.move(*end)
                self.sleep(0.15)
            finally:
                release_held_input(interaction, "left", mouse=True)
            self.sleep(0.5)
            return
        hwnd = self.hwnd.hwnd
        if isinstance(interaction, GameInteraction):
            require_foreground(hwnd, activate=True)
        elif not active_and_send_mouse_delta(hwnd, only_activate=True):
            raise MapUnavailableError("Could not focus the game to pan its map")
        self.move(*start)
        self.sleep(0.15)
        click_down(hwnd, *start)
        try:
            self.sleep(0.15)
            smooth_drag(hwnd, start, end, duration=0.45)
            self.sleep(0.15)
        finally:
            # 原生拖动绕过 GameInteraction 的持键表，无法由宿主事后补松。
            try:
                released = click_up(hwnd)
            except Exception as exc:
                raise InputReleaseError("Could not release map drag") from exc
            if released is False:
                raise InputReleaseError("Map drag release was refused")
        self.sleep(0.5)

    def _reveal_waypoint(self, area, point):
        previous = None
        recoveries = 0
        pan_index = 0
        zoom_attempts = 0
        best_gap = math.inf
        last_progress = self.active_time()
        recover = _map_focus_recovery(self, area, last_progress + PAN_TOTAL_SECONDS)
        reason = f"no progress for {PAN_IDLE_SECONDS}s"
        for frame in self.loop(time_out=PAN_TOTAL_SECONDS, raise_if_time_out=False):
            now = self.active_time()
            idle = now - last_progress >= PAN_IDLE_SECONDS
            if frame is None or self.is_loading_screen(frame) or (view := locate_map_view(frame, area)) is None:
                if idle:
                    break
                continue
            h, w = frame.shape[:2]
            x, y = view.map_to_screen(*point.pixel)
            left, right = 0.12 * w, 0.84 * w
            top, bottom = 0.14 * h, 0.85 * h
            if left < x < right and top < y < bottom:
                return round(x), round(y)
            # Only a new best distance to the clickable region buys time. Ignore jitter and backtracking.
            gap = math.hypot(max(left - x, x - right, 0), max(top - y, y - bottom, 0)) / h
            if best_gap - gap >= PAN_MIN_MOTION:
                best_gap = gap
                last_progress = now
            elif idle:
                break
            # Pressing an icon can swallow the drag. Try other origins before treating the map as clamped.
            if (
                previous
                and math.dist(previous.map_to_screen(*point.pixel), (x, y)) < PAN_MIN_MOTION * h
                and math.isclose(previous.scale, view.scale, rel_tol=0.002)
            ):
                if zoom_attempts >= 3:
                    reason = "neither panning nor zooming changed the view"
                    break
                pan_index = min(len(PAN_STARTS), pan_index + 1)
            else:
                pan_index = zoom_attempts = 0
            previous = view
            try:
                if pan_index == len(PAN_STARTS):
                    zoom_attempts += 1
                    self.click_relative(0.393, 0.933, after_sleep=0.45)
                else:
                    dx = max(-0.33 * w, min(0.33 * w, w / 2 - x))
                    dy = max(-0.30 * h, min(0.30 * h, h / 2 - y))
                    self._pan_map(w, h, dx, dy, origin=PAN_STARTS[pan_index])
            except InputFocusError as exc:
                # _pan_map 已松开左键。保留总时限和进展要求，下一帧重新投影目标。
                if recoveries >= MAX_MAP_FOCUS_RECOVERIES:
                    raise
                recover(exc)
                recoveries += 1
                previous = None
                pan_index = zoom_attempts = 0
        else:
            reason = f"reached the {PAN_TOTAL_SECONDS}s pan limit"
        raise MapUnavailableError(f"Waypoint {point.id} could not be brought into the visible map ({reason})")

    def _travel_button(self, frame, area, point):
        names = self._map_names("waypoint", point)
        others = [
            name for other in area.waypoints if other.id != point.id for name in self._map_names("waypoint", other)
        ]
        if not _named_box(self.ocr(*PANEL_TITLE, frame=frame), names, others):
            return None
        if self._map_text(frame, "locked", PANEL_ACTIONS):
            raise WaypointLockedError(f"Waypoint {point.id} ({point.name}) is locked")
        if travel := self._map_text(frame, "travel", PANEL_ACTIONS):
            label = travel[0]
            cx, cy = label.center()
            h, w = frame.shape[:2]
            bw, bh = max(round(0.09 * w), round(1.6 * label.width)), round(0.043 * h)
            box = Box(cx - bw // 2, cy - bh // 2, bw, bh)
            if self.find_button(box, frame=frame, thresholds=TRAVEL_STYLE):
                return label
        return None

    def _select_waypoint(self, area, point):
        names = self._map_names("waypoint", point)
        other_names = [
            name for other in area.waypoints if other.id != point.id for name in self._map_names("waypoint", other)
        ]
        for attempt in range(2):
            self._reveal_waypoint(area, point)
            track_only = False
            for frame in self.loop(time_out=7, raise_if_time_out=False):
                if frame is None or self.is_loading_screen(frame):
                    track_only = False
                    continue
                titles = self.ocr(*PANEL_TITLE, frame=frame)
                if _named_box(titles, names, other_names):
                    if self._travel_button(frame, area, point):
                        return frame
                    tracking = not self._map_text(frame, "travel", PANEL_ACTIONS) and bool(
                        self._map_text(frame, "track", PANEL_ACTIONS)
                    )
                    if tracking and track_only:
                        raise WaypointLockedError(f"Waypoint {point.id} ({point.name}) does not offer travel")
                    track_only = tracking
                    self.sleep(0.1)
                    continue
                track_only = False
                if item := _named_box(self.ocr(*MARKER_LIST, frame=frame), names, other_names):
                    self.click(item, after_sleep=0.4)
                    continue
                # 吞掉点位输入时地图仍可拖动。每次都从当前地形重新投影，避免点旧坐标。
                if self._map_text(frame, "travel", PANEL_ACTIONS) or self._map_text(frame, "track", PANEL_ACTIONS):
                    continue
                if view := locate_map_view(frame, area):
                    h, w = frame.shape[:2]
                    x, y = view.map_to_screen(*point.pixel)
                    if 0.12 * w < x < 0.84 * w and 0.14 * h < y < 0.85 * h:
                        self.click(round(x), round(y), after_sleep=0.45)
            if attempt == 0:
                self._return_map_hud()
                view = self.open_region_map(area.id)
                for current in self.loop(time_out=3, raise_if_time_out=False):
                    if current is None or (fresh := locate_map_view(current, area)) is None:
                        continue
                    if not math.isclose(fresh.scale, view.scale, rel_tol=0.002):
                        break
                    self.click_relative(0.607, 0.933, after_sleep=0.45)
        raise MapUnavailableError(f"Could not verify the selected waypoint {point.id} ({point.name})")

    def _use_home_roadsign(self, area, point):
        """Home signs expose local HUD actions when standing beside the physical sign."""
        key = HOME_SIGNS.get(point.id)
        if key is None:
            raise MapUnavailableError(f"No home roadsign action is known for {point.id}")
        position = self._read_map_position(area)
        self._return_map_hud()
        camera_yaw = None
        speed = 4.0
        stalls = 0
        for frame in self.loop(time_out=90, raise_if_time_out=False):
            if math.dist((position.x, position.z), point.spawn_xz) < 1:
                return position
            if frame is None:
                continue
            if not self._map_hud(frame):
                raise MapUnavailableError("Home interaction HUD is not visible")
            if self._map_text(frame, key, MARKER_LIST):
                self._arrival_hud(first_frame=frame, area=area, point=point)
                return None
            sign = min(
                (p for p in area.waypoints if p.category == "home_roadsign"),
                key=lambda p: math.dist(p.pixel, position.pixel),
            )
            target = point.spawn_xz if sign.id == point.id else area.projection.pixel_to_world(*sign.pixel)
            if camera_yaw is None:
                direction, duration = "w", 0.55
            else:
                dx, dz = target[0] - position.x, target[1] - position.z
                forward = dx * math.sin(camera_yaw) + dz * math.cos(camera_yaw)
                right = dx * math.cos(camera_yaw) - dz * math.sin(camera_yaw)
                delta, positive, negative = (forward, "w", "s") if abs(forward) > abs(right) else (right, "d", "a")
                direction, duration = (positive if delta > 0 else negative), min(2.8, max(0.12, abs(delta) / speed))
            self.send_key(direction, down_time=duration, after_sleep=0.25)
            self._open_player_map()
            new = self._read_map_position(area)
            self._return_map_hud()
            dx, dz = new.x - position.x, new.z - position.z
            distance = math.hypot(dx, dz)
            if distance > 0.45:
                yaw_offset = {"w": 0, "d": 90, "s": 180, "a": -90}[direction]
                camera_yaw = math.atan2(dx, dz) - math.radians(yaw_offset)
                speed = max(2.0, min(8.0, distance / duration))
                stalls = 0
            else:
                stalls += 1
                if stalls >= 3:
                    break
            position = new
        raise MapUnavailableError(f"Could not reach an available home roadsign for {point.name}")

    def teleport_to(self, area_id: int, waypoint: int | str) -> PlayerPosition:
        """Travel by point ID or exact catalogue name. Return a measured arrival on the game HUD."""
        area = map_catalog()[area_id]
        point = area.waypoint(waypoint)
        if point.spawn_xz is None:
            raise MapUnavailableError(f"No arrival coordinates available for waypoint {point.id}")
        try:
            self.open_region_map(area.id)
            if point.category == "home_roadsign":
                if already_there := self._use_home_roadsign(area, point):
                    return already_there
            else:
                selected = self._select_waypoint(area, point)
                self._arrival_hud(first_frame=selected, area=area, point=point)
            position = self.get_player_position(arriving_at=point)
            arrived = map_catalog()[position.area_id]
            if arrived.scene_id != point.target_scene_id or math.dist((position.x, position.z), point.spawn_xz) > 3:
                raise MapUnavailableError(f"Arrival at waypoint {point.id} did not match its spawn")
            return position
        except MapArrivalTimeout:
            # Cleanup must not start another loading wait or mask the timeout with a capture failure.
            raise
        except MapUnavailableError:
            # Keep the original diagnosis even if a transient overlay also prevents cleanup.
            with suppress(MapUnavailableError):
                self._return_map_hud()
            raise
