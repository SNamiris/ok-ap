"""Framework entry point and editor capture."""

import math
import time
from copy import deepcopy
from dataclasses import replace
from threading import Lock

from ok import CannotFindException, FinishedException, TaskDisabledException, WaitFailedException
from ok.task.exceptions import CaptureBusyException, CaptureException

from src.account.store import account_key
from src.core.base_mixin.map_mixin import MapLockedError, MapUnavailableError, WaypointLockedError
from src.core.game_window import capture_manual_frame
from src.data.page import PageNotFoundError
from src.home.hatch_config import is_hatch
from src.home.reading import HomeReadError
from src.home.scheduler import TerminalRunner
from src.home.terminal import terminal_store
from src.image.map_location import locate_player
from src.interaction.mouse import InputFocusError
from src.patrol import PatrolPoint
from src.route.base_scheduler import RoutePause
from src.route.navigation import RouteInputReleaseError, RouteNavigationError
from src.route.queue_adapter import RouteQueueMixin, execute_difficulty, execute_route
from src.route.store import route_store
from src.route.task import BaseRouteTask
from src.super_queue.model import PRODUCTION, Member, Plan, digest, new_id
from src.super_queue.scheduler import Defer, Done, Entry, Scheduler, State, Yield
from src.super_queue.shiny import active_account, resolve_guard_account, shiny_guard
from src.super_queue.store import TimingStore, plan_revision, snapshot_production
from src.tasks.account_session import resolve_ledger_accounts
from src.tasks.home_production.conflicts import pending_conflicts
from src.tasks.onetime.home_inventory_task import HomeProductionTask
from src.tasks.onetime.home_order_task import deliver_reserved, recheck_reserved
from src.tasks.onetime.seed_shop_task import SeedShopTask
from src.tasks.queue_members import InvalidMember, MemberSession, ReviewRequired, _temporary, registered

_SCREEN_ERRORS = (
    PageNotFoundError,
    RouteNavigationError,
    MapUnavailableError,
    HomeReadError,
    CannotFindException,
    WaitFailedException,
    TimeoutError,
)


def _home_step(member):
    return member.kind == "daily_step" and member.target in {
        "harvest",
        "add_seeds",
        "hatch",
        "seed",
        "replenish",
    }


def _waits_for_production(step, plan):
    # Shopping and moving seeds to storage never collect building output.
    if not _home_step(step) or step.target in ("seed", "add_seeds"):
        return False
    # A finite preset without production has no wake to release the harvest.
    # Its normal claim guard returns pending and skips only dependent steps.
    return step.target != "harvest" or plan.production or plan.repeat


def _wake_plan(plan, slots):
    # Filter before expansion. Unrelated presets and automatic route production
    # must neither run nor require a valid configuration for this wake.
    rows = []
    for member in plan.members:
        if member.id not in slots:
            continue
        if member.kind == "group" and "replenish" in member.options:
            options = member.options.copy()
            del options["replenish"]
            member = replace(member, options=options)
        rows.append(member)
    return replace(plan, members=tuple(rows), repeat=False, production=False)


