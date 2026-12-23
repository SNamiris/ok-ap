"""Gather at recorded stops without target acquisition or shiny inspection."""

import re

from src.core.gathering import interaction_keys, selected_collection
from src.data.feature_list import FeatureList
from src.data.game_map import map_catalog
from src.image.route_navigation import MinimapLocator
from src.route.default_scheduler import DefaultScheduler, PointResult
from src.route.navigation import RouteFocusError, RouteNavigationError, party_and_minimap_visible


class CollectScheduler(DefaultScheduler):
    # The key disappears at the start of a tool action. Wood arrives around
    # five seconds later. Keep polling for the next prompt throughout the swing.
    tool_seconds = 6.0
    egg_seconds = 4.0
    clear_seconds = 0.75

    def on_point(self, index, lap):
        task = self.task
        self._require_focus()
        if not task._set_mounted(False):
            raise RouteNavigationError(task.tr("未能确认骑乘状态。"))
        if self.route and self._segments and self._segments[index][-1].flying:
            sub, _ = self.route.subroute_of(index)
            area = map_catalog()[self.route.subroutes[sub].area_id]
            task._landed(MinimapLocator(area, self.route.points[index].xz))
        self._collect()
        return PointResult.NEXT

    def _require_focus(self):
        if not self.task._can_drive():
            if self.task._handle_drive_blocked() is True and self.task._can_drive():
                return
            raise RouteFocusError(self.task.tr("游戏窗口已失去焦点。"))

    def _collect(self):
        task = self.task
        if not task.feature_exists(FeatureList.interact_collect_key):
            raise RouteNavigationError(task.tr("缺少收集所需的 F 键提示模板。"))
        labels = task.lang.resource_gathering
        egg_names = labels.matchers_for_all_locales("egg_name")
        results = labels.matchers_for_all_locales("gather_result")
        pressed = False
        clear_since = None
        clear_frames = 0
        earliest_departure = 0.0
        for frame in task.loop(time_out=45, raise_if_time_out=False):
            self._require_focus()
            if frame is None:
                clear_since, clear_frames = None, 0
                continue
            if not (task._map_hud(frame) or party_and_minimap_visible(frame)):
                clear_since, clear_frames = None, 0
                if pressed and results and task.ocr(0.425, 0.204, 0.575, 0.308, frame=frame, match=results):
                    self._require_focus()
                    task.click(0.5, 0.94, after_sleep=0.65)
                    earliest_departure = 0.0
                else:
                    task.sleep(0.15)
                continue

            keys = interaction_keys(task, frame, faint_threshold=0.55)
            if not keys:
                # Gaps between rows and the first frames after landing can hide F.
                now = task.active_time()
                if clear_since is None:
                    clear_since = now
                clear_frames += 1
                if clear_frames >= 3 and now - clear_since >= self.clear_seconds and now >= earliest_departure:
                    return
                task.sleep(0.08)
                continue

            clear_since, clear_frames = None, 0
            selected = selected_collection(task, frame, keys)
            if selected is None:
                # An unreadable or unrelated F is neither permission to press nor proof of completion.
                task.sleep(0.15)
                continue
            kind, name = selected
            self._require_focus()
            if task.send_key("f", down_time=0.06, after_sleep=0.12) is False:
                raise RouteFocusError(task.tr("游戏窗口已失去焦点。"))
            pressed = True
            if kind != "拾取":
                earliest_departure = max(earliest_departure, task.active_time() + self.tool_seconds)
            elif any(re.search(pattern, name) for pattern in egg_names):
                # The egg GET screen appears about two seconds after F disappears.
                earliest_departure = max(earliest_departure, task.active_time() + self.egg_seconds)
        raise RouteNavigationError(task.tr("收集超时。请检查当前途径点的 F 提示和游戏画面。"))
