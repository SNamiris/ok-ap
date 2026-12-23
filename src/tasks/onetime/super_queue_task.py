"""Framework entry point and editor capture."""

import math
import time
from copy import deepcopy
from dataclasses import replace
from threading import Lock
from typing import TYPE_CHECKING

from ok import CannotFindException, FinishedException, TaskDisabledException, WaitFailedException
from ok.task.exceptions import CaptureBusyException, CaptureException

from src.account.session import SessionLost, active_account
from src.core.base_mixin.map_mixin import MapLockedError, MapUnavailableError, WaypointLockedError
from src.core.base_mixin.runtime_mixin import FocusRecoveryFailed
from src.core.game_window import capture_manual_frame
from src.data.page import Page, PageNotFoundError
from src.home.forge import ForgeExitError
from src.home.production import BatchUnconfirmed
from src.home.reading import HomeReadError
from src.home.scheduler import TerminalRunner, Visit
from src.home.terminal import LedgerConflictError
from src.image.bond_level_up import bond_level_up_visible
from src.image.map_location import locate_player
from src.image.team_portraits import valid_frame
from src.interaction.game_interaction import GameInteraction
from src.interaction.key import InputReleaseError
from src.interaction.mouse import InputFocusError
from src.patrol import PatrolPoint
from src.route.base_scheduler import RoutePause
from src.route.navigation import ROUTE_FOCUS_ERRORS, RouteFocusError, RouteInputReleaseError, RouteNavigationError
from src.route.queue_adapter import RouteQueueMixin, execute_difficulty, execute_route
from src.route.shiny_alert import notify_route_pause
from src.route.store import route_store
from src.route.task import BaseRouteTask
from src.super_queue.model import PRODUCTION, Member, Plan, digest, new_id
from src.super_queue.scheduler import Defer, Done, Scheduler, State, Yield
from src.super_queue.shiny import shiny_guard
from src.super_queue.store import TimingStore, plan_revision
from src.tasks.account_session import QueueEnvironment
from src.tasks.onetime.home_inventory_task import HomeProductionTask
from src.tasks.onetime.home_order_task import deliver_reserved, recheck_reserved
from src.tasks.queue_members import InvalidMember, MemberSession, ReviewRequired, _temporary, registered

if TYPE_CHECKING:
    from src.tasks.daily.queue_adapter import CommissionVisit

_SCREEN_ERRORS = (
    PageNotFoundError,
    RouteNavigationError,
    MapUnavailableError,
    HomeReadError,
    CannotFindException,
    WaitFailedException,
    TimeoutError,
)


def _interrupted_pause(error):
    """Both the route and the device can fail to release the same key while unwinding."""
    seen = set()
    while error is not None and id(error) not in seen:
        if isinstance(error, RoutePause):
            return error
        seen.add(id(error))
        error = error.__context__
    return None


def _home_step(member):
    return member.kind == "daily_step" and member.target in {
        "harvest",
        "add_seeds",
        "hatch",
        "seed",
        "replenish",
    }


