"""Keep one route task and its settings when the player switches devices."""

from functools import wraps

from cloud.route import SuperQueueTask as CloudRoute
from src.interaction.cloud_game import CloudInteraction
from src.tasks.onetime.run_route_task import RunRouteTask as RoutePreset
from src.tasks.onetime.super_queue_task import SuperQueueTask as NativeRoute


class RunRouteTask(RoutePreset):
    """Preserve the registered MCP ID. All device-specific work belongs to SuperQueueTask."""


def _by_device(cloud_method):
    native_method = getattr(NativeRoute, cloud_method.__name__)

    @wraps(cloud_method)
    def dispatch(task, *args, **kwargs):
        if isinstance(task.executor.interaction, CloudInteraction):
            return cloud_method(task, *args, **kwargs)
        return native_method(task, *args, **kwargs)

    return dispatch


class SuperQueueTask(CloudRoute):
    _run_plan = _by_device(CloudRoute._run_plan)
    run_route = _by_device(CloudRoute.run_route)
    _window_open = _by_device(CloudRoute._window_open)
    _create_scheduler = _by_device(CloudRoute._create_scheduler)
    _inspect_frame = _by_device(CloudRoute._inspect_frame)
    _open_player_map = _by_device(CloudRoute._open_player_map)
    _map_hud = _by_device(CloudRoute._map_hud)
    _return_map_hud = _by_device(CloudRoute._return_map_hud)
    _set_mounted = _by_device(CloudRoute._set_mounted)
    _take_off_near_point = _by_device(CloudRoute._take_off_near_point)
    _pulse = _by_device(CloudRoute._pulse)
    _follow_line = _by_device(CloudRoute._follow_line)
