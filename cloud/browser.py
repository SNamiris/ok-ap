"""ok-script's WebRTC capture for the official cloud game's dedicated browser."""

import asyncio
import json
import threading
import time
from concurrent.futures import CancelledError
from contextlib import suppress
from pathlib import Path
from secrets import token_hex

import cv2
import psutil
import win32gui
import win32process
from ok import og
from ok.device.capture_methods.browser import FAKE_POINTER_LOCK_JS, FRAME_SOURCE_TIMEOUT, BrowserCaptureMethod
from ok.device.capture_methods.browser_webrtc import TAP_JS, WebRtcFrameReceiver
from ok.util.logger import get_std_logger
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright

from cloud.browser_input import BrowserInput

logger = get_std_logger(__name__)

HERE = Path(__file__).resolve().parent
PROFILE = HERE.parent / "cache/playwright"
ORIGIN = "https://azurpromilia.manjuu.com"
LOBBY = ORIGIN + "/cloudgame"
SIZE = (1920, 1080)
GUARD = (HERE / "input_guard.js").read_text(encoding="utf-8")
RELAY = (HERE / "frame_relay.html").read_text(encoding="utf-8")

# The pinned ok-script tap has no selector argument. Bind its input before its
# reader or socket is constructed, retaining its binary format and frame reader.
PICK = "const current = pick();"
if TAP_JS.count(PICK) != 1:
    raise RuntimeError("Unsupported ok-script WebRTC track selector")
GAME_TAP = (
    """async relay => {
  const s = window.__okApSurface?.();
  if (!s) return 'no-video';
  const el = s.el, wsUrl = relay + '/' + s.stamp;
  const old = window.__okWebRtcTap;
  const video = el.tagName === 'VIDEO' ? el : null;
  let source;
  if (video) source = video.srcObject?.getVideoTracks?.().find(t => t.readyState === 'live');
  else if (old?.element === el && old.wsUrl === wsUrl && !old.ended)
    source = old.source;
  else source = el.captureStream().getVideoTracks()[0];
  const chosen = source ? {source, video, element:el} : null;
  // Adapt only the upstream tap's transport. The page keeps its native WebSocket.
  class WebSocket {
    static OPEN = 1;
    readyState = 0;
    constructor(url) {
      const frame = this.frame = document.createElement('iframe');
      frame.hidden = true;
      frame.sandbox = 'allow-scripts allow-same-origin';
      const {port1,port2} = new MessageChannel();
      this.port = port1;
      port1.onmessage = ({data}) => {
        if (data === 'open') { this.readyState = 1; this.onopen?.(); }
        if (data === 'request') {
          // The upstream handler clones tap.latest synchronously, before its first await.
          // A newer frame may already be available when Python receives this reply.
          this.frameStamp = window.__okWebRtcTap?.latest?.timestamp;
          this.onmessage?.();
        }
        if (data === 'error') this.onerror?.();
        if (data === 'close') this.close();
      };
      frame.onload = () => frame.contentWindow?.postMessage(null,new URL(url).origin,[port2]);
      frame.src = url;
      document.documentElement.append(frame);
    }
    send(buffer) { this.port.postMessage(buffer,[buffer]); }
    close() { this.readyState = 3; this.port.postMessage('close'); this.port.close(); this.frame.remove(); this.onclose?.(); }
  }
  const result = await ("""
    + TAP_JS.replace(PICK, "const current = chosen;")
    + """)({wsUrl});
  if (!video && source && source !== old?.source) {
    if (result === 'ok') {
      const tap = window.__okWebRtcTap, close = tap.close;
      tap.close = () => { close(); source.stop(); };
    } else source.stop();
  }
  return result;
}"""
)

# ok-script can serve tap.latest repeatedly while a track is stalled. Sample the
# decoded frames in-page even while the route is busy or waiting to retry capture.
STREAM_STATE = """(() => {
  let tap, last, sampled, timer, updated = -Infinity, generation = 0;
  function sample() {
    const current = window.__okWebRtcTap;
    if (current !== tap) {
      tap = current; last = null; updated = -Infinity; generation++;
    }
    const frame = tap && !tap.ended && tap.latest;
    if (!frame) updated = -Infinity;
    else if (last && last !== frame) updated = sampled;
    last = frame;
    sampled = performance.now();
  }
  Object.defineProperty(window, '__okApStream', {value:() => {
    const s = window.__okApSurface?.();
    if (!s) return null;
    if (!timer) timer = setInterval(sample, 100);
    sample();
    const valid = last && tap.element === s.el && (s.el.tagName === 'CANVAS'
      ? tap.source.canvas === s.el : s.el.srcObject?.getVideoTracks?.().includes(tap.source));
    const age = valid ? sampled - updated : Infinity;
    return [s.stamp, generation, s.x, s.y, s.width, s.height,
            tap?.ws?.frameStamp ?? null, Number.isFinite(age) ? age : null];
  }});
})()"""


