"""Submit a new batch once and check the immediate response to that input."""

from itertools import chain

from ok import CannotFindException, WaitFailedException
from ok.task.exceptions import CaptureBusyException, CaptureException

from src.data.page import PageNotFoundError
from src.home.reading import HomeReadError

# Once input may have landed, a missing frame is not evidence of a failed
# start. Both panels must keep the receipt and re-establish a known screen.
# Cancellation, session changes and persistence failures must still propagate.
POST_START_ERRORS = (
    HomeReadError,
    PageNotFoundError,
    WaitFailedException,
    TimeoutError,
    CannotFindException,
    CaptureBusyException,
    CaptureException,
)


def verify_home_session(task):
    """Recheck the queue owner's live session immediately before a consequential input."""
    verify = getattr(task, "verify_home_session", None)
    if verify is None and (context := getattr(task, "queue_context", None)) is not None:
        verify = getattr(context.host, "verify_home_session", None)
    if verify is not None:
        verify()


def _frames(task):
    # Start the clock only when we need a fresh frame. The terminal shares this
    # deadline between the first readable queue and its confirmation.
    yield from task.loop(8, raise_if_time_out=False)


class BatchStart:
    """One preview, one pending record, and a bounded opportunity to retry a lost click."""

    def __init__(self, task):
        self.task = task
        self.slot: int | None = None
        self.sent = False
        self.frames = _frames(task)
        self._retry_at = 0.0
        self._previous_idle = False
        self._changed = False

    def _click(self):
        verify_home_session(self.task)
        self.sent = True
        self.task.click(0.820, 0.839)
        self._retry_at = self.task.active_time() + 2
        self._previous_idle = False

    def submit(self, frame, quantity, *, first_free, same_preview, before_start):
        """The caller has verified the preview on frame. Never reuse it on a later read."""
        if self.slot is not None:
            raise HomeReadError("This batch already has a reserved slot")
        last_error = None
        for attempt, current in enumerate(chain((frame,), self.frames)):
            if current is None:
                continue
            if attempt and not same_preview(current):
                # A failed read belongs to the previous preview. A subsequent
                # quantity or material change is now the reason we cannot start.
                last_error = None
                continue
            try:
                index = first_free(current)
            except HomeReadError as exc:
                last_error = exc
                continue
            if index is None:
                return None
            self.slot = index
            self._same_preview = same_preview
            if before_start is not None:
                before_start(quantity)
            self._click()
            return index
        if last_error is not None:
            raise last_error
        raise HomeReadError("Could not verify the same production quantity with a free slot")

    def stop_retry(self):
        """Evidence of a changed queue or building disarms all further input."""
        self._changed = True

    def reset_observation(self):
        self._previous_idle = False

    def confirm(self, frame, expected: int, *, occupied: bool, total=None):
        """The caller checks the free count and reads the reserved row on consecutive frames."""
        if occupied:
            self.stop_retry()
            return total == expected
        if self._changed or not self.sent:
            return False
        # Throttle clicks only. A transient change invalidates the original
        # preview even if the recipe is back on screen by the next retry.
        try:
            unchanged = self._same_preview(frame)
        except HomeReadError:
            unchanged = False
        if not unchanged:
            self.stop_retry()
        elif not self._previous_idle:
            self._previous_idle = True
        elif self.task.active_time() >= self._retry_at:
            self._click()
        return False
