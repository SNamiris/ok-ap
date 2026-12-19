"""One dispatcher for standalone actions and ordered, single-round preset groups."""

import time
from copy import deepcopy
from dataclasses import dataclass, field
from enum import StrEnum

from src.super_queue.model import PRODUCTION, Member, Plan, new_id, number


class Entry(StrEnum):
    START = "start"
    RESUME = "resume"
    WAKE = "wake"


@dataclass(frozen=True)
class Done:
    result: str = "done"
    detail: str = ""


@dataclass(frozen=True)
class QueueOutcome:
    """Final member results from this execution. Persisted cooldowns carry no result."""

    execution_id: str
    status: str
    results: tuple[tuple[str, Done], ...]
    review: str = ""
    released: bool = True


@dataclass(frozen=True)
class Defer:
    due: float
    checkpoint: dict


@dataclass(frozen=True)
class Yield:
    checkpoint: dict


@dataclass(frozen=True)
class Tail:
    """Let peers run first. The caller owns the budget for an explicit move."""

    checkpoint: dict


@dataclass
class Run:
    member_id: str
    id: str = field(default_factory=new_id)
    entry: Entry = Entry.START
    phase: str = "running"
    checkpoint: dict = field(default_factory=dict)
    due: float = 0
    attempts: int = 0
    active: float = 0
    idle: float = 0
    action_id: str = ""
    results: dict[str, Done] = field(default_factory=dict)


@dataclass
class History:
    last_slot: float = -1
    start: float | None = None
    end: float | None = None
    failures: int = 0
    blocked_until: float = 0
    result: str = ""
    detail: str = ""
    isolated: bool = False

    def eligible_at(self, member):
        base = self.start if member.from_start else self.end
        # A wall-clock correction must not create a cooldown on a row without one.
        return max(self.blocked_until, base + member.cooldown if member.cooldown and base is not None else 0)


@dataclass
class State:
    plan: Plan
    cursor: int = 0
    cycle: int = 1
    history: dict[str, History] = field(default_factory=dict)
    runs: dict[str, Run] = field(default_factory=dict)
    events: list = field(default_factory=list)
    action_token: str = ""


