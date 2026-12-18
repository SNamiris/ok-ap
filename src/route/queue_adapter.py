"""Compile legacy route settings and execute one route under the queue host."""

from contextlib import ExitStack
from time import monotonic

from ok import FinishedException, TaskDisabledException

from src.combat import CombatTeamError
from src.core.base_mixin.map_mixin import MapLocalizationError
from src.data.game_map import map_catalog
from src.data.home_products import AUTO_KEY, INTERVAL_KEY, PLAN_KEY
from src.image.challenge_failure import revive_button
from src.image.combat_hud import party_member_downed
from src.interaction.mouse import InputFocusError
from src.route.map_difficulty import DifficultyUnavailable, ensure_difficulty, leave_difficulty
from src.route.navigation import RouteInputReleaseError, RouteNavigationError, party_and_minimap_visible
from src.route.recovery import RouteRecoverySupport, RouteRetriesExhausted
from src.route.store import (
    Route,
    configured_difficulties,
    route_store,
    validate_map_difficulties,
    validate_route_settings,
)
from src.super_queue.model import Member, Plan
from src.super_queue.scheduler import Done
from src.tasks.queue_members import InvalidMember, _temporary


def route_plan(config):
    """Build a snapshot. A named plan and a manual launch use the same route group."""
    settings: dict
    if "queue" in config:
        settings = config
    else:
        queue = config.get("路线队列", config.get("路线", []))
        if isinstance(queue, str):
            queue = [queue] if queue else []
        settings = {
            "queue": queue,
            "repeat": config.get("循环运行", False),
            "min_cycle_ms": config.get("最短循环时间 (ms)", 0),
            "map_difficulties": {str(area): level for area, level in configured_difficulties(config).items()},
        }
    validate_route_settings(settings)
    options = {}
    if config.get(AUTO_KEY) is True:
        name = config.get(PLAN_KEY)
        interval = config.get(INTERVAL_KEY, 15)
        if not isinstance(name, str) or not name.strip():
            raise ValueError("请选择有效的生产方案。")
        if type(interval) is not int or not 1 <= interval <= 1440:
            raise ValueError("补产间隔应为 1 到 1440 分钟。")
        options["replenish"] = {"plan": name, "interval": interval * 60}
    declarations = tuple(
        Member("difficulty", area, options={"level": level}, on_failure="end_group")
        for area, level in settings.get("map_difficulties", {}).items()
    )
    can_defer = settings["repeat"] and len(settings["queue"]) > 1
    routes = tuple(
        Member(
            "route",
            key,
            options={} if can_defer else {"recover_while_open": True},
            depends_on=tuple(row.id for row in declarations),
        )
        for key in settings["queue"]
    )
    group = Member(
        "group",
        "route",
        children=declarations + routes,
        min_cycle_ms=settings.get("min_cycle_ms", 0),
        options=options,
    )
    return Plan((group,), repeat=settings["repeat"], production=False)


def _route_levels(ctx):
    """Scope difficulty declarations to the following routes in this placement."""
    levels = {}
    parent = ctx.queue.members[ctx.run.member_id]
    for row in parent.children:
        if row.id == ctx.member.id:
            break
        if row.enabled and row.kind == "difficulty":
            levels[int(row.target)] = row.options["level"]
    explicit = ctx.member.options.get("map_difficulties", {})
    validate_map_difficulties(explicit)
    levels.update({int(area): level for area, level in explicit.items()})
    return levels


def _block_difficulty(host, ctx, failure):
    """A locked level only blocks this group's dependent routes after the HUD is safe."""
    ctx.retry_allowed = False
    try:
        host.mark_task_failure(str(failure))
        leave_difficulty(host)
    except (TaskDisabledException, FinishedException, RouteInputReleaseError, InputFocusError):
        raise
    except Exception as cleanup:
        host.log_error(str(failure), notify=True, screenshot=True)
        raise failure from cleanup
    key = ctx.run.member_id, failure.area_id, failure.level
    host._failed_difficulties[key] = ctx.run.id, str(failure)
    raise InvalidMember(str(failure)) from failure