class BrowserSession(BrowserCaptureMethod):
    exit_event: threading.Event

    def __init__(self, profile, executable=None):
        self.profile = Path(profile).resolve()
        self.browser_executable = Path(executable).resolve() if executable else None
        self.playwright = None
        self.inputs = None
        self._screencasting = False
        self._stream_frames = threading.local()
        self._close_lock = threading.Lock()
        self._closer = None
        self._submission_lock = threading.RLock()
        self._pending = set()
        self._loop_ready = threading.Event()
        super().__init__({"capture": "webrtc", "resolution": SIZE}, threading.Event())

    def _start_loop(self):
        self.loop.call_soon(self._loop_ready.set)
        super()._start_loop()

    def _run(self, coro, timeout=12, *, closing=False):
        started = abandoned = False

        async def invoke():
            nonlocal started
            with self._submission_lock:
                if abandoned or (self.exit_event.is_set() and not closing):
                    raise ConnectionError("云游戏浏览器已关闭")
                started = True
            return await coro

        with self._submission_lock:
            if not self.loop.is_running() or (self.exit_event.is_set() and not closing):
                coro.close()
                raise ConnectionError("云游戏浏览器已关闭")
            future = asyncio.run_coroutine_threadsafe(invoke(), self.loop)
            self._pending.add(future)
        try:
            return future.result(timeout=timeout)
        except CancelledError as exc:
            if self.exit_event.is_set():
                raise ConnectionError("云游戏浏览器已关闭") from exc
            raise
        except TimeoutError:
            with self._submission_lock:
                abandoned = True
                future.cancel()
            raise
        finally:
            with self._submission_lock:
                abandoned = True
                if not started:
                    coro.close()
                self._pending.discard(future)

    def run_in_loop(self, coro):
        # The upstream close method also submits browser disposal to this loop.
        try:
            return self._run(coro, closing=threading.current_thread() is self._closer)
        except Exception as exc:
            logger.warning("Cloud browser operation failed: %s", exc)

    def _run_quietly(self, coro):
        try:
            return self._run(coro, FRAME_SOURCE_TIMEOUT)
        except Exception as exc:
            logger.debug("Cloud frame unavailable: %s", exc)
            return None

    def start_browser(self):
        if not self._loop_ready.wait(5):
            raise TimeoutError("云游戏浏览器线程未就绪")
        if self.browser_executable is not None and not self.browser_executable.is_file():
            message = "浏览器路径不存在：{path}"
            if og.app is not None:
                message = og.app.tr(message)
            raise FileNotFoundError(message.format(path=self.browser_executable))
        self._run(self._start_browser_async(), timeout=45)

    async def _launch_browser_async(self):
        self.playwright = await async_playwright().start()
        # The upstream launcher brings its page to the foreground to find its HWND.
        # Use a private Playwright pipe, create our first window minimized and
        # find it by the dedicated browser process, independently of its page title.
        args = [
            "--remote-debugging-pipe",
            f"--user-data-dir={self.profile}",
            # Keep Playwright's pipe attached when ok-ap runs as administrator
            # or Windows applies a compatibility layer.
            "--enable-automation",
            "--no-startup-window",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-sync",
            "--disable-background-networking",
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
            "--disable-features=CalculateNativeWinOcclusion",
            "--force-device-scale-factor=1",
            "--window-size=1920,1080",
        ]
        # An explicit Edge path still needs to keep the same process and Playwright pipe.
        if self.browser_executable is None or self.browser_executable.name.lower() == "msedge.exe":
            args.append("--edge-skip-compat-layer-relaunch")
        self.browser = await self.playwright.chromium.launch_persistent_context(
            str(self.profile),
            channel=None if self.browser_executable else "msedge",
            executable_path=str(self.browser_executable) if self.browser_executable else None,
            headless=False,
            ignore_default_args=True,
            viewport={"width": SIZE[0], "height": SIZE[1]},
            device_scale_factor=1,
            args=args,
        )
        await self.browser.add_init_script(script=f"({FAKE_POINTER_LOCK_JS})();\n{GUARD};\n{STREAM_STATE}")
        browser = self.browser.browser
        if browser is None:
            raise ConnectionError("无法连接云游戏浏览器")
        browser_cdp = await browser.new_browser_cdp_session()
        info = await browser_cdp.send("SystemInfo.getProcessInfo")
        pid = next(p["id"] for p in info["processInfo"] if p["type"] == "browser")
        self.exe_full_path = psutil.Process(pid).exe()
        async with self.browser.expect_page() as new_page:
            target = await browser_cdp.send(
                "Target.createTarget",
                {"url": "about:blank", "newWindow": True, "background": True, "windowState": "minimized"},
            )
            # Edge may report the first target as minimized while its native
            # window is still active. Have Edge release focus itself. Calling
            # ShowWindow from this process can leave a minimized HWND active.
            window = await browser_cdp.send("Browser.getWindowForTarget", {"targetId": target["targetId"]})
            await browser_cdp.send(
                "Browser.setWindowBounds", {"windowId": window["windowId"], "bounds": {"windowState": "minimized"}}
            )
        self.page = page = await new_page.value
        await browser_cdp.detach()
        self.hwnd = await self._window_for(pid)
        cdp = await self.browser.new_cdp_session(page)
        await cdp.send("Emulation.setFocusEmulationEnabled", {"enabled": True})

        async def acknowledge(frame):
            with suppress(PlaywrightError):
                await cdp.send("Page.screencastFrameAck", {"sessionId": frame["sessionId"]})

        async def stop_on_navigation(frame):
            if frame == page.main_frame and self._screencasting:
                self._screencasting = False
                with suppress(PlaywrightError):
                    await cdp.send("Page.stopScreencast")

        cdp.on("Page.screencastFrame", acknowledge)
        page.on("framenavigated", stop_on_navigation)
        self.inputs = BrowserInput(page, cdp)
        self._webrtc = WebRtcFrameReceiver()
        # A private worker origin owns the binary socket. Playwright only
        # serves its document to the verified game page, in this tab.
        self._relay = f"https://{token_hex(16)}.invalid"
        await page.route(self._relay + "/*", self._serve_relay)
        await self._open_lobby(page)

    async def _close_async(self):
        # ok-script 3.0.27 uses CDP directly. Our Playwright driver must stop on
        # the browser loop after its context closes, including failed launches.
        try:
            await super()._close_async()
        finally:
            driver, self.playwright = self.playwright, None
            if driver is not None:
                await driver.stop()

    async def _serve_relay(self, route):
        request = route.request
        page, receiver, inputs = self.page, self._webrtc, self.inputs
        if (
            page is not None
            and receiver is not None
            and inputs is not None
            and request.is_navigation_request()
            and request.frame.parent_frame == page.main_frame
        ):
            stamp = await page.evaluate("() => window.__okApSurface?.()?.stamp")
            if stamp is not None and request.url == f"{self._relay}/{stamp}":
                url = receiver.url
                if self._relay not in self._loopback_origins:
                    try:
                        await inputs.cdp.send(
                            "Browser.setPermission",
                            {
                                "permission": {"name": "loopback-network"},
                                "setting": "granted",
                                "origin": self._relay,
                            },
                        )
                    except PlaywrightError:
                        await self._allow_loopback_async(self._relay)
                    else:
                        self._loopback_origins.add(self._relay)
                nonce = token_hex(16)
                policy = (
                    f"default-src 'none'; script-src 'nonce-{nonce}'; worker-src blob:; "
                    f"connect-src {url}; frame-ancestors {ORIGIN}"
                )
                html = (
                    RELAY.replace("SCRIPT_NONCE", nonce)
                    .replace("EXPECTED_PARENT", json.dumps(ORIGIN))
                    .replace("RECEIVER_URL", json.dumps(url))
                )
                await route.fulfill(
                    content_type="text/html",
                    headers={"Cache-Control": "no-store", "Content-Security-Policy": policy},
                    body=html,
                )
                return
        await route.abort()

    @staticmethod
    async def _window_for(pid):
        def collect(hwnd, found):
            if (
                win32gui.GetClassName(hwnd) == "Chrome_WidgetWin_1"
                and win32gui.IsWindowVisible(hwnd)
                and win32process.GetWindowThreadProcessId(hwnd)[1] == pid
            ):
                found.append(hwnd)
            return True

        for _ in range(50):
            windows = []
            win32gui.EnumWindows(collect, windows)
            if len(windows) == 1 and win32gui.IsIconic(windows[0]) and win32gui.GetForegroundWindow() != windows[0]:
                return windows[0]
            await asyncio.sleep(0.05)
        raise RuntimeError("无法确定云游戏专用浏览器窗口")

    async def _open_lobby(self, page):
        await page.goto(LOBBY, wait_until="domcontentloaded")

    @property
    def executable(self):
        return self.exe_full_path

    def frame(self, busy_wait=0):
        self._stream_frames.identity = None
        return self.get_frame(busy_wait=busy_wait)

    @property
    def stream_frame_id(self):
        return getattr(self._stream_frames, "identity", None)

    async def _install_tap_async(self):
        page, inputs = self.page, self.inputs
        if page is None or inputs is None or not await page.evaluate("() => !!window.__okApSurface?.()"):
            return "no-video", None
        if not self._screencasting:
            # Minimized Chromium otherwise coalesces pointer moves at about 1 Hz.
            # Keep its compositor active. Game images still come from ok-script's WebRTC tap.
            self._screencasting = True
            try:
                await inputs.cdp.send(
                    "Page.startScreencast",
                    {
                        "format": "jpeg",
                        "quality": 10,
                        "maxWidth": 16,
                        "maxHeight": 9,
                        "everyNthFrame": 30,
                    },
                )
            except (PlaywrightError, asyncio.CancelledError):
                self._screencasting = False
                raise
        status = await page.evaluate(GAME_TAP, self._relay)
        return status, (0, 0)

    def _webrtc_or_screenshot_frame(self):
        page = self.page
        if page is None:
            return None
        probe = "() => window.__okApStream?.()"
        started = time.monotonic()
        before = self._run_quietly(page.evaluate(probe))
        if not before:
            return None
        frame = self._webrtc_frame()
        after = self._run_quietly(page.evaluate(probe))
        if (
            frame is None
            or not after
            or before[:-2] != after[:-2]
            or before[-1] is None
            or after[-1] is None
            or before[-1] + (time.monotonic() - started) * 1000 > 650
            or after[-1] > 650
        ):
            return None
        surface, generation, x, y, width, height, stamp, _ = after
        game = frame[max(0, round(y)) : round(y + height), max(0, round(x)) : round(x + width)]
        if game.size == 0:
            return None
        result = game if game.shape[:2] == SIZE[::-1] else cv2.resize(game, SIZE)
        if stamp is not None:
            self._stream_frames.identity = ((surface, generation), stamp)
        return result

    def call(self, op, *, key_deadline=None, timeout=12, cancelled=None, **fields):
        return self._run(self._call(op, fields, key_deadline, cancelled), timeout=timeout)

    async def _call(self, op, fields, key_deadline, cancelled=None):
        inputs, page = self.inputs, self.page
        if inputs is None or page is None:
            raise ConnectionError("云游戏浏览器尚未就绪")
        if op in ("key", "mouse"):
            return await inputs.send(op, fields, key_deadline, cancelled=cancelled)
        if op == "release":
            return await inputs.release_all()
        if op == "resume":
            return await page.evaluate("() => window.__okApResume?.()")
        if op == "text":
            return await page.evaluate("text => window.__okApText?.(text)", fields["text"])
        raise ValueError(f"未知云端操作 {op}")

    def close(self):
        with self._close_lock:
            if self.loop.is_closed():
                return
            with self._submission_lock:
                self._closer = threading.current_thread()
                self.exit_event.set()
                for future in self._pending:
                    future.cancel()
            try:
                if self.inputs and self.connected():
                    try:
                        self._run(self.inputs.release_all(closing=True), timeout=2, closing=True)
                    except (TimeoutError, PlaywrightError) as exc:
                        logger.warning("Closing the cloud browser after input cleanup failed: %s", exc)
            finally:
                super().close()
                self._closer = None
                if not self.loop.is_running():
                    self.loop.close()