class Scheduler:
    def __init__(self, state: State, *, monotonic=time.monotonic, due_slots: dict[str, float] | None = None):
        self.state = state
        # Option dictionaries may still be edited in the UI while the launch is running.
        plan = state.plan = deepcopy(state.plan)
        members = (*plan.members, PRODUCTION) if plan.production else plan.members
        self.members = {m.id: m for m in members if m.enabled}
        self.loop = [m for m in self.members.values() if not m.schedule]
        self._timed = {m.id: m.schedule for m in self.members.values() if m.schedule}
        for key in self.members:
            state.history.setdefault(key, History())
        self._groups = {m.id for m in self.members.values() if m.kind == "group"}
        self._steps = {c.id: c for m in self.members.values() for c in m.children if c.enabled}
        # One Run per pending step. Only the active step is published in state.runs.
        # Siblings share a group execution ID and results, never attempts or checkpoints.
        self._pending: dict[str, dict[str, Run]] = {}
        self._owner: str | None = None
        self._owner_since = 0.0
        self._busy_since = 0.0
        # With no ordinary rows, a finite plan drains only its admitted slots. Seed those
        # slots directly so a wake neither completes before dispatch nor polls later timers.
        self._due_only = due_slots is not None
        self._held_slots: dict[str, float] = dict(due_slots or {})
        if self._due_only and (
            not self._held_slots
            or plan.repeat
            or self.loop
            or self._held_slots.keys() != self._timed.keys()
            or any(not number(slot) for slot in self._held_slots.values())
            or len(set(self._held_slots.values())) != 1
            or any(
                not rule.wake or (rule.wake_since and self._held_slots[key] <= rule.wake_since)
                for key, rule in self._timed.items()
            )
        ):
            raise ValueError("Invalid wake batch")
        self._served_timers: set[str] = set()
        self._tail_peers: dict[str, set[str]] = {}
        self._monotonic = monotonic
        self._deadlines: dict[str, float] = {}
        self._completed: set[str] = set()
        self._blocked: frozenset[str] = frozenset()
        self._frozen: frozenset[str] = frozenset()
        self._offered: set[str] = set()
        self._last_offer: str | None = None
        self._production_cycle = 0
        self._final_production = False
        self._stopped = False
        self.dirty = False
        self.next_at: float | None = None

    @property
    def ordinary_done(self):
        """A finite plan can still owe visits after admission of new work closes."""
        return not self.state.plan.repeat and all(m == PRODUCTION or m.id in self._completed for m in self.loop)

    @property
    def stopped(self):
        """A stop policy ended this run, even when all remaining rows were skipped."""
        return self._stopped

    def outcome(self, execution_id: str, review: str = "") -> QueueOutcome:
        results = tuple((key, Done(h.result, h.detail)) for key, h in self.state.history.items() if h.result)
        status = "completed"
        if review:
            status = "failed"
        elif self.stopped or not self.finished:
            status = "stopped"
        elif any(result.result == "failed" for _, result in results):
            status = "partial"
        return QueueOutcome(execution_id, status, results, review)

    @property
    def finished(self):
        """Drain the last action's due work and retries, without waiting for another cycle."""
        return self._stopped or (self.ordinary_done and not self.state.runs and not self._held_slots)

    def action(self, run: Run) -> Member:
        return self._steps[run.action_id] if run.action_id else self.members[run.member_id]

    def unfinished_runs(self):
        """Include parked group steps even while a sibling is the published run."""
        for key, run in self.state.runs.items():
            if key in self._pending:
                yield from self._pending[key].values()
            else:
                yield run

    def pending_run(self, key: str, now: float) -> Run | None:
        """Read the existing step selected for this key without claiming a new occurrence."""
        action_id = self._next_action(self.members[key], self._blocked | self._frozen, now)
        if action_id is None:
            return None
        if key in self._pending:
            return self._pending[key][action_id]
        return self.state.runs.get(key)

    def _next_action(self, member, blocked, now=None):
        if member.id in blocked:
            return None
        if member.kind != "group":
            return member.id
        if member.id not in self._pending:
            return next((s.id for s in member.children if s.enabled and s.id not in blocked and not s.depends_on), None)
        # A parked retry must not force a shorter, independent tail retry to
        # wait. A normal step or an unresolved dependency still keeps its order.
        earliest = None
        for uid, run in self._pending[member.id].items():
            if uid in blocked or not all(dep in run.results for dep in self._steps[uid].depends_on):
                continue
            if run.phase != "tail":
                if earliest is None:
                    return uid
                continue
            if now is None or run.due <= now:
                return uid
            if earliest is None or run.due < earliest.due:
                earliest = run
        return earliest.action_id if earliest else None

    def has_peer(self, run, *, kind=None):
        """Whether another independent step or ordinary row can run before a tail retry."""
        current = self.action(run)
        excluded = self._blocked | self._frozen
        if run.action_id:
            return any(
                uid != current.id
                and uid not in excluded
                and (not kind or self._steps[uid].kind == kind)
                and all(dep in run.results for dep in self._steps[uid].depends_on)
                for uid in self._pending[run.member_id]
            )
        return any(
            m != PRODUCTION
            and m.id != current.id
            and m.id not in self._completed
            and (not kind or m.kind == kind)
            and not self.state.history[m.id].isolated
            and self._next_action(m, excluded) is not None
            for m in self.loop[self.state.cursor :]
        )

    def offer_production(self, now: float) -> bool:
        """Admit one final visit for outstanding work, without opening another timer cycle."""
        if (
            self._stopped
            or self._due_only
            or self._final_production
            or not self.finished
            or PRODUCTION.id not in self.members
        ):
            return False
        history = self.state.history[PRODUCTION.id]
        if history.isolated or history.blocked_until > now:
            return False
        self._final_production = True
        history.start = now
        self.state.runs[PRODUCTION.id] = Run(PRODUCTION.id, phase="ready", due=now)
        self.dirty = True
        return True

    def offer(self, member: Member, now: float) -> bool:
        """Queue a single between-route production visit without adding a recurring row."""
        if member.kind != "replenish" or not member.enabled or member.schedule or member.cooldown or member.depends_on:
            raise ValueError("Invalid supplemental visit")
        if self._due_only or self._stopped or member.id in self.members or member.id in self._steps:
            return False
        if any(r.phase == "running" for r in self.state.runs.values()):
            return False
        if self._last_offer:
            self.state.history.pop(self._last_offer, None)
            self._last_offer = None
        self._offered.add(member.id)
        self.members[member.id] = member
        self.state.history[member.id] = History(start=now)
        self.state.runs[member.id] = Run(member.id, entry=Entry.WAKE, phase="waiting", due=now)
        self.note(member.id, now, "waiting")
        return True

    def _remember_due(self, key, since, now, *, groups_only=False):
        """Keep one occurrence delayed by input ownership, never a backlog from downtime."""
        if self.ordinary_done:
            return
        for uid, rule in self._timed.items():
            if uid == key or uid in self.state.runs or (groups_only and uid not in self._groups):
                continue
            history = self.state.history[uid]
            slot, _ = rule.window(now, self.state.plan.offset)
            if slot is not None and slot > history.last_slot and not history.isolated and not rule.is_late(since, slot):
                self._held_slots[uid] = slot

    def _release_group(self, key, now):
        if self._owner != key:
            return
        # During group backoff only independent actions could take the game.
        self._remember_due(key, self._owner_since, now, groups_only=True)
        self._owner = None

    def _eligible_at(self, member, now):
        eligible = self.state.history[member.id].eligible_at(member)
        if member.id in self._deadlines:
            remaining = self._deadlines[member.id] - self._monotonic()
            if remaining > 0:
                return max(eligible, now + remaining)
        return eligible

    def priority(self, key):
        run = self.state.runs.get(key)
        if run and run.entry == Entry.WAKE:
            return 2
        return 1 if self.members[key].schedule else 0

    def note(self, key, now, result, detail=""):
        history = self.state.history[key]
        history.result, history.detail = result, str(detail)[:300]
        self.state.events.append([now, key, result, history.detail])
        del self.state.events[:-60]
        self.dirty = True

    def _later(self, stamp):
        if stamp is not None and (self.next_at is None or stamp < self.next_at):
            self.next_at = stamp

    def _held_slot(self, member, now):
        slot = self._held_slots.get(member.id)
        # Startup (including a pause) can outlast the trigger window. Once the
        # first row starts, the rest of this batch may wait for it without expiry.
        if slot is not None and self._due_only and not self._served_timers:
            rule = member.schedule
            if rule.window(now, self.state.plan.offset)[0] != slot or rule.is_late(now, slot):
                self._held_slots.pop(member.id)
                self.note(member.id, now, "late" if now >= slot else "skipped")
                return None
        return slot

    def _occurrence(self, member, now, pending):
        """Return a fresh due slot, consuming any missed or overlapping slot exactly once."""
        key = member.id
        h = self.state.history[key]
        if self.ordinary_done:
            # The finite launch has closed admission. Drain only the slots
            # actually owed when its last ordinary row finished.
            slot = self._held_slot(member, now)
        else:
            slot, future = member.schedule.window(now, self.state.plan.offset)
            self._later(future)
        if slot is None or slot <= h.last_slot:
            self._held_slots.pop(key, None)
            return None
        if key in self.state.runs or h.isolated:
            reason = "overlap"
        elif self._held_slots.get(key) != slot and member.schedule.is_late(now, slot):
            reason = "late"
        elif pending:
            reason = "pending"
        elif now < self._eligible_at(member, now):
            reason = "cooldown"
        else:
            return slot
        h.last_slot = slot
        self._held_slots.pop(key, None)
        self.dirty = True
        if not h.isolated:
            self.note(key, now, reason)
        return None

    def select(self, now, *, production=False, blocked=frozenset(), frozen=None, above=-1, pending_orders=frozenset()):
        """Peek without acquiring work. Record skipped occurrences exactly once."""
        self.next_at = None
        if self.finished:
            return None
        state = self.state
        blocked = frozenset(blocked)
        # An explicit empty set is how the caller acknowledges a cleared protection.
        frozen = self._frozen if frozen is None else frozenset(frozen)
        # Old standalone callers can still peek at a higher priority. Neither
        # a group step nor the atomic visit it let in may be interrupted.
        if (above < 0 or self._owner) and any(r.phase == "running" for r in state.runs.values()):
            return None
        if above < 0:
            self._blocked, self._frozen = blocked, frozen
        excluded = blocked | frozen
        if above < 0 and self._owner and not self._next_action(self.members[self._owner], excluded):
            self._release_group(self._owner, now)
        ready = []
        tails = []
        repeated = []
        for order, member in enumerate(self.members.values()):
            key = member.id
            if key in self._completed or (key in self._groups and (above >= 0 or self._owner not in (None, key))):
                continue
            action_id = self._next_action(member, excluded, now)
            h = state.history[key]
            run = state.runs.get(key)
            if action_id and key in self._pending:
                run = self._pending[key][action_id]
            priority = 2 if run and run.entry == Entry.WAKE else int(bool(member.schedule))
            pending = key in pending_orders or (member.kind == "order" and key in blocked)
            if (
                member.schedule
                and (slot := self._occurrence(member, now, pending)) is not None
                and action_id is not None
                and above < 1
            ):
                # Two slow timers can make each other due forever. Give each
                # one turn before the next ordinary action, then prefer progress
                # on that action whenever it is ready. Existing wakes keep priority.
                if key in self._served_timers:
                    repeated.append((slot, order, key))
                else:
                    ready.append((-1, 1, slot, order, key))
            if action_id is None or h.isolated or priority <= above:
                continue
            if run:
                if run.phase == "running":
                    continue
                if run.due > now:
                    self._later(run.due)
                elif key in self._tail_peers and not priority:
                    tails.append(key)
                else:
                    rank = -1 if key == self._owner else (2 if run.phase == "tail" else 0)
                    ready.append((-priority, rank, run.due, order, key))
        if ready:
            return min(ready)[-1]
        if above >= 0:
            return None
        timer = min(repeated)[-1] if repeated else None
        if self._owner or self.ordinary_done:
            return timer
        first_tail = next((key for key in self._tail_peers if key in tails), None)
        for index in range(len(self.loop)):
            member = self.loop[(state.cursor + index) % len(self.loop)]
            key = member.id
            h = state.history[key]
            if (
                key in self._completed
                or h.isolated
                or key in state.runs
                or not self._next_action(member, excluded)
                # A supplemental visit cannot start a new cycle while peers cool down.
                or (member == PRODUCTION and (not production or self._production_cycle == state.cycle))
            ):
                continue
            if key in pending_orders:
                if not state.plan.repeat:
                    self._completed.add(key)
                    self.note(key, now, "pending")
                    if self.ordinary_done:
                        return None
                continue
            if (when := self._eligible_at(member, now)) > now:
                self._later(when)
                if h.result != "cooldown" and (member.cooldown or member.min_cycle_ms) and when > h.blocked_until:
                    self.note(key, now, "cooldown")
                continue
            if first_tail and key not in self._tail_peers[first_tail]:
                return first_tail
            return key
        return first_tail or timer

    def acquire(self, key, now, *, frozen=None, blocked=None) -> Run:
        state = self.state
        if any(r.phase == "running" for r in state.runs.values()):
            raise RuntimeError("Game already in use")
        member = self.members[key]
        h = state.history[key]
        excluded = (self._blocked if blocked is None else frozenset(blocked)) | (
            self._frozen if frozen is None else frozenset(frozen)
        )
        action_id = self._next_action(member, excluded, now)
        if (
            self.finished
            or key in self._completed
            or not action_id
            or h.isolated
            or (
                self._owner not in (None, key)
                and (key in self._groups or (not member.schedule and key not in state.runs))
            )
        ):
            raise RuntimeError("Execution is blocked")
        if key in state.runs:
            run = self._pending[key][action_id] if key in self._pending else state.runs[key]
            if run.due > now:
                raise RuntimeError("Execution not ready")
        else:
            if self._eligible_at(member, now) > now:
                raise RuntimeError("Member cooling down")
            if member.schedule:
                slot = (
                    self._held_slot(member, now)
                    if self.ordinary_done
                    else member.schedule.window(now, state.plan.offset)[0]
                )
                if slot is None or slot <= h.last_slot:
                    raise RuntimeError("Occurrence already consumed")
                h.last_slot = slot
                self._held_slots.pop(key, None)
                if self.loop == [PRODUCTION] and self._production_cycle == state.cycle:
                    # Only scheduled members can open another turn in a timer-only plan.
                    state.cycle += 1
            else:
                index = self.loop.index(member)
                if member != PRODUCTION and index < state.cursor:
                    state.cycle += 1
                state.cursor = index + 1
                if member == PRODUCTION:
                    self._production_cycle = state.cycle
            h.start = now
            if member.kind == "group":
                execution_id = new_id()
                results = {}
                self._pending[key] = {
                    step.id: Run(key, id=execution_id, phase="ready", action_id=step.id, results=results)
                    for step in member.children
                    if step.enabled
                }
                run = self._pending[key][action_id]
                if member.min_cycle_ms:
                    self._deadlines[key] = self._monotonic() + member.min_cycle_ms / 1000
            else:
                run = Run(key)
        if key in self._groups and self._owner is None:
            self._owner, self._owner_since = key, now
        if member.schedule:
            self._served_timers.add(key)
        elif key not in self._offered:
            self._served_timers.clear()
        self._busy_since = now
        self._tail_peers.pop(key, None)
        for peers in self._tail_peers.values():
            peers.discard(key)
        run.phase = "running"
        state.runs[key] = run
        self.note(key, now, run.entry.value)
        return run

    def _consume_overlap(self, key, now):
        if self._due_only:
            # A later timestamp belongs to a separate batch, even on a slow retry.
            return
        # A non-cooperative task may have crossed one or many occurrences
        # without a call to select(). They all overlapped this execution.
        if schedule := self.members[key].schedule:
            slot, _ = schedule.window(now, self.state.plan.offset)
            h = self.state.history[key]
            if slot is not None and slot > h.last_slot:
                h.last_slot = slot
                self.note(key, now, "overlap")

    def close_blocked_batch(self, now):
        """End a wake that cannot make progress, without holding the executor for a player."""
        if not self._due_only or self.next_at is not None:
            raise RuntimeError("Not a blocked wake batch")
        for key, slot in self._held_slots.items():
            history = self.state.history[key]
            history.last_slot = max(history.last_slot, slot)
            frozen = self._next_action(self.members[key], self._frozen) is None
            self.note(key, now, "frozen" if frozen else "pending")
        self._held_slots.clear()
        self._stopped = True

    def _require_running(self, run):
        if self.state.runs.get(run.member_id) is not run or run.phase != "running":
            raise RuntimeError("Stale execution")

    def freeze(self, run: Run, now):
        """Release input without completing the protected action or spending a retry."""
        self._require_running(run)
        self._remember_due(run.member_id, self._busy_since, now)
        run.phase = "frozen"
        run.entry = Entry.RESUME
        self._frozen = self._frozen | {self.action(run).id}
        if not self._next_action(self.members[run.member_id], self._blocked | self._frozen):
            self._release_group(run.member_id, now)
        self.note(run.member_id, now, "frozen")

    def _tail(self, run, now):
        key = run.member_id
        run.phase = "tail"
        run.entry = Entry.RESUME
        if run.action_id:
            steps = self._pending[key]
            steps[run.action_id] = steps.pop(run.action_id)
        else:
            # Only the rows still ahead of the next wrap belong to this round.
            self._tail_peers[key] = {
                row.id for row in self.loop[self.state.cursor :] if row.id != key and row != PRODUCTION
            }
            self._release_group(key, now)

    def _complete_step(self, run, result, now):
        key = run.member_id
        steps = self._pending[key]
        run.results[run.action_id] = result
        del steps[run.action_id]
        abort = result.result == "failed" and self.action(run).on_failure in ("end_group", "stop")
        # The original sequence is topological even after individual tail moves.
        for step in self.members[key].children:
            if step.id in steps and (
                abort or any(dep in run.results and run.results[dep].result != "done" for dep in step.depends_on)
            ):
                run.results[step.id] = Done("skipped", "group ended" if abort else "dependency")
                del steps[step.id]
        if steps:
            self.state.runs[key] = next(iter(steps.values()))
            self.note(key, now, "step", result.detail)
            return None
        del self._pending[key]
        if self.members[key].is_production_cycle:
            # A one-step production preset reports the terminal's actual result,
            # including pending reviews and shortages.
            return result
        failure = next((r for r in run.results.values() if r.result == "failed"), None)
        if failure:
            return failure
        return Done() if any(r.result == "done" for r in run.results.values()) else Done("skipped")

    def apply(self, run: Run, result: Done | Defer | Yield | Tail, now):
        self._require_running(run)
        key = run.member_id
        self._remember_due(key, self._busy_since, now)
        state = self.state
        h = state.history[key]
        if isinstance(result, Done):
            if result.result == "failed" and self.action(run).on_failure == "stop":
                self._stopped = True
            if run.action_id:
                result = self._complete_step(run, result, now)
                if result is None:
                    return
            self._release_group(key, now)
            self._consume_overlap(key, now)
            del state.runs[key]
            h.end = now
            if result.result == "failed":
                h.failures += 1
                h.blocked_until = now + (state.plan.isolate_seconds if h.failures >= state.plan.failure_limit else 30)
                if self.members[key].on_failure == "stop":
                    self._stopped = True
            if result.result == "done":
                h.failures = 0
                h.blocked_until = 0
            self.note(key, now, result.result, result.detail)
            if key in self._offered:
                del self.members[key]
                self._offered.remove(key)
                if self._last_offer:
                    self.state.history.pop(self._last_offer, None)
                self._last_offer = key
            elif not state.plan.repeat and not self.members[key].schedule and key != PRODUCTION.id:
                self._completed.add(key)
            return
        if not isinstance(result, (Defer, Yield, Tail)) or not isinstance(result.checkpoint, dict):
            raise ValueError("Invalid execution result")
        if isinstance(result, Defer):
            if not number(result.due) or result.due <= now or result.due > 253402214400:
                raise ValueError("A promise must have a future deadline")
            run.entry = Entry.WAKE
            run.phase = "waiting"
            run.due = result.due
            self._release_group(key, now)
        elif isinstance(result, Tail):
            run.due = now
            self._tail(run, now)
        else:
            run.entry = Entry.RESUME
            run.phase = "yielded"
            run.due = now
        run.checkpoint = result.checkpoint
        self.note(key, now, run.phase)

    def fail(self, run, now, error, *, permanent=False, retry=True, recover_while_open=False):
        self._require_running(run)
        key = run.member_id
        member = self.action(run)
        recover = recover_while_open and member.kind == "route" and member.options.get("recover_while_open") is True
        if retry and not permanent and (recover or run.attempts < member.retries):
            self._remember_due(key, self._busy_since, now)
            if recover:
                delay = min(30, 2 ** min(5, run.attempts))
            elif member.retry_interval is not None:
                delay = member.retry_interval
            else:
                delay = min(300, 5 * 6**run.attempts)
            run.due = now + delay
            run.attempts += 1
            run.phase = "retry"
            run.idle = 0
            if member.on_failure == "tail" and self.has_peer(run):
                self._tail(run, now)
            self.note(key, now, run.phase, error)
            return
        self.apply(run, Done("failed", str(error)), now)
        if not run.action_id:
            self.state.history[key].isolated = permanent