def execute_route(host, ctx, *, store=route_store):
    """Load before touching the game. Every dispatch starts a new route strategy."""
    try:
        route = store.load(ctx.member.target)
        if not route.runnable:
            raise InvalidMember(ctx.member.target)
        levels = _route_levels(ctx)
    except (KeyError, ValueError, OSError, SyntaxError) as exc:
        raise InvalidMember(ctx.member.target) from exc
    parent = ctx.queue.members[ctx.run.member_id]
    for area in getattr(route, "areas", ()):
        blocked = host._failed_difficulties.get((parent.id, area, levels.get(area)))
        if blocked and blocked[0] == ctx.run.id:
            return Done("skipped", blocked[1])
    routes = [row for row in parent.children if row.kind == "route" and row.enabled]
    if routes:
        index = next(i for i, row in enumerate(routes, 1) if row.id == ctx.member.id)
        host.info_set(host.tr("路线"), f"{index}/{len(routes)} · {route.name}")
    with ExitStack() as stack:
        if isinstance(route, Route):
            # Resolve and authorize before ensure_main can send any input. Keep this
            # lease through execution so module-level code is evaluated only once.
            retry_allowed = ctx.retry_allowed
            ctx.retry_allowed = False
            try:
                instance = stack.enter_context(host.prepare_route(route))
                # Module code has already run even when HUD preparation later fails.
                ctx.retry_allowed = retry_allowed and instance.replay_safe
                instance.prepare_segments()
            except (RouteNavigationError, OSError, ValueError, TypeError) as exc:
                raise InvalidMember(str(exc)) from exc
            stack.enter_context(_temporary(host, _prepared_route=(route, instance)))
        host._logged_in = False
        host.ensure_main(time_out=host.start_ensure_main_timeout)
        host._prepare_difficulties(levels)
        try:
            host.run_route(route)
        except DifficultyUnavailable as failure:
            _block_difficulty(host, ctx, failure)
        except RouteRetriesExhausted:
            ctx.retry_allowed = False
            raise
        finally:
            host._requested_difficulties.clear()
            host._pending_difficulties.clear()
    return ctx.result or Done()


def execute_difficulty(host, ctx):
    """Delay a group declaration until arrival. A standalone action checks the player's current map."""
    member = ctx.member
    parent = ctx.queue.members[ctx.run.member_id]
    if parent.kind == "group":
        index = parent.children.index(member)
        if any(row.enabled and row.kind == "route" for row in parent.children[index + 1 :]):
            return Done()
    area_id, level = int(member.target), member.options["level"]
    host.ensure_main(time_out=host.start_ensure_main_timeout)
    if host.get_player_position().area_id != area_id:
        raise InvalidMember(f"Difficulty target is not the current area: {area_id}")
    host._prepare_difficulties({})
    if host._verified_difficulties.get(area_id) == level:
        return Done()
    host._verified_difficulties.pop(area_id, None)
    try:
        ensure_difficulty(host, map_catalog()[area_id], level, reopen=True)
    except DifficultyUnavailable as failure:
        _block_difficulty(host, ctx, failure)
    host._return_map_hud()
    host._verified_difficulties[area_id] = level
    return Done()


class _RouteChallengeFailed(TaskDisabledException):
    """Unwind route and combat input before clicking the revive button."""

    def __init__(self, button):
        super().__init__()
        self.button = button


