"""Corrections for the latency between a streamed movement and its minimap fix."""

import math

from cloud.route_recovery import CloudRouteRecovery
from src.data.page import page_menu
from src.image.route_navigation import minimap_heading
from src.route.navigation import DIRECTIONS, RoutePathBlocked, party_and_minimap_visible


class RunRouteTask(CloudRouteRecovery):
    def _map_hud(self, frame):
        return super()._map_hud(frame) or party_and_minimap_visible(frame)

    def _return_map_hud(self):
        frame = self.next_frame()
        if not self._map_hud(frame) and self.ui_page_appear(page_menu):
            self.send_key("esc", down_time=0.08, after_sleep=0.7)
        return super()._return_map_hud()

    def _set_mounted(self, mounted):
        confirmed = super()._set_mounted(mounted)
        if mounted and confirmed:
            self._ensure_airborne()
        return confirmed

    def _take_off_near_point(self):
        confirmed = super()._take_off_near_point()
        if confirmed:
            self._ensure_airborne()
        return confirmed

    def _pulse(self, keys, seconds, *, press=None):
        def timed_press(key):
            return self.executor.interaction.send_key_down(key, max_hold=seconds, can_move=self._can_drive)

        return super()._pulse(keys, seconds, press=timed_press if press is None else press)

    def _follow_line(self, locator, poses, keys, flight=None, **options):
        while True:
            try:
                return super()._follow_line(locator, poses, keys, flight, **options)
            except RoutePathBlocked as exc:
                index = exc.next_index
                if (
                    not index
                    or index >= len(poses)
                    or not self._can_drive()
                    or not (options.get("align_departure") or options.get("stop_at_end"))
                    or (not flight and any(p.jump for p in poses[index - 1 : index + 1]))
                ):
                    raise
                keys.set()
                target = poses[index]
                here = self._resting_position(locator)
                if flight:
                    if math.dist(here, target.xz) > 9:
                        raise
                else:
                    # Reuse the native on-foot detours. Their inner calls to
                    # _follow_line have neither departure alignment nor a hover.
                    self._join_ground_path(locator, target.xz)
                if not self._nudge_to_fix(locator, target, flight):
                    raise
                self.logger.info(f"Recovered recorded waypoint {target.xz} on the cloud stream")
                poses = poses[index:]
                if len(poses) == 1:
                    return False
                options = {**options, "after_transition": False, "align_departure": True}

    def _nudge_to_fix(self, locator, pose, flight):
        # A moving mount can travel several metres after key-up. Take each
        # measurement at rest before deciding the next direction and duration.
        radius = 1.15
        speed = 9.0 if flight else 4.0
        rotation = locator.area.projection.rotation_deg
        here = self._resting_position(locator)
        for _ in range(8):
            distance = math.dist(here, pose.xz)
            if distance <= radius:
                return True
            if not self._can_drive():
                return False
            dx, dz = pose.xz[0] - here[0], pose.xz[1] - here[1]
            bearing = math.degrees(math.atan2(dx, dz))
            frame = self.next_frame()
            camera = minimap_heading(frame, camera=True)
            if camera is None:
                if not self._face_departure(locator, direction=bearing):
                    return False
                movement = ("w",)
            else:
                movement = DIRECTIONS[round((bearing - camera + rotation) / 45) % 8]
            duration = min(0.52, max(0.075, distance * 0.70 / speed))
            if flight and pose.lift:
                movement = (*movement, "space" if pose.lift > 0 else "ctrl")
            if not self._can_drive():
                return False
            self._pulse(movement, duration)
            self.sleep(0.45)
            stopped = self._resting_position(locator)
            travelled = math.dist(here, stopped)
            if travelled > 0.35:
                speed = max(2.5, min(35.0, travelled / duration))
            here = stopped
            if math.dist(here, pose.xz) <= radius:
                return True
        return False
