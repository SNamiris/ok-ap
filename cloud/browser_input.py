"""Deliver game input on the Playwright loop, independently of WebRTC frame reads."""

import asyncio
import time
from contextlib import suppress
from dataclasses import dataclass


@dataclass
class Press:
    fields: dict
    stamp: float
    owner: int
    point: tuple
    expires: float | None
    timer: asyncio.TimerHandle | None = None
    releasing: bool = False
    release_task: asyncio.Task | None = None


class BrowserInput:
    def __init__(self, page, cdp):
        self.page = page
        self.cdp = cdp
        self.lock = asyncio.Lock()
        self.held = {}
        self.closed = False

    def _forget(self, control, press):
        if self.held.get(control) is press:
            del self.held[control]
        if press.timer:
            press.timer.cancel()

    def _schedule(self, control, press, when):
        if press.timer:
            press.timer.cancel()
        if self.closed or when is None:
            return

        async def when_due():
            if self.held.get(control) is press and press.timer is timer:
                with suppress(Exception):  # A refused or ambiguous up gets a new retry.
                    await self._release(control, press)

        loop = asyncio.get_running_loop()
        timer = press.timer = loop.call_later(max(0.0, when - time.monotonic()), lambda: loop.create_task(when_due()))

    async def _receipt(self, action, control, token):
        return await self.page.evaluate("args => window.__okApReceived?.(...args)", [action, control, token])

    async def _release(self, control, press):
        # Expiry runs even while a down/receipt holds the ordinary input lock.
        if press.release_task is None:
            press.releasing = True
            press.release_task = asyncio.create_task(asyncio.wait_for(self._dispatch_up(control, press), 2))
        return await asyncio.shield(press.release_task)

    async def _dispatch_up(self, control, press):
        try:
            state = await self.page.evaluate(
                "args => window.__okApReleaseState?.(...args)", [control, press.stamp, press.owner, *press.point]
            )
            if state in ("replaced", "unpressed"):
                self._forget(control, press)
                return True
            if not state:
                return False
            fields = {**press.fields, "timestamp": state["token"], "modifiers": state["modifiers"]}
            if control.startswith("key:"):
                fields.pop("autoRepeat", None)
                fields["type"] = "keyUp"
                method = "Input.dispatchKeyEvent"
            else:
                fields.update(type="mouseReleased", x=state["x"], y=state["y"], buttons=state["buttons"])
                method = "Input.dispatchMouseEvent"
            await self.cdp.send(method, fields)
            if not await self._receipt("up", control, state["token"]):
                return False
            self._forget(control, press)
            return True
        finally:
            press.release_task = None
            if self.held.get(control) is press:
                self._schedule(control, press, time.monotonic() + 0.15)

    async def send(self, op, fields, deadline, *, cancelled=None):
        key = op == "key"
        kind = fields["type"]
        control = "key:" + fields["code"] if key else "mouse:" + fields.get("button", "")
        if kind in ("keyUp", "mouseReleased"):
            press = self.held.get(control)
            return press is None or await self._release(control, press)
        action = {"keyDown": "down", "mousePressed": "down", "mouseMoved": "move", "mouseWheel": "wheel"}.get(kind)
        keep = fields.pop("keepHeld", False)
        if not action or (keep and not (key and action == "down" and deadline is not None)):
            return False
        point = (0, 0) if key else (fields["x"], fields["y"])
        if not (0 <= point[0] < 1920 and 0 <= point[1] < 1080):
            return False
        if action in ("move", "wheel"):
            control = "mouse"
        async with self.lock:
            while not self.closed:
                if cancelled is not None and cancelled():
                    return False
                until_ms = None if deadline is None else (time.time() + (deadline - time.monotonic())) * 1000
                grant = await self.page.evaluate(
                    "args => window.__okApArm?.(...args)", [action, control, *point, until_ms]
                )
                if not grant or self.closed or (cancelled is not None and cancelled()):
                    return False
                stamp, token = grant["stamp"], grant["token"]
                for old, press in list(self.held.items()):
                    if press.stamp != stamp:
                        self._forget(old, press)
                previous = self.held.get(control)
                now = time.monotonic()
                if deadline is not None and deadline <= now:
                    return None
                if previous and (
                    previous.releasing
                    or grant.get("held") != previous.owner
                    or (previous.expires is not None and previous.expires <= now)
                ):
                    if not await self._release(control, previous):
                        return False
                    continue
                if previous and keep:
                    previous.expires = deadline
                    self._schedule(control, previous, deadline)
                    return True
                fields.update(timestamp=token, modifiers=grant["modifiers"])
                if not key:
                    fields.update(x=grant["x"], y=grant["y"], buttons=grant["buttons"])
                method = "Input.dispatchKeyEvent" if key else "Input.dispatchMouseEvent"
                if action != "down":
                    await self.cdp.send(method, fields)
                    if not await self._receipt(action, control, token):
                        return False
                    if action == "move":
                        for name, button in self.held.items():
                            if name.startswith("mouse:") and not button.releasing:
                                button.point = point
                    return True

                if key:
                    fields["autoRepeat"] = previous is not None
                return await self._down(method, control, fields, stamp, point, deadline, previous)
            return False

    async def _down(self, method, control, fields, stamp, point, deadline, previous):
        token = fields["timestamp"]
        press = previous or Press(fields, stamp, token, point, deadline)
        self.held[control] = press
        # A repeat must not extend the previous lease until it is confirmed.
        if previous is None or (deadline is not None and (press.expires is None or deadline < press.expires)):
            press.expires = deadline
            self._schedule(control, press, deadline)
        receipt = None
        try:
            await self.cdp.send(method, fields)
            receipt = await self._receipt("down", control, token)
            if (
                press.releasing
                or self.held.get(control) is not press
                or (press.expires is not None and time.monotonic() >= press.expires)
            ):
                return None if deadline is not None else False
            if receipt is True and previous:
                press.expires = deadline
                self._schedule(control, press, deadline)
            return receipt is True
        finally:
            ambiguous = receipt is None or (receipt is False and previous is None)
            if ambiguous and self.held.get(control) is press and not press.releasing:
                press.releasing = True
                self._schedule(control, press, time.monotonic())

    async def release_all(self, *, closing=False):
        self.closed |= closing
        results = await asyncio.gather(
            *(self._release(k, p) for k, p in list(self.held.items())), return_exceptions=True
        )
        if not closing:
            for result in results:
                if isinstance(result, Exception):
                    raise result
        return not self.held