class SuperQueueTask(RouteQueueMixin, BaseRouteTask):
    """Only this task owns the executor while the queue runs. GUI commands never drive the game."""

    ensure_main_on_start = False
    owns_game = True
    scroll_cursor_delay = 0.06
    once_sleep_time = 0.45

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = self.tr("超级队列")
        self.visible = False
        self.single_kind = ""
        self.pending_plan: Plan | None = None
        self.pending_wake_token: str | None = None
        self._wake_batch: tuple[Plan, dict[str, float]] | None = None
        self.execution_id = ""
        self.plan_revision = ""
        self.dispatch_seq = 0
        self._action_lock = Lock()
        self.queue_context: MemberSession | None = None
        self.progress = None
        self._capturing = False
        self._queue = None
        self._timing: TimingStore | None = None
        self.snapshot: State | None = None
        self._tasks = {}
        self._actions: dict[str, Member] = {}
        self._parents: dict[str, str] = {}
        self._guard_account: str | None = None
        self.last_completed_step: str | None = None
        self._patrol_context = None
        self.preset_owner = None
        self.blocked = set()
        self.wait_message = ""
        self.skip_id = ""
        self.trial = False

    def next_frame(self):
        if self._capturing:
            return capture_manual_frame(self.executor.device_manager)
        return super().next_frame()

    def capture_point(self, area_id):
        # The editor may start on an already open regional map or on the ordinary HUD.
        # All map reads, including automatic panning and confirmation, need fresh frames.
        self._capturing = True
        try:
            frame = self.next_frame()
            position = locate_player(frame)
            if position is None:
                position = self.get_player_position()
            if position.area_id != area_id:
                raise ValueError(self.tr("地图与巡游路线不符。"))
            return PatrolPoint(position.x, position.z)
        finally:
            self._capturing = False

    def _single(self, key):
        # The editor never imports the ordinary route group's timing, difficulty or production.
        kind = "patrol" if self.single_kind == "patrol" else "route"
        options = {}
        if kind == "patrol":
            for task in self.executor.onetime_tasks:
                if type(task).__name__ == "RunPatrolTask":
                    options["超视距定位"] = (task.config or {}).get("超视距定位", False) is True
                    break
        row = Member(kind, key, retries=2, retry_interval=1, options=options)
        return self._run_plan(Plan((row,), repeat=False, production=False))

    def run_patrol(self, folder):
        from src.patrol.queue_adapter import run_patrol

        return run_patrol(self, folder)

    @property
    def queue(self) -> Scheduler:
        if self._queue is None:
            raise RuntimeError("Queue not initialized")
        return self._queue

    @property
    def wake_active(self) -> bool:
        return self._wake_batch is not None

    def current_action_token(self) -> str:
        """Identify one dispatch, not a whole group, attempt sequence or preset."""
        with self._action_lock:
            ctx = self.queue_context
            return ctx.queue.state.action_token if ctx is not None else ""

    def request_skip(self, token: str) -> bool:
        """Request a cooperative exit only for the action the caller actually saw."""
        with self._action_lock:
            ctx = self.queue_context
            if (
                not token
                or ctx is None
                or ctx.queue.state.action_token != token
                or self.paused
                or self.executor.paused is True
                or (self.preset_owner and self.preset_owner.paused)
            ):
                return False
            ctx.queue.state.action_token = ""
            self.skip_id = ctx.run.id
            return True

    def _skip_token(self, ctx):
        m = ctx.member
        task = self._tasks.get(m.id)
        # Never turn a physical settlement or a login into a skipped queue action.
        if (
            m.kind in ("production", "order", "replenish")
            or (m.kind == "daily_step" and m.target in ("seed", "commission", "replenish", "hatch"))
            or getattr(task, "uses_home", False)
            or self._multi_account(m, task)
        ):
            return ""
        return digest([self.execution_id, ctx.run.id, m.id, self.dispatch_seq])

    def _publish(self, *, dispatch=None):
        if self._timing:
            self._timing.save(self.queue.state.history)
        if dispatch is not None:
            self.dispatch_seq += 1
            self.queue.state.action_token = self._skip_token(dispatch)
        # Qt reads a separate copy while the executor continues scheduling.
        self.snapshot = deepcopy(self.queue.state)
        self.queue.dirty = False

    @property
    def home_store(self):
        if isinstance(self.preset_owner, HomeProductionTask) and self.preset_owner.active_store is not None:
            return self.preset_owner.active_store
        return terminal_store

    def _member_tasks(self):
        if not any(m.kind == "task" for m in self._actions.values()):
            return {}
        registered_tasks = registered(self.executor)
        # Hidden production is armed only by the terminal and is never a selectable task.
        if isinstance(self.preset_owner, HomeProductionTask) and self.preset_owner.active_store is not None:
            registered_tasks[HomeProductionTask.target] = self.preset_owner
        return {m.id: registered_tasks.get(m.target) for m in self._actions.values() if m.kind == "task"}

    def _uses_home(self):
        return (
            self.queue.state.plan.production
            or any(m.kind in ("order", "replenish") or _home_step(m) for m in self._actions.values())
            or any(m.options.get("replenish") for m in self.queue.members.values())
            or any(getattr(task, "uses_home", False) for task in self._tasks.values())
        )

    def _check_home(self):
        state = self.queue.state
        if not self._uses_home():
            return False
        ledger = self.home_store.read()
        self.blocked.clear()
        if ledger.account != state.plan.account:
            raise ReviewRequired(self.tr("请核对账号与家园终端的归属。"))
        if isinstance(self.preset_owner, HomeProductionTask):
            return False
        if ledger.running or ledger.uncertain:
            self.blocked.update(m.id for m in self._actions.values() if _waits_for_production(m, state.plan))
        for key, task in self._tasks.items():
            m = self._actions[key]
            active = state.runs.get(self._parents[key])
            if (active and active.checkpoint.get("board_followup") and self.queue.action(active).id == key) or (
                task is self.preset_owner and ledger.deliver_after and getattr(task, "submits_home_orders", False)
            ):
                continue
            if (
                (
                    (ledger.running or ledger.uncertain)
                    and getattr(task, "uses_home", False)
                    and not getattr(task, "refreshes_inventory", False)
                    and not isinstance(task, SeedShopTask)
                )
                or (state.plan.production and ledger.deliver_after and getattr(task, "submits_home_orders", False))
                or ((ledger.unsettled or state.runs.keys() - {m.id}) and self._multi_account(m, task))
            ):
                self.blocked.add(m.id)
        if (
            ledger.uncertain
            or (ledger.running and not ledger.slots)
            or any(s.review or s.source == "legacy" for s in ledger.slots)
        ):
            self.blocked.add(PRODUCTION.id)
            if state.plan.production:
                if ledger.starting or any(s.review for s in ledger.slots):
                    raise ReviewRequired(self.tr("请先核对在制工位，再更新库存。"))
                raise ReviewRequired(self.tr("有批次尚未核实入包，请检查游戏后更新库存。"))
        for req in ledger.pending:
            # An existing request completes a finite order step as "pending".
            # Only a recurring root row must wait for the prior request to settle.
            if state.plan.repeat and req.owner in self.queue.members and req.owner not in state.runs:
                m = self.queue.members[req.owner]
                if m.kind == "order":
                    self.blocked.add(req.owner)
                    if req.owner in state.history and not m.schedule and state.history[req.owner].result != "pending":
                        self.queue.note(req.owner, time.time(), "pending")
        return bool(ledger.pending or ledger.slots or ledger.deliver_after)

    @staticmethod
    def _multi_account(member, task):
        if task is None or not getattr(task, "support_multi_account", False):
            return False
        return member.options.get("多账户模式", (task.config or task.default_config).get("多账户模式", False))

    def _load(self, plan):
        self.last_completed_step = None
        self.execution_id = new_id()
        self.plan_revision = plan_revision(self._wake_batch[0] if self._wake_batch else plan)
        self._guard_account = resolve_guard_account(plan.account, self.preset_owner or self)
        if self.trial:
            plan = replace(
                plan, production=False, repeat=False, members=tuple(m for m in plan.members if not m.schedule)
            )
        plan = replace(plan, account=account_key(plan.account))
        if self.wake_active:
            if plan.account and self._guard_account != plan.account:
                raise ReviewRequired(self.tr("请核对账号与家园终端的归属。"))
            if shiny_guard.stopped(self._guard_account):
                raise ReviewRequired(self.tr("请先解除闪光保护。"))
        # Trigger identity follows the saved row even when a legacy task compiles to a group.
        self._timing = None if self.trial else TimingStore(plan)
        history = self._timing.load() if self._timing else {}
        if any(
            action.kind == "daily_step"
            or is_hatch(action)
            or (action.kind == "task" and action.target.endswith("DailyTask"))
            for m in plan.members
            for action in m.children or (m,)
        ):
            from src.tasks.daily.queue_adapter import expand_daily

            plan = expand_daily(plan, self.executor)
        plan = snapshot_production(plan, trial=self.trial, tr=self.tr)
        grouped = {m.id for m in plan.members if m.kind == "task" and m.target.endswith("DailyTask")}
        slots = self._wake_batch[1] if self._wake_batch else None
        self._queue = Scheduler(State(plan, history=history), grouped=grouped, due_slots=slots)
        actions = [
            (row.id, action)
            for row in self.queue.members.values()
            for action in row.children or (row,)
            if action.enabled
        ]
        self._actions = {action.id: action for _, action in actions}
        self._parents = {action.id: parent for parent, action in actions}
        self._tasks = self._member_tasks()
        self.blocked.clear()
        self.skip_id = ""
        self.wait_message = ""
        for key, task in self._tasks.items():
            if task is None:
                raise InvalidMember(self._actions[key].target)
            if (self.wake_active or self._parents[key] != key) and self._multi_account(self._actions[key], task):
                raise InvalidMember(self.tr("多账户任务必须单独运行。"))
        if self._uses_home() and self.home_store.read().account != plan.account:
            try:
                with self.home_store.edit() as ledger:
                    resolve_ledger_accounts(ledger)
                    if ledger.account != plan.account:
                        ledger.bind_empty(plan.account)
            except ValueError as exc:
                raise ReviewRequired(self.tr("请核对账号与家园终端的归属。")) from exc
        self._publish()

    def run(self):
        plan, self.pending_plan = self.pending_plan, None
        key, self.single_route_key = self.single_route_key, None
        token, self.pending_wake_token = self.pending_wake_token, None
        if token is not None:
            from src.super_queue.wake import resolve_wake

            # A queued launch can outlive the saved row, its eligibility or its account.
            batch = resolve_wake(token, time.time())
            if self.trial or key or plan is None or batch is None or batch[0] != plan:
                raise ReviewRequired(self.tr("运行记录已变化，请重新核对。"))
            self._wake_batch = batch
            try:
                return self._run_plan(_wake_plan(*batch))
            finally:
                self._wake_batch = None
        if key:
            return self._single(key)
        if plan is None:
            raise ValueError(self.tr("请从超级队列或家园终端启动。"))
        return self._run_plan(plan)

    def run_preset(self, plan: Plan, *, owner):
        """Borrow the caller's executor slot. The original entry remains the visible stop/pause target."""
        if (
            self._queue is not None
            or self.preset_owner is not None
            or self.pending_plan is not None
            or self.pending_wake_token is not None
            or self.wake_active
            or self.single_route_key
        ):
            raise InvalidMember(self.tr("已有待办"))
        if owner.executor is not self.executor or owner is self or self.executor.current_task not in (None, owner):
            raise InvalidMember(self.tr("已有待办"))
        self.executor.check_enabled()
        if not plan.account and getattr(owner, "current_account_id", ""):
            plan = replace(plan, account=owner.current_account_id)
        with _temporary(
            self,
            preset_owner=owner,
            info=owner.info,
            running=True,
            _enabled=True,
            _paused=False,
            active_time=owner.active_time,
            trial=False,
        ):
            return self._run_plan(plan)

    def _run_plan(self, plan: Plan):
        self.reset_route_state()
        try:
            self._load(plan)
            self._dispatch()
        except RoutePause:
            # A normal return to the framework can trigger "Exit After Task".
            # Keep the game open for the player regardless of their saved setting.
            if self.executor.current_task is (self.preset_owner or self):
                raise
            return False
        except RouteInputReleaseError as error:
            # A failed key release can mask RoutePause during stack unwinding.
            # Preserve the single shiny notification instead of reporting a second stop.
            if not isinstance(error.__context__, RoutePause) or not getattr(error.__context__, "shiny_hold", None):
                raise
            self.logger.exception("Failed to release input after detecting a shiny")
            raise TaskDisabledException() from error
        finally:
            try:
                if self._queue is not None:
                    state = self.queue.state
                    state.action_token = ""
                    if any(self.queue.members[key].options.get("daily_summary") for key in state.runs):
                        from src.tasks.daily.queue_adapter import abort_daily_groups

                        abort_daily_groups(self)
                    for member_id in state.runs:
                        self.queue.note(member_id, time.time(), "stopped")
                    state.runs.clear()
                    self._publish()
            finally:
                self._queue = None
                self._timing = None
                self._tasks.clear()
                self._actions.clear()
                self._parents.clear()
                self._guard_account = None
                self.last_completed_step = None
                self.single_kind = ""
                self.trial = False
                self.reset_route_state()
                if self._patrol_context is not None:
                    from src.patrol.queue_adapter import clear_patrol_context

                    clear_patrol_context(self)

    def on_shiny_found(self, exc, *, released=True, final=False):
        """Called after unwinding the action's inputs, before any recovery or another selection."""
        previous = getattr(exc, "shiny_hold", None)
        if previous and previous.policy == "stop":
            return previous
        hold = previous
        if not hold or not released:
            policy = self.queue.state.plan.shiny_policy if self._queue else "stop"
            hold = exc.shiny_hold = shiny_guard.protect(
                active_account(self), policy, getattr(exc, "area_id", None), released=released
            )
        # Delay the local-only notification until outer input cleanup has finished.
        # A later release failure upgrades this sighting to one global stop event.
        if hold.policy != "stop" and self.queue_context is not None and not final:
            return hold
        from src.remote.events import shiny_notice

        if hold.policy == "stop":
            self.executor.pause()
            message = str(exc)
        else:
            message = self.tr("发现闪光，已冻结相关任务。")
        notice = shiny_notice(self, str(message), hold=hold, account=active_account(self))
        self.log_info(notice, notify=True, images=exc.notification_frame)
        return hold

    def _dispatch(self):
        queue = self.queue
        state = queue.state
        for _ in self.loop(time_out=math.inf, yield_frame=False):
            self.executor.check_enabled()
            if queue.finished:
                return
            if self.paused or self.executor.paused is True or (self.preset_owner and self.preset_owner.paused):
                self.invalidate_difficulties()
                self.last_completed_step = None
                self.executor.sleep(0.1)
                continue
            account = active_account(self)
            if shiny_guard.stopped(account):
                raise ReviewRequired(self.tr("请先解除闪光保护。"))
            available = self._check_home()
            now = time.time()
            frozen = shiny_guard.frozen(account, queue.members.values())
            key = queue.select(now, production=available, blocked=self.blocked, frozen=frozen)
            if queue.dirty:
                self._publish()
            if not key:
                if queue.finished:
                    return
                if self.wake_active and queue.next_at is None:
                    queue.close_blocked_batch(now)
                    return
                if (
                    not self.wake_active
                    and not self.trial
                    and (visit := self.due_replenishment(pending=state.runs))
                    and queue.offer(visit, now)
                ):
                    continue
                if queue.next_at:
                    self.wait_message = (
                        self.tr("下次运行") + " " + time.strftime("%m-%d %H:%M:%S", time.localtime(queue.next_at))
                    )
                elif frozen:
                    self.wait_message = self.tr("请先解除闪光保护。")
                elif not state.plan.repeat or not queue.members:
                    if self.trial:
                        return
                    raise ReviewRequired(self.tr("已有待办") if self.blocked else self.tr("待核对"))
                elif any(h.isolated for h in state.history.values()):
                    self.wait_message = self.tr("待核对")
                elif self.blocked:
                    self.wait_message = self.tr("已有待办")
                else:
                    self.wait_message = self.tr("等待唤醒")
                self.sleep(min(1, max(0.1, (queue.next_at or now + 1) - now)))
                continue
            self.wait_message = ""
            self._run_member(queue.acquire(key, now))
            # A multi-account round leaves the game logged in as the last account.
            if queue.finished or (
                key in queue.members and self._multi_account(queue.members[key], self._tasks.get(key))
            ):
                return
            self.sleep(0.25)

    def _run_member(self, run):
        queue = self.queue
        parent = queue.members[run.member_id]
        member = queue.action(run)
        if shiny_guard.blocks(active_account(self), member):
            queue.freeze(run, time.time())
            self._publish()
            return
        self.info_set(self.tr("轮次"), queue.state.cycle)
        self.info_set(self.tr("当前成员"), member.label or member.target)
        ctx = MemberSession(self, queue, run)
        # Persist the claim before the first game input. A failed write must abort the
        # dispatch, not enter the ordinary task retry path.
        self._publish(dispatch=ctx)
        self.queue_context = ctx
        check_popup = False
        completed = False
        try:
            try:
                self.executor.check_enabled()
                result = self._execute(ctx)
                ctx.elapsed()
            finally:
                # Adjacent group steps share run.id. Retire this token atomically
                # with reading the cooperative request, before publishing another step.
                with self._action_lock:
                    queue.state.action_token = ""
                    skipped = self.skip_id == run.id
                    self.skip_id = ""
            if skipped and member != PRODUCTION:
                result = Done("skipped")
        except RoutePause as exc:
            if self.on_shiny_found(exc, final=True).policy == "stop":
                raise
            queue.freeze(run, time.time())
        except RouteInputReleaseError as exc:
            if isinstance(exc.__context__, RoutePause):
                self.on_shiny_found(exc.__context__, released=False)
            raise
        except (FinishedException, TaskDisabledException, InputFocusError, ReviewRequired):
            raise
        except Exception as exc:
            self.logger.exception(f"Queue member {member.id} failed")
            permanent = isinstance(exc, (InvalidMember, FileNotFoundError, MapLockedError, WaypointLockedError))
            if skipped and member != PRODUCTION and not permanent:
                queue.apply(run, Done("skipped"), time.time())
            else:
                check_popup = (
                    not permanent
                    and isinstance(exc, _SCREEN_ERRORS)
                    and member.kind != "order"
                    and getattr(self._tasks.get(member.id), "needs_frame", True)
                )
                queue.fail(
                    run,
                    time.time(),
                    exc,
                    retry=ctx.retry_allowed,
                    permanent=permanent,
                    recover_while_open=(
                        member.kind == "route"
                        and type(self.preset_owner).__name__ == "RunRouteTask"
                        and member.options.get("recover_while_open") is True
                        and self._window_open()
                    ),
                )
        else:
            if isinstance(result, Done) and result.result == "failed":
                queue.fail(run, time.time(), result.detail, retry=ctx.retry_allowed)
            else:
                queue.apply(run, result, time.time())
                completed = isinstance(result, Done) and result.result == "done"
                if (
                    not self.trial
                    and not self.wake_active
                    and member.kind == "route"
                    and completed
                    and (visit := self.due_replenishment(parent))
                ):
                    queue.offer(visit, time.time())
        finally:
            self.last_completed_step = member.id if completed else None
            self.queue_context = None
        if check_popup and not queue.finished:
            self._recover_bond_level_up()
        if run.member_id not in queue.state.runs:
            if member.kind == "replenish" and "route_group" in member.options:
                self.finish_replenishment(member)
            if member.kind == "daily_step":
                from src.tasks.daily.queue_adapter import finish_daily_group

                finish_daily_group(self, ctx)
        self._publish()
        if queue.finished:
            return
        # A step can pause immediately. A group-level setting applies once to its
        # final outcome, even if the step that failed wasn't the last one.
        step = run.results.get(member.id)
        if (member.pause_on_failure and step and step.result == "failed") or (
            parent.pause_on_failure
            and run.member_id not in queue.state.runs
            and queue.state.history[run.member_id].result == "failed"
        ):
            (self.preset_owner or self).pause()

    def _recover_bond_level_up(self):
        # 成员已释放输入。只清除已识别的遮挡，保留原来的失败结果和重试策略。
        try:
            for frame in self.loop(time_out=3, raise_if_time_out=False):
                if frame is None or self.is_loading_screen(frame):
                    continue
                if not self._handle_bond_level_up(frame):
                    return
        except (CaptureBusyException, CaptureException, RouteNavigationError, TimeoutError) as exc:
            self.logger.warning(f"Cannot check for bond level-up after member failure: {exc}")

    def _execute(self, ctx):
        m = ctx.member
        if m.kind == "order":
            with self.home_store.edit(account=ctx.queue.state.plan.account) as state:
                added = state.queue_order(
                    m.id, int(m.target), m.options.get("quantity", 1), kiln=m.options.get("kiln", False)
                )
            return Done() if added else Done("pending")
        if m.kind == "task":
            if m.target == HomeProductionTask.target and isinstance(self.preset_owner, HomeProductionTask):
                return self.preset_owner.advance(ctx)
            return ctx.task()
        if m.kind == "daily_step":
            from src.tasks.daily.queue_adapter import execute_daily_step

            return execute_daily_step(self, ctx)
        if m.kind == "replenish":
            from src.tasks.home_production.queue_adapter import execute_replenish

            return execute_replenish(self, ctx)
        if m.kind == "route":
            return execute_route(self, ctx, store=route_store)
        if m.kind == "difficulty":
            return execute_difficulty(self, ctx)
        if m.kind == "patrol":
            from src.patrol.queue_adapter import execute_patrol

            return execute_patrol(self, ctx)
        if m == PRODUCTION:
            return self._produce(ctx)
        raise InvalidMember(m.kind)

    def _produce(self, ctx):
        store = self.home_store
        state = store.read()
        account = ctx.queue.state.plan.account
        if state.account != account:
            raise ReviewRequired(self.tr("请核对账号与家园终端的归属。"))
        self._logged_in = False
        self.ensure_main(time_out=self.start_ensure_main_timeout)
        counts = None
        has_orders = bool(state.deliver_after and state.delivery_orders)

        def board_visit(action):
            ctx.retry_allowed = False
            try:
                return action(self, store, expected=state.delivery_orders, account=account)
            except HomeReadError as exc:
                raise ReviewRequired(str(exc)) from exc

        if has_orders and not (state.slots or state.starting):
            scan = board_visit(recheck_reserved)
            if not scan.orders:
                return Done()
            state = store.read()
            counts = scan.counts
        visit = TerminalRunner(self, store).advance(
            threshold=ctx.queue.state.plan.threshold,
            should_yield=ctx.should_yield,
            delivery_kiln=state.delivery_kiln if has_orders else None,
            counts=counts,
            conflicts=pending_conflicts(account),
        )
        if has_orders and visit.delivery_ready:
            board_visit(deliver_reserved)
            return Done()
        if visit.blocked:
            # Back off the member without invalidating the last explicit display snapshot.
            ctx.queue.state.history[PRODUCTION.id].blocked_until = time.time() + 60
            if visit.conflict:
                return Done("pending", self.tr("生产与家园待办冲突"))
            return Done("materials")
        if visit.progressed:
            ctx.progress()
            if has_orders and not store.read().slots:
                board_visit(recheck_reserved)
        if visit.check_at:
            pending = store.read().slots
            slots = {"observed": [(r.id, r.observed) for r in pending]}
            if ctx.entry == Entry.WAKE and slots["observed"] == ctx.checkpoint.get("observed"):
                slots["stalls"] = ctx.checkpoint.get("stalls", 0) + 1
                if slots["stalls"] >= 6:
                    raise InvalidMember(self.tr("成员长时间没有进展。"))
            if visit.yielded:
                if self.skip_id == ctx.run.id:
                    return Defer(max(time.time() + 5, visit.check_at), slots)
                return Yield(slots)
            return Defer(max(visit.check_at, time.time() + 1), slots)
        return Done()
