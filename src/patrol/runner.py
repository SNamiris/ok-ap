"""One pass per queue slot, with a bounded budget for each flight."""

from collections import deque
from dataclasses import replace

from ok.task.exceptions import FinishedException, TaskDisabledException

from src.core.base_mixin.map_mixin import MapLockedError, WaypointLockedError
from src.patrol.progress import Progress
from src.patrol.scheduler import PatrolCheckpoint
from src.route.navigation import RouteInputReleaseError
from src.route.recovery import RouteRetriesExhausted
from src.route.task import BaseRouteTask

DEFER_AFTER = 3
MAX_RETRIES = 5
MAX_ATTEMPTS = 1 + MAX_RETRIES
_DEFER_IMMEDIATELY = (MapLockedError, WaypointLockedError, RouteRetriesExhausted)


class PatrolRunner:
    def __init__(self, task):
        self.task = task
        self.restore_hud = False

    def ensure_main(self, esc, time_out, after_sleep):
        """Framework startup happens before run() and has no queue slot yet."""
        task = self.task
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                return BaseRouteTask.ensure_main(task, esc, time_out, after_sleep)
            except (TaskDisabledException, FinishedException):
                raise
            except Exception as exc:
                if not task._window_open() or task.paused:
                    raise
                if attempt < MAX_ATTEMPTS or isinstance(exc, RouteInputReleaseError):
                    task._wait_to_retry(exc, attempt)
                if attempt == MAX_ATTEMPTS:
                    raise

    def run(self, queue):
        task = self.task
        packages = deque((i, key, PatrolCheckpoint()) for i, key in enumerate(queue, 1))
        failures = []
        while packages:
            position, key, checkpoint = packages.popleft()
            task._checkpoint = checkpoint
            task.running_route_key = key
            task.progress = None
            try:
                # The first trusted load determines the round length. Appended indices
                # wait until the next visit, even when every subroute was deferred.
                remaining = None
                while remaining != 0:
                    plan = checkpoint.plan
                    deferred = self._attempt(key, position, len(queue), bool(packages))
                    pending = checkpoint.pending_subroutes
                    if remaining is None or checkpoint.plan is not plan:
                        remaining = len(pending)
                    remaining -= 1
                    index = pending.popleft()
                    if deferred:
                        pending.append(index)
                if checkpoint.pending_subroutes:
                    packages.append((position, key, checkpoint))
                elif checkpoint.plan is None or checkpoint.custom:
                    if error := checkpoint.subroutes[0].error:
                        failures.append(f"{position} · {key} · {error}")
                else:
                    failures.extend(
                        f"{position} · {checkpoint.plan.name} · #{number} · {error}"
                        for number, error in checkpoint.failed_subroutes
                    )
            except (TaskDisabledException, FinishedException) as exc:
                self._report("stopped", str(exc))
                raise
            finally:
                task.running_route_key = None
        if failures:
            task.info_set(task.tr("失败"), "\n".join(failures))
            task.logger.warning("Patrol queue finished with failures: " + " | ".join(failures))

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
                if self.restore_hud:
                    BaseRouteTask.ensure_main(task, time_out=30)
                    self.restore_hud = False
                task._run_entry(key, position, total)
            except (TaskDisabledException, FinishedException):
                raise
            except Exception as exc:
                if plan is not None and checkpoint.plan is not plan:
                    streak = backoff = 0
                release = isinstance(exc, RouteInputReleaseError)
                if release:
                    # This also propagates a stop or handoff masked by key-up failure.
                    task._wait_to_retry(exc, backoff + 1)
                if not task._window_open() or task.paused:
                    self._report("stopped", str(exc))
                    raise
                self.restore_hud = True
                pending = checkpoint.pending_subroutes
                state = checkpoint.subroutes[pending[0]]
                streak += 1
                state.failures += 1
                state.error = str(exc) or type(exc).__name__
                state.finished = state.failures >= MAX_ATTEMPTS
                task.logger.exception(
                    f"Patrol {position}/{total} #{pending[0] + 1} attempt {state.failures}/{MAX_ATTEMPTS}: {exc}"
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
