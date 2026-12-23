"""Advance a single patrol package, with a bounded budget for each flight."""

from dataclasses import replace

from ok.task.exceptions import FinishedException, TaskDisabledException

from src.core.base_mixin.map_mixin import MapLockedError, WaypointLockedError
from src.interaction.mouse import InputFocusError
from src.patrol.progress import Progress
from src.patrol.store import patrol_store
from src.route.navigation import RouteInputReleaseError
from src.route.recovery import RouteRetriesExhausted
from src.route.task import BaseRouteTask
from src.super_queue.shiny import check_strategy
from src.tasks.queue_members import InvalidMember, ReviewRequired

DEFER_AFTER = 3
MAX_RETRIES = 5
MAX_ATTEMPTS = 1 + MAX_RETRIES
_DEFER_IMMEDIATELY = (MapLockedError, WaypointLockedError, RouteRetriesExhausted)


class PatrolRunner:
    def __init__(self, task, *, max_attempts=MAX_ATTEMPTS):
        self.task = task
        self.max_attempts = min(MAX_ATTEMPTS, max_attempts)
        self.restore_hud = False

    def ensure_main(self, esc, time_out, after_sleep):
        """Framework startup happens before run() and has no queue slot yet."""
        task = self.task
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                return BaseRouteTask.ensure_main(task, esc, time_out, after_sleep)
            except (TaskDisabledException, FinishedException, InputFocusError):
                raise
            except Exception as exc:
                if not task._window_open() or task.paused:
                    raise
                if attempt < MAX_ATTEMPTS or isinstance(exc, RouteInputReleaseError):
                    task._wait_to_retry(exc, attempt)
                if attempt == MAX_ATTEMPTS:
                    raise

    def run_package(self, key, position, total, *, other_packages):
        """Visit each pending subroute once. The host alone decides when to run the package again."""
        task = self.task
        checkpoint = task._checkpoint
        try:
            # Only the first trusted load determines this pass's length. A
            # deferred flight is appended, never re-run during this pass.
            remaining = None
            while remaining != 0:
                plan = checkpoint.plan
                deferred = self._attempt(key, position, total, other_packages)
                if checkpoint.skipped:
                    self._report("stopped", "")
                    return
                pending = checkpoint.pending_subroutes
                if remaining is None or checkpoint.plan is not plan:
                    remaining = len(pending)
                remaining -= 1
                index = pending.popleft()
                if deferred:
                    pending.append(index)
        except (TaskDisabledException, FinishedException, InputFocusError, ReviewRequired) as exc:
            self._report("stopped", str(exc))
            raise
        except InvalidMember as exc:
            self._report("failed", str(exc), terminal=True)
            raise

    def _run_entry(self, key, position, total):
        task = self.task
        try:
            plan = patrol_store.load_for_run(key)
        except (KeyError, OSError, ValueError) as exc:
            error = InvalidMember if isinstance(exc, (KeyError, FileNotFoundError, ValueError)) else OSError
            raise error(
                task.tr("无法加载队列第 {number} 项「{route}」。{error}").format(number=position, route=key, error=exc)
            ) from exc
        task.info_set(task.tr("巡游"), f"{position}/{total} · {plan.name}")
        check_strategy(task, "patrol", not plan.builtin)
        if self.restore_hud:
            task.ensure_main(time_out=task.start_ensure_main_timeout if task._checkpoint.started is None else 30)
            self.restore_hud = False
        task.run_patrol(plan.directory)

    def _attempt(self, key, position, total, other_packages):
        """Return True only when the current unit must go to the back of its queue."""
        task = self.task
        checkpoint = task._checkpoint
        streak = backoff = 0
        while True:
            plan = checkpoint.plan
            try:
                task.executor.check_enabled()
                if task.paused:
                    task.executor.sleep(0.1)
                    if task.paused:
                        raise TaskDisabledException()
                task.progress = None
                self._run_entry(key, position, total)
            except (TaskDisabledException, FinishedException, InputFocusError, ReviewRequired, InvalidMember):
                raise
            except Exception as exc:
                if plan is not None and checkpoint.plan is not plan:
                    streak = backoff = 0
                release = isinstance(exc, RouteInputReleaseError)
                if release:
                    # This also propagates a stop or handoff masked by key-up failure.
                    task._wait_to_retry(exc, backoff + 1)
                if not task._window_open() or task.paused:
                    raise TaskDisabledException(str(exc)) from exc
                self.restore_hud = True
                pending = checkpoint.pending_subroutes
                state = checkpoint.subroutes[pending[0]]
                streak += 1
                state.failures += 1
                state.error = str(exc) or type(exc).__name__
                state.finished = state.failures >= self.max_attempts or not checkpoint.replay_safe
                task.logger.exception(
                    f"Patrol {position}/{total} #{pending[0] + 1} attempt {state.failures}/{self.max_attempts}: {exc}"
                )
                self._report("failed", state.error, terminal=state.finished)
                if state.finished:
                    return False
                if (other_packages or len(pending) > 1) and (
                    streak >= DEFER_AFTER or isinstance(exc, _DEFER_IMMEDIATELY)
                ):
                    return True
                backoff += 1
                if not release:
                    task._wait_to_retry(exc, backoff)
            else:
                if checkpoint.skipped:
                    return False
                pending = checkpoint.pending_subroutes
                state = checkpoint.subroutes[pending[0]]
                state.finished = True
                state.error = ""
                if len(pending) == 1:
                    failed = checkpoint.failed_subroutes
                    error = " · ".join(f"#{number} {message}" for number, message in failed)
                    self._report("failed" if failed else "completed", error, terminal=bool(failed))
                return False

    def _report(self, status, error, *, terminal=False):
        task = self.task
        checkpoint = task._checkpoint
        if checkpoint.plan is None or checkpoint.started is None:
            return
        progress = task.progress
        if progress is None:
            # HUD recovery or a later snapshot load can fail before the scheduler starts.
            progress = Progress(
                checkpoint.plan,
                status,
                None,
                frozenset(checkpoint.completed),
                None,
                tuple(checkpoint.discoveries.items),
                None,
                subroute=checkpoint.pending_subroutes[0],
            )
        task.progress = replace(
            progress,
            plan=checkpoint.plan,
            state=status,
            error=error,
            remaining=None,
            report=None,
            failed_subroutes=checkpoint.failed_subroutes if terminal or status == "stopped" else None,
        )
        checkpoint.finish_report(task, task._target_session)