def _is_production(member):
    return member.kind in ("production", "replenish") or (member.kind == "daily_step" and member.target == "replenish")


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
        self.pending_batch = None
        self.pending_environments = None
        self.pending_block_id = ""
        self.pending_accounts_path = None
        self.batch_progress = None
        self.batch_result = None
        self.last_plan_account = ""
        self.environment: QueueEnvironment | None = None
        self._launch_environment: QueueEnvironment | None = None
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
        self.commission_visit: CommissionVisit | None = None
        self._patrol_context = None
        self.preset_owner = None
        self.blocked = set()
        self._pending_orders = set()
        self.wait_message = ""
        self.skip_id = ""
        self.trial = False

    def next_frame(self):
        if self._capturing:
            return capture_manual_frame(self.executor.device_manager)
        return super().next_frame()

    def _ensure_main(self, esc, time_out=30.0):
        # 仅在队列成员静止归位时允许短暂空帧。路线移动和成员执行期间仍由原检查中止。
        if self.queue_context and self.running_route_key is None and self.scheduler is None:
            with _temporary(self, _waiting_for_arrival=True):
                return super()._ensure_main(esc, time_out=time_out)
        return super()._ensure_main(esc, time_out=time_out)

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
        # A physical settlement cannot be skipped safely.
        if (
            m.kind in ("production", "order", "replenish")
            or (m.kind == "daily_step" and m.target in ("seed", "commission", "replenish", "hatch"))
            or getattr(task, "uses_home", False)
        ):
            return ""
        return digest([self.execution_id, ctx.run.id, m.id, self.dispatch_seq])

    def _retry_timing(self, operation):
        """Only repeat the storage operation, never acquisition or game input."""
        try:
            return operation()
        except OSError:
            for attempt, _ in enumerate(self.loop(time_out=6, yield_frame=False, raise_if_time_out=False)):
                self.executor.sleep(0.25 * 2**attempt)
                self.executor.check_enabled()
                try:
                    return operation()
                except OSError:
                    if attempt == 2:
                        break
            raise

    def _publish(self, *, dispatch=None):
        if timing := self._timing:
            self._retry_timing(lambda: timing.save(self.queue.state.history))
        if dispatch is not None:
            self.dispatch_seq += 1
            self.queue.state.action_token = self._skip_token(dispatch)
        # Qt reads a separate copy while the executor continues scheduling.
        self.snapshot = deepcopy(self.queue.state)
        self.queue.dirty = False

    @property
    def session(self) -> QueueEnvironment:
        if self.environment is None:
            raise RuntimeError("Queue session not initialized")
        return self.environment

    @property
    def home_store(self):
        return self.session.home_store

    def verify_home_session(self) -> None:
        """Revalidate the executor's live identity before a terminal operation."""
        self.session.check_access(self, shiny_guard)

    def _member_tasks(self):
        rows = [m for m in self._actions.values() if m.kind == "task"]
        registered_tasks = registered(self.executor) if rows else {}
        tasks = {m.id: registered_tasks.get(m.target) for m in rows}
        # A daily order has the same ownership, skip and reservation rules as a board row.
        for m in self._actions.values():
            if m.kind == "daily_step" and m.target == "home_order":
                from src.tasks.daily.queue_adapter import daily_step_task

                tasks[m.id] = daily_step_task(self.executor, m)
        return tasks

    def _uses_home(self):
        return (
            self.queue.state.plan.production
            or any(m.kind in ("order", "replenish") or _home_step(m) for m in self._actions.values())
            or any(m.options.get("replenish") for m in self.queue.members.values())
            or any(getattr(task, "uses_home", False) for task in self._tasks.values())
        )

    def _board_followup_active(self, *, exclude=None):
        # Only a live step owns the cards. A later launch can resume from the ledger.
        return any(
            run is not exclude
            and run.checkpoint.get("board_followup")
            and getattr(self._tasks.get(self.queue.action(run).id), "submits_home_orders", False)
            for run in self.queue.unfinished_runs()
        )

    def _check_home(self):
        state = self.queue.state
        self._pending_orders.clear()
        if not self._uses_home():
            return False
        ledger = self.session.checked_home(self.tr)
        self.blocked.clear()
        if ledger.starting and state.plan.production:
            raise ReviewRequired(self.tr("请先核对开工结果，再更新库存。"))
        if ledger.has_unverified_batches:
            self.blocked.update(m.id for m in self._actions.values() if m.kind == "daily_step" and m.target == "hatch")
        if state.plan.production and (
            (ledger.uncertain and not ledger.starting) or (ledger.running and not ledger.slots)
        ):
            raise ReviewRequired(self.tr("有批次尚未核实入包，请检查游戏后更新库存。"))
        owners = {
            req.owner
            for req in ledger.pending
            if req.owner in self._actions and self._actions[req.owner].kind == "order"
        }
        if state.plan.repeat and ledger.deliver_after and (state.plan.production or self._board_followup_active()):
            # A repeating board-only row must not spin while the original cards are reserved.
            owners.update(
                key
                for key, task in self._tasks.items()
                if getattr(task, "submits_home_orders", False) and not self.queue.members[self._parents[key]].schedule
            )
        for key in {self._parents[uid] for uid in owners} - state.runs.keys():
            member = self.queue.members[key]
            # A mixed group can still have work. A group consisting entirely
            # of already registered orders has no execution to time.
            if all(s.id in owners for s in member.children or (member,) if s.enabled):
                self._pending_orders.add(key)
                if state.plan.repeat and not member.schedule:
                    self.blocked.add(key)
                    if state.history[key].result != "pending":
                        self.queue.note(key, time.time(), "pending")
        if not state.plan.production or not ledger.has_production_work:
            return False
        key = self._work_key(ledger)
        if (
            self._last_round
            and key[1:] == self._last_round[1:]
            and any(self.queue.members[uid].is_production_cycle for uid in state.runs)
        ):
            # A peer starting a new rotation cannot pre-empt the group's timer.
            return False
        return key != self._last_round

    def _load(self, plan):
        self.last_completed_step = None
        self._last_round = None
        self.commission_visit = None
        if self._launch_environment is None:
            self.execution_id = new_id()
        self.plan_revision = plan_revision(self._wake_batch[0] if self._wake_batch else plan)
        self.environment = self._launch_environment or QueueEnvironment.current(self.preset_owner or self)
        env = self.session
        env.attach(self, shiny_guard)
        runtime = env.runtime or env.compile(plan, self.executor, trial=self.trial, tr=self.tr)
        self._timing = None if self.trial else self._retry_timing(lambda: env.timing(plan))
        history = self._timing.load() if self._timing else {}
        slots = self._wake_batch[1] if self._wake_batch else None
        self._queue = Scheduler(State(runtime, history=history), due_slots=slots)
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
        if self._uses_home():
            env.checked_home(self.tr)
        self._publish()

    def run(self):
        plan, self.pending_plan = self.pending_plan, None
        prepared, self.pending_batch = self.pending_batch, None
        environments, self.pending_environments = self.pending_environments, None
        selected, self.pending_block_id = self.pending_block_id, ""
        accounts_path, self.pending_accounts_path = self.pending_accounts_path, None
        self.batch_progress = self.batch_result = None
        key, self.single_route_key = self.single_route_key, None
        token, self.pending_wake_token = self.pending_wake_token, None
        if prepared is not None:
            from src.tasks.account_batch import run_batch

            if token is not None or plan is not None or key:
                raise InvalidMember(self.tr("已有待办"))
            return run_batch(
                self, prepared, environments=environments, selected_block_id=selected, accounts_path=accounts_path
            )
        if token is not None:
            from src.super_queue.wake import resolve_wake

            # A queued launch can outlive the saved row, its eligibility or its account.
            batch = self._retry_timing(lambda: resolve_wake(token, time.time(), owner=self))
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
            or self.pending_batch is not None
            or self.pending_wake_token is not None
            or self.wake_active
            or self.single_route_key
        ):
            raise InvalidMember(self.tr("已有待办"))
        if owner.executor is not self.executor or owner is self or self.executor.current_task not in (None, owner):
            raise InvalidMember(self.tr("已有待办"))
        self.executor.check_enabled()

        self.batch_progress = self.batch_result = None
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
        released = True
        failure = None
        try:
            self._load(plan)
            with self.use_account(self.session.scope):
                self._dispatch()
            self.session.outcome = self.queue.outcome(self.execution_id, self.session.review)
            return self.session.outcome
        except RoutePause as exc:
            failure = exc
            # A normal return to the framework can trigger "Exit After Task".
            # Keep the game open for the player regardless of their saved setting.
            if self.executor.current_task is (self.preset_owner or self):
                raise
            return False
        except (RouteInputReleaseError, InputReleaseError) as error:
            failure = error
            released = False
            # A failed key release can mask RoutePause during stack unwinding.
            # Preserve the single shiny notification instead of reporting a second stop.
            if not getattr(_interrupted_pause(error), "shiny_hold", None):
                raise
            self.logger.exception("Failed to release input after detecting a shiny")
            raise TaskDisabledException() from error
        except BaseException as exc:
            failure = exc
            raise
        finally:
            try:
                if self._queue is not None:
                    state = self.queue.state
                    state.action_token = ""
                    if any(self.queue.members[key].options.get("daily_summary") for key in state.runs):
                        from src.tasks.daily.queue_adapter import abort_daily_groups

                        abort_daily_groups(self, state.runs.values())
                    for member_id, run in state.runs.items():
                        if self.trial and failure is None and run.phase == "retry":
                            self.queue.note(member_id, time.time(), "failed", state.history[member_id].detail)
                        else:
                            detail = str(failure) if failure is not None and run.phase == "running" else ""
                            self.queue.note(member_id, time.time(), "stopped", detail)
                    state.runs.clear()
                    if self.session.outcome is None:
                        self.session.outcome = replace(
                            self.queue.outcome(self.execution_id, self.session.review),
                            status="stopped",
                            released=released,
                        )
                    # acquire() sets last_slot before the first write. Never persist
                    # a failed claim on the way out or hide the original exception.
                    if failure is None:
                        self._publish()
                    else:
                        self.snapshot = deepcopy(state)
            finally:
                self._queue = None
                self._timing = None
                self._tasks.clear()
                self._actions.clear()
                self._parents.clear()
                self._guard_account = None
                self.environment = None
                self.skip_id = ""
                self.queue_context = None
                self.wait_message = ""
                self.last_completed_step = None
                self.commission_visit = None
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
        notify_route_pause(self, exc, notice)
        return hold

    def _offer_final_production(self):
        queue = self.queue
        if not queue.finished or queue.stopped or not queue.state.plan.production:
            return False
        ledger = self.session.checked_home(self.tr)
        if not ledger.has_production_work or self._work_key(ledger) == self._last_round:
            return False
        return queue.offer_production(time.time())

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
                if self.commission_visit:
                    self.commission_visit.reusable = False
                self.executor.sleep(0.1)
                continue
            self.session.check_access(self, shiny_guard)
            available = self._check_home()
            now = time.time()
            frozen = self.session.frozen(self, shiny_guard, queue.members.values())
            key = queue.select(
                now, production=available, blocked=self.blocked, frozen=frozen, pending_orders=self._pending_orders
            )
            if queue.dirty:
                self._publish()
            if not key:
                if self.commission_visit:
                    self.commission_visit.reusable = False
                if queue.finished:
                    # Selection itself can consume the last held timer without a dispatch.
                    if self._offer_final_production():
                        self._publish()
                        continue
                    return
                if self.wake_active and queue.next_at is None:
                    queue.close_blocked_batch(now)
                    return
                if (
                    not self.wake_active
                    and not self.trial
                    and not queue.ordinary_done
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
            # acquire() consumes a scheduled occurrence. Finish the previous visit first,
            # then re-evaluate priority, timers and protection at the new time.
            if self.commission_visit and not self.commission_visit.matches(self, queue.pending_run(key, now)):
                self.commission_visit.leave(self)
                self.commission_visit = None
                continue
            self._run_member(queue.acquire(key, now))
            if queue.finished:
                return
            self.sleep(0.25)

    def _run_member(self, run):
        queue = self.queue
        parent = queue.members[run.member_id]
        member = queue.action(run)
        if self.session.blocks(self, shiny_guard, member):
            if self.commission_visit:
                self.commission_visit.reusable = False
            queue.freeze(run, time.time())
            self._publish()
            return
        self.info_set(self.tr("轮次"), queue.state.cycle)
        name = member.label or member.target
        if not member.label and _is_production(member):
            name = self.tr("随队制作") if member == PRODUCTION else self.tr("单轮制作")
        self.info_set(self.tr("当前成员"), name)
        ctx = MemberSession(self, queue, run)
        # Persist the claim before the first game input. A failed write must abort the
        # dispatch, not enter the ordinary task retry path.
        self._publish(dispatch=ctx)
        self.queue_context = ctx
        check_popup = False
        completed = False
        next_visit = None
        try:
            try:
                self.executor.check_enabled()
                result = self._execute_with_recovery(ctx)
                ctx.check_settlement()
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
        except (RouteInputReleaseError, InputReleaseError) as exc:
            if interrupted := _interrupted_pause(exc):
                self.on_shiny_found(interrupted, released=False)
            raise
        except ForgeExitError as exc:
            message = self.tr("锻造后无法确认已返回家园，已停止本次调度。")
            if self.session.checked_home(self.tr).interrupted_forge:
                message += " " + self.tr("请在制作详情中手动核对锻造是否已开工。")
            raise ReviewRequired(message) from exc
        except BatchUnconfirmed as exc:
            raise ReviewRequired(self.tr("请先核对开工结果，再更新库存。")) from exc
        except LedgerConflictError as exc:
            raise ReviewRequired(self.tr("运行记录已变化，请重新核对。")) from exc
        except SessionLost as exc:
            raise ReviewRequired(str(exc)) from exc
        except (FinishedException, TaskDisabledException, ReviewRequired):
            raise
        except Exception as exc:
            ctx.check_settlement()
            if isinstance(exc, InputFocusError):
                raise
            if isinstance(exc, HomeReadError) and _is_production(member):
                ledger = self.session.checked_home(self.tr)
                if ledger.starting or ledger.uncertain or (ledger.running and not ledger.slots):
                    raise ReviewRequired(str(exc)) from exc
                self._last_round = self._work_key(ledger)
            if isinstance(exc, OSError) and (
                member.kind in ("order", "production", "replenish")
                or _home_step(member)
                or getattr(self._tasks.get(member.id), "uses_home", False)
            ):
                raise ReviewRequired(self.tr("待核对")) from exc
            self.logger.exception(f"Queue member {member.id} failed")
            # An identified settlement failure is returned as Done only after a safe exit.
            # An unexpected error after entering battle leaves the UI and spending uncertain.
            if member.kind == "daily_step" and member.target == "commission" and not ctx.retry_allowed:
                raise ReviewRequired(self.tr("待核对")) from exc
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
                if isinstance(result, Yield) and member.kind == "daily_step" and member.target == "commission":
                    from src.tasks.daily.queue_adapter import CommissionVisit

                    next_visit = CommissionVisit.from_session(ctx)
                if (
                    not self.trial
                    and not self.wake_active
                    and member.kind == "route"
                    and completed
                    and (visit := self.due_replenishment(parent))
                ):
                    queue.offer(visit, time.time())
        finally:
            self.commission_visit = next_visit
            self.last_completed_step = member.id if completed else None
            self.queue_context = None
        # The action has settled. Save its end-based cooldown before a popup
        # check, report or supplemental visit can be interrupted.
        try:
            self._publish()
            if check_popup and not queue.finished:
                self._recover_bond_level_up(ctx)
        except Exception:
            # A completed group has already left state.runs. Plan cleanup can
            # only write reports for the other, still active groups.
            if run.member_id not in queue.state.runs and parent.options.get("daily_summary"):
                from src.tasks.daily.queue_adapter import abort_daily_groups

                abort_daily_groups(self, (run,))
            raise
        if run.member_id not in queue.state.runs:
            if member.kind == "replenish" and "route_group" in member.options:
                self.finish_replenishment(member)
            if member.kind == "daily_step":
                from src.tasks.daily.queue_adapter import finish_daily_group

                finish_daily_group(self, ctx)
        if member != PRODUCTION and self._offer_final_production():
            self._publish()
        # A member requesting inspection must pause even when it ends the entire plan.
        if ctx.pause_reason:
            owner = self.preset_owner or self
            owner.log_error(ctx.pause_reason, notify=True)
            owner.pause()
            return
        if queue.stopped:
            return
        # A step can pause immediately. A group-level setting applies once to its
        # final outcome, even if the step that failed wasn't the last one.
        step = run.results.get(member.id)
        if (member.pause_on_failure and step and step.result == "failed") or (
            parent.pause_on_failure
            and run.member_id not in queue.state.runs
            and queue.state.history[run.member_id].result == "failed"
        ):
            if queue.finished:
                self.session.pause_after = True
            else:
                (self.preset_owner or self).pause()

    def _known_screen(self, frame):
        # Only inspect the newly captured frame. The member will locate its next action again.
        if not valid_frame(frame) or self._main_prompt_visible(frame):
            return False
        if bond_level_up_visible(frame) or any(
            self._ui_page_appear_in_frame(page, frame) for page in Page.iter_pages()
        ):
            return True
        return (
            self.queue_context is not None
            and not self._unknown_main_blocked(frame)
            and self.queue_context.recover_page(self, frame) is not None
        )

    def _restore_focus(self, ctx, focus):
        ctx.check_settlement()
        self.executor.check_enabled()
        ctx.check_target()
        self.session.check_access(self, shiny_guard)
        if isinstance(focus, RouteFocusError):
            focus = InputFocusError(str(focus), hwnd=ctx.hwnd)
        if focus.hwnd != ctx.hwnd:
            raise FocusRecoveryFailed(self.tr("游戏窗口或输入设备已变化，请重新连接。")) from focus
        if _is_production(ctx.member):
            ledger = self.session.checked_home(self.tr)
            if ledger.starting or ledger.uncertain or ledger.interrupted_forge or (ledger.running and not ledger.slots):
                raise ReviewRequired(self.tr("请先核对开工结果，再更新库存。")) from focus
        if ctx.member.kind == "daily_step" and ctx.member.target == "commission" and not ctx.retry_allowed:
            raise ReviewRequired(self.tr("待核对")) from focus
        try:
            self.recover_input_focus(focus, self._known_screen, time_out=self.start_ensure_main_timeout)
        except (TaskDisabledException, FinishedException, InputFocusError, InputReleaseError, RoutePause):
            raise
        except Exception as exc:
            raise FocusRecoveryFailed(self.tr("未能确认游戏画面，请检查遮挡或返回主界面。")) from exc
        ctx.check_target()
        self.session.check_access(self, shiny_guard)
        if self.session.blocks(self, shiny_guard, ctx.member):
            raise ReviewRequired(self.tr("请先解除闪光保护。"))

    def _execute_with_recovery(self, ctx):
        # One immediate re-entry, within this dispatch and its original checkpoint.
        # A second interruption goes through the member's normal retry budget.
        for resumed in (False, True):
            try:
                try:
                    result = self._execute(ctx)
                finally:
                    ctx.release_inputs()
            except (
                TaskDisabledException,
                FinishedException,
                RoutePause,
                RouteInputReleaseError,
                InputReleaseError,
                ReviewRequired,
            ):
                raise
            except Exception as exc:
                focus = exc if isinstance(exc, ROUTE_FOCUS_ERRORS) else ctx.pending_focus
                if focus is None or not isinstance(ctx.device, GameInteraction):
                    raise
                self._restore_focus(ctx, focus)
                if ctx.result is not None:
                    return ctx.result
                if self.skip_id == ctx.run.id and ctx.member != PRODUCTION:
                    return Done("skipped")
                ctx.check()
                if not isinstance(exc, ROUTE_FOCUS_ERRORS):
                    raise
                if resumed or not (ctx.retry_allowed or ctx.resume_flight):
                    raise RouteNavigationError(str(exc)) from exc
                self.executor.check_enabled()
                if ctx.resume_flight:
                    # Only the interrupted flight may re-enter. The patrol adapter
                    # will veto ordinary whole-package retries again on exit.
                    ctx.retry_allowed = True
                    ctx.resume_flight = False
            else:
                if ctx.pending_focus is not None:
                    self._restore_focus(ctx, ctx.pending_focus)
                return result

    def _recover_bond_level_up(self, ctx):
        # 成员已释放输入。只清除已识别的遮挡，保留原来的失败结果和重试策略。
        try:
            for frame in self.loop(time_out=3, raise_if_time_out=False):
                if frame is None or self.is_loading_screen(frame):
                    continue
                if not self._handle_bond_level_up(frame):
                    return
        except InputFocusError as exc:
            ctx.release_inputs()
            with _temporary(self, queue_context=ctx):
                self._restore_focus(ctx, exc)
        except (CaptureBusyException, CaptureException, RouteNavigationError, TimeoutError) as exc:
            self.logger.warning(f"Cannot check for bond level-up after member failure: {exc}")

    def _execute(self, ctx):
        m = ctx.member
        if m.kind == "order":
            with self.session.edit_home() as state:
                added = state.queue_order(
                    m.id, int(m.target), m.options.get("quantity", 1), kiln=m.options.get("kiln", False)
                )
            return Done() if added else Done("pending")
        if getattr(self._tasks.get(m.id), "submits_home_orders", False):
            if self._board_followup_active(exclude=ctx.run):
                return Done("pending", self.tr("已下单，待制作后再次交付。"))
            if ctx.queue.state.plan.production:
                ledger = self.session.checked_home(self.tr)
                # Normally the supplemental pass revisits old cards. A daily production
                # step can already have consumed that pass by collecting the last batch.
                # In that case let the daily order recheck its reservations directly.
                if ledger.deliver_after and (m.kind != "daily_step" or self._last_round != self._work_key(ledger)):
                    return Done("pending", self.tr("已下单，待制作后再次交付。"))
        if m.kind == "task":
            return ctx.task()
        if m.kind == "daily_step":
            from src.tasks.daily.queue_adapter import execute_daily_step

            return execute_daily_step(self, ctx)
        if m.kind == "replenish" or m == PRODUCTION:
            return self.replenish_once(ctx)
        if m.kind == "route":
            return execute_route(self, ctx, store=route_store)
        if m.kind == "difficulty":
            return execute_difficulty(self, ctx)
        if m.kind == "patrol":
            from src.patrol.queue_adapter import execute_patrol

            return execute_patrol(self, ctx)
        raise InvalidMember(m.kind)

    def _work_key(self, ledger):
        # Reading or collecting a slot is not a new order. Only new demand can
        # earn another visit before the next ordinary rotation. A finite queue
        # can wrap the cursor to pick up a cooling row without starting over.
        state = self.queue.state
        return (
            state.cycle if state.plan.repeat else 0,
            tuple((r.id, r.quantity) for r in ledger.pending if r.source != "rule"),
            tuple(rule for rule in ledger.rules if rule.enabled),
            tuple((r.id, r.quantity) for r in ledger.equip_requests if r.remaining),
            tuple(ledger.delivery_orders),
        )

    def replenish_once(self, ctx):
        """Run one pass. A cycle group may schedule a fresh pass after returning control."""
        ctx.retry_allowed = False
        owner = self.preset_owner if isinstance(self.preset_owner, HomeProductionTask) else None
        if owner:
            owner.waiting_until = 0
            if self.home_store is not owner.active_store:
                raise ReviewRequired(self.tr("请核对账号与家园终端的归属。"))
        state = self.session.checked_home(self.tr)
        if not state.has_production_work:
            result = self._frozen_result() if state.has_frozen else Done("skipped", self.tr("没有待办"))
            return owner.finish_round(result) if owner else result
        if state.starting:
            raise ReviewRequired(self.tr("请先核对开工结果，再更新库存。"))
        if state.uncertain or (state.running and not state.slots):
            raise ReviewRequired(self.tr("有批次尚未核实入包，请检查游戏后更新库存。"))

        # A failed explicit visit must not be replayed by the automatic row.
        self._last_round = self._work_key(state)
        self._logged_in = False
        self.ensure_main(time_out=self.start_ensure_main_timeout)
        self.verify_home_session()
        visit = TerminalRunner(self, self.home_store).replenish_once()
        if visit.progressed:
            ctx.progress()
        current = self.session.checked_home(self.tr)
        if current.starting:
            raise ReviewRequired(self.tr("请先核对开工结果，再更新库存。"))
        self._last_round = self._work_key(current)
        if ctx.member == PRODUCTION:
            return self._produce(state, current, visit)

        cycle = not self.trial and ctx.queue.members[ctx.run.member_id].is_production_cycle
        result = self._round_result(current, visit, report_materials=cycle)
        if cycle and visit.check_at and current.prepare_inventory:
            result = self._continue_production(current, ctx.checkpoint, visit.check_at, result)
        return owner.finish_round(result) if owner else result

    def _continue_production(self, state, checkpoint, check_at, result):
        if not state.has_production_work:
            return result
        observed = (
            tuple(slot.id for slot in state.slots),
            tuple((r.id, r.started, r.in_flight) for r in state.equip_requests),
        )
        stalled = checkpoint.get("observed") == observed
        stalls = checkpoint.get("stalls", 0) + 1 if stalled else 0
        if stalls >= 6:
            return Done("pending", self.tr("成员长时间没有进展。"))
        return Defer(max(time.time() + 0.1, check_at), {"observed": observed, "stalls": stalls})

    def _frozen_result(self):
        return Done("pending", self.tr("部分物品已冻结，请手动核对开工结果。"))

    def _round_result(self, current, visit: Visit, *, report_materials=False):
        if visit.frozen or current.has_frozen:
            return self._frozen_result()
        if visit.conflict:
            return Done("pending", self.tr("生产与家园待办冲突"))
        if visit.manual_collection:
            return Done("pending", self.tr("自动收取已关闭，请收取产物后再制作。"))
        if report_materials and visit.blocked:
            return Done("materials", self.tr("原料不足，已保留请求。"))
        if not visit.progressed:
            checked = [current.results.get(rule.rule_id) for rule in current.rules if rule.enabled]
            if not visit.blocked and checked and all(r and r.status == "stock" for r in checked):
                return Done(detail=self.tr("已备齐"))
            if visit.blocked or any(r and r.status in ("minimum", "unknown") for r in checked):
                return Done("pending", self.tr("本轮没有可排产的请求。"))
        return Done()

    def _produce(self, before, current, visit: Visit):
        """A supplemental pass may revisit its original cards once, without taking new ones."""
        if before.deliver_after and before.delivery_orders and not current.has_unverified_batches:
            self.verify_home_session()
            action = deliver_reserved if visit.delivery_ready else recheck_reserved
            try:
                action(self, self.home_store, expected=before.delivery_orders, account=before.account)
            except HomeReadError as exc:
                self.verify_home_session()
                # Some cards may already have been acknowledged. Removing them
                # must not earn another visit as the finite queue drains.
                self._last_round = self._work_key(self.session.checked_home(self.tr))
                return Done("pending", str(exc))
            current = self.session.checked_home(self.tr)
            self._last_round = self._work_key(current)
            if not current.has_production_work:
                return self._frozen_result() if current.has_frozen else Done()
        return self._round_result(current, visit, report_materials=True)
