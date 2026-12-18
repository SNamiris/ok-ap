"""Read menu labels without executing a recording. Load code only for the active operation."""

from contextlib import contextmanager
from dataclasses import replace
from inspect import isabstract

from src.core import strategies
from src.core.local_meta import literal_fields, meta_fields, meta_label, strategy_package
from src.core.strategies import ROUTE_STRATEGIES, builtin_strategy, uses_builtin
from src.route.base_scheduler import BaseScheduler
from src.route.store import Route, RouteStore
from src.super_queue.shiny import check_strategy
from src.tasks.queue_members import InvalidMember


def route_labels(route: Route) -> dict[str, str]:
    """Best-effort labels for literal META entries. Dynamic definitions resolve at execution."""
    if uses_builtin("route", route.directory):
        return {key: strategy.name for key, strategy in ROUTE_STRATEGIES.items()}
    entries = meta_fields(route.meta_file)
    if "scheduler" in entries:
        return {route.type_id: meta_label(entries, route.type_id)}
    labels = {key: meta_label(literal_fields(value), key) for key, value in entries.items()}
    return labels or {route.type_id: route.type_id}


def snapshot_route(route: Route, directory) -> Route:
    """Keep installation IDs stable, but read every workshop segment from the reviewed copy."""
    current = RouteStore(directory.parent).load(directory.name)
    if directory != route.directory:
        subs = None
        if route.is_multi:
            subs = tuple(
                replace(sub, directory=directory / sub.directory.relative_to(route.directory))
                for sub in route.subroutes
            )
        route = replace(route, directory=directory, _subroutes=subs)
    if current != route:
        raise ValueError("Route changed before execution")
    return route


@contextmanager
def route_strategy(route: Route, *, task=None):
    """Resolve the selected behavior from the same snapshot used to validate its risk."""
    bound = route

    def verify(scripted, directory):
        nonlocal bound
        bound = snapshot_route(route, directory)
        if task is not None:
            check_strategy(task, "route", scripted, type_id=bound.type_id, areas=bound.areas)
            if ctx := vars(task).get("queue_context"):
                # A queue retry, revival or cloud reconnect can outlive a user's
                # edit. Never use the previous implementation's replay permission
                # to import a new script or switch an existing row to another type.
                revision = strategies.strategy_identity("route", directory, scripted, type_id=bound.type_id)
                previous = task._route_revisions.get(ctx.member.id)
                if previous is not None and previous[0] == ctx.run.id and previous[1] != revision:
                    raise InvalidMember(task.tr("执行策略已变化，请重新核对后启动。"))
                task._route_revisions[ctx.member.id] = ctx.run.id, revision

    with strategy_package("route", route.directory, before_load=verify) as (meta, _):
        if meta is None:
            strategy = builtin_strategy("route", bound.type_id)
            yield bound, strategy.scheduler, strategy
            return
        # A single scheduler is enough for a private route. The keyed format also
        # supports switching between multiple behaviors in the editor.
        spec = meta if "scheduler" in meta else meta.get(bound.type_id)
        if not isinstance(spec, dict):
            raise ValueError(f"Missing route type {bound.type_id!r} in META")
        factory = spec.get("scheduler")
        invalid_class = isinstance(factory, type) and (not issubclass(factory, BaseScheduler) or isabstract(factory))
        if not callable(factory) or invalid_class:
            raise ValueError("Expected a concrete route scheduler or factory")
        yield bound, factory, None


@contextmanager
def route_scheduler(route: Route):
    """Expose the factory to callers that do not instantiate a route task."""
    with route_strategy(route) as (_, factory, _):
        yield factory