class RouteQueueMixin(RouteRecoverySupport):
    """Gameplay hooks and per-launch data shared by the queue host and legacy route entry."""

    _revive_timeout = 30
    _wait_for_wipe_timeout = 60

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._checking_route_start = False
        self.reset_route_state()

    def reset_route_state(self):
        self._route_revisions: dict[str, tuple[str, str]] = {}
        self._requested_difficulties: dict[int, int] = {}
        self._pending_difficulties: dict[int, int] = {}
        self._verified_difficulties: dict[int, int] = {}
        self._failed_difficulties: dict[tuple[str, int, int], tuple[str, str]] = {}
        self._difficulty_source = None
        self._route_production: dict[str, tuple[Member, float]] = {}

    def invalidate_difficulties(self):
        self._verified_difficulties.clear()
        self._pending_difficulties.update(self._requested_difficulties)

    def _prepare_difficulties(self, levels):
        # A capture replacement, account switch or manual takeover can change the
        # game's actual setting. The requested level still belongs to the group.
        source = (
            getattr(self, "current_account_id", ""),
            id(self.executor.method),
            getattr(self.executor, "pause_start", None),
        )
        if source != self._difficulty_source:
            self.invalidate_difficulties()
            self._difficulty_source = source
        self._requested_difficulties = dict(levels)
        self._pending_difficulties = {
            area: level for area, level in levels.items() if self._verified_difficulties.get(area) != level
        }

    def handle_login(self, frame):
        handled = super().handle_login(frame)
        if handled:
            self.invalidate_difficulties()
        return handled

    def due_replenishment(self, group=None, *, pending=()):
        """A successful route arms this group's visit. Idle polls cannot arm it."""
        if group is not None:
            rule = group.options.get("replenish")
            if rule is None:
                return None
            if group.id not in self._route_production:
                if not isinstance(rule, dict):
                    raise InvalidMember(group.target)
                interval = rule.get("interval")
                if type(interval) is not int or not 60 <= interval <= 86400:
                    raise InvalidMember(group.target)
                options = {"route_group": group.id, "interval": interval}
                if "queue" in rule:
                    options["queue"] = rule["queue"]
                member = Member("replenish", rule.get("plan", ""), options=options)
                self._route_production[group.id] = member, 0.0
            visit, deadline = self._route_production[group.id]
            return visit if monotonic() >= deadline else None
        now = monotonic()
        return next(
            (
                visit
                for visit, deadline in self._route_production.values()
                if now >= deadline and visit.id not in pending
            ),
            None,
        )

    def finish_replenishment(self, member):
        self._route_production[member.options["route_group"]] = member, monotonic() + member.options["interval"]

    def _inspect_frame(self, frame):
        running = self.running_route_key is not None and self.scheduler is not None
        if (self._checking_route_start or running) and (button := revive_button(frame)) is not None:
            raise _RouteChallengeFailed(button)
        super()._inspect_frame(frame)

    def _ensure_main(self, esc, time_out=30.0):
        # Do not consume defeat screens belonging to unrelated queue members.
        ctx = getattr(self, "queue_context", None)
        if self.running_route_key is not None or (ctx and ctx.member.kind != "route"):
            return super()._ensure_main(esc, time_out=time_out)
        started = self.active_time()
        self._checking_route_start = True
        try:
            return super()._ensure_main(esc, time_out=time_out)
        except _RouteChallengeFailed as failure:
            button = failure.button
        finally:
            self._checking_route_start = False
        remaining = time_out - (self.active_time() - started)
        if remaining <= 0:
            raise RouteNavigationError(self.tr("未能完成复苏，请检查游戏画面。"))
        self._revive(button, time_out=min(remaining, self._revive_timeout))
        self._logged_in = True
        return True

    def _wait_for_revive_button(self, time_out):
        for frame in self.loop(time_out=time_out, raise_if_time_out=False):
            if (button := revive_button(frame)) is not None:
                return button
            self.sleep(0.2)
        return None

    def _revive(self, button, *, time_out):
        self.executor.check_enabled()
        self.logger.info("Challenge failed; clicking Revive")
        self.click(*button, name="Revive", after_sleep=0)
        next_click = self.active_time() + 0.6
        hud_since = None
        for frame in self.loop(time_out=time_out, raise_if_time_out=False):
            now = self.active_time()
            if frame is None or self.is_loading_screen(frame):
                hud_since = None
            elif (button := revive_button(frame)) is not None:
                hud_since = None
                if now >= next_click:
                    self.click(*button, name="Revive", after_sleep=0)
                    next_click = now + 0.6
            elif self._map_hud(frame) or party_and_minimap_visible(frame):
                if hud_since is None:
                    hud_since = now
                elif now - hud_since >= 0.35:
                    return
            else:
                hud_since = None
            self.sleep(0.12)
        raise RouteNavigationError(self.tr("未能完成复苏，请检查游戏画面。"))

    def _run_route(self, route, *, scheduler=None):
        for attempt in range(2):
            try:
                return super()._run_route(route, scheduler=scheduler)
            except _RouteChallengeFailed:
                button = self._wait_for_revive_button(5)
                if button is None:
                    raise RouteNavigationError(self.tr("未能完成复苏，请检查游戏画面。")) from None
            except CombatTeamError:
                # A downed portrait can fail validation before the rest of the party falls.
                # Keep the original error if this is a setup issue or no failure page follows.
                frame = self.frame
                if revive_button(frame) is not None:
                    button = self._wait_for_revive_button(5)
                elif party_member_downed(frame):
                    self.logger.warning(f"Party member down on route {route.name}; waiting for the failure screen")
                    button = self._wait_for_revive_button(self._wait_for_wipe_timeout)
                else:
                    raise
                if button is None:
                    raise
            if attempt:
                raise RouteRetriesExhausted(self.tr("复苏重跑后再次挑战失败，已停止路线。"))
            if not self._can_replay_route():
                raise RouteRetriesExhausted(self.tr("当前路线脚本未允许重试，已停止自动复苏。"))
            if ctx := getattr(self, "queue_context", None):
                # The revive already restarts this route. Do not multiply the retry budget.
                ctx.retry_allowed = False
                ctx.checkpoint.clear()
            self._revive(button, time_out=self._revive_timeout)
            self.logger.info(f"Revive complete; restarting route {route.name} from the start")

    def _on_arrival_map(self, position):
        if position.area_id in self._pending_difficulties:
            self._check_difficulty(map_catalog()[position.area_id])

    def teleport_to(self, area_id, waypoint):
        try:
            return super().teleport_to(area_id, waypoint)
        except MapLocalizationError:
            # The scheduler may continue with minimap verification when the arrow is covered.
            # Still verify the terrain and difficulty before letting it start moving.
            areas = map_catalog()
            scene = areas[area_id].waypoint(waypoint).target_scene_id
            for key in self._pending_difficulties:
                if areas[key].scene_id == scene:
                    self._check_difficulty(areas[key], reopen=True)
                    break
            raise

    def _check_difficulty(self, area, *, reopen=False):
        target = self._pending_difficulties[area.id]
        self._verified_difficulties.pop(area.id, None)
        ensure_difficulty(self, area, target, reopen=reopen)
        self._verified_difficulties[area.id] = target
        del self._pending_difficulties[area.id]
