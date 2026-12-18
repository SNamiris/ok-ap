"""Start a production batch once, and reconcile the same slot on fresh frames."""

from itertools import chain

from src.home.reading import HomeReadError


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
        self.sent = True
        self.task.click(0.820, 0.839)
        self._retry_at = self.task.active_time() + 2
        self._previous_idle = False

    def submit(self, frame, quantity, *, first_free, same_preview, before_start):
        """The caller has verified the preview on frame. Never reuse it on a later read."""
        if self.slot is not None:
            raise HomeReadError("This batch already has a reserved slot")
        for attempt, current in enumerate(chain((frame,), self.frames)):
            if current is None or (attempt and not same_preview(current)):
                continue
            try:
                index = first_free(current)
            except HomeReadError:
                continue
            if index is None:
                return None
            self.slot = index
            self._first_free = first_free
            self._same_preview = same_preview
            if before_start is not None:
                before_start(quantity)
            self._click()
            return index
        raise HomeReadError("Could not verify the same production quantity with a free slot")

    def stop_retry(self):
        """Evidence of a changed queue or building disarms all further input."""
        self._changed = True

    def reset_observation(self):
        self._previous_idle = False

    def confirm(self, frame, expected, *, occupied, total=None, verified_idle=False):
        """Only the original idle row can confirm this batch. MAX has no exact preview."""
        if occupied:
            self.stop_retry()
            return expected is None or total == expected
        # MAX deliberately skips quantity OCR, so there is no safe retry proof.
        if expected is None or self._changed or not self.sent:
            return False
        # A missing progress number alone does not prove the slot is still free.
        # The legacy reader distinguishes an unreadable occupied row from IDLE.
        if not verified_idle:
            try:
                verified_idle = self._first_free(frame) == self.slot
            except HomeReadError:
                verified_idle = False
            if not verified_idle:
                self.stop_retry()
                return False
        if not self._previous_idle:
            self._previous_idle = True
            return False
        if self.task.active_time() < self._retry_at:
            return False
        try:
            unchanged = self._same_preview(frame)
        except HomeReadError:
            unchanged = False
        if unchanged:
            self._click()
        else:
            self.stop_retry()
        return False
