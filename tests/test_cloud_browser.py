import asyncio
import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

import numpy as np
import win32gui
from ok.util.config import Config

from cloud import browser, launcher
from cloud.route import SuperQueueTask
from main_cloud import main
from src.image.kibo_hunt import ShinyBadge, ShinyConfirmation
from src.interaction import mouse
from src.interaction.cloud_game import CloudCapture, CloudInteraction
from src.interaction.key_mapping import key_mapping
from src.route.navigation import RouteKeys
from src.route.store import RoutePose

FIXTURE_ORIGIN = "https://ap-fixture.invalid"


class OfflineBrowser(browser.BrowserSession):
    def evaluate(self, script):
        assert self.page is not None
        return self._run(self.page.evaluate(script))

    async def _open_lobby(self, page):
        self.requests, self.messages = [], []
        page.on("console", lambda msg: self.messages.append(msg.text) if msg.type == "error" else None)
        page.on("pageerror", lambda error: self.messages.append(str(error)))
        fixture = (Path(__file__).parent / "fixtures/browser-stream.html").read_text(encoding="utf-8")

        async def respond(route):
            url = route.request.url
            self.requests.append(url)
            if url == FIXTURE_ORIGIN + "/cloudgame/play":
                await route.fulfill(content_type="text/html", body=fixture)
            elif url == FIXTURE_ORIGIN + "/cloudgame":
                await route.fulfill(
                    content_type="text/html", body="<title>Offline lobby</title><button>开始游戏</button>"
                )
            else:
                await route.abort()

        await page.context.route("**/*", respond)
        await page.goto(FIXTURE_ORIGIN + "/cloudgame")


class BrowserTests(unittest.TestCase):
    def setUp(self):
        self.bindings = self.enterContext(patch.object(key_mapping, "_bindings", {}))

    def test_playwright_stops_after_context_close_and_only_once(self):
        session = browser.BrowserSession(".")
        self.addCleanup(session.close)
        driver = AsyncMock()
        session.playwright = driver
        session.browser = driver.context
        self.assertTrue(session._loop_ready.wait(1))
        session.close()
        session.close()
        driver.context.close.assert_awaited_once_with()
        driver.stop.assert_awaited_once_with()
        self.assertEqual(driver.method_calls, [call.context.close(), call.stop()])
        self.assertIsNone(session.playwright)
        self.assertTrue(session.loop.is_closed())

    def test_failed_browser_launch_stops_playwright_before_retry(self):
        session = browser.BrowserSession(".")
        self.addCleanup(session.close)
        driver = AsyncMock()
        driver.chromium.launch_persistent_context.side_effect = RuntimeError("launch failed")
        with patch.object(browser, "async_playwright") as factory:
            factory.return_value.start = AsyncMock(return_value=driver)
            with self.assertRaisesRegex(RuntimeError, "launch failed"):
                session.start_browser()
        driver.stop.assert_awaited_once_with()
        self.assertIsNone(session.playwright)
        session.close()
        driver.stop.assert_awaited_once_with()

    def test_shiny_confirmation_counts_each_decoded_frame_once_per_stream(self):
        session = browser.BrowserSession(".")
        self.addCleanup(session.close)
        session.hwnd = 1
        capture = CloudCapture(SimpleNamespace(hwnd=1), None, session)
        field = ShinyBadge(320, 200, 19, 21, 0.99, False)
        pin = ShinyBadge(66, 45, 12.5, 13.5, 0.9, True)
        confirmation = ShinyConfirmation()
        page = Mock()
        # Stream state before/after each reply. The first two replies clone the same VideoFrame.
        states = [
            [5, generation, 0, 0, 64, 36, stamp, 20]
            for generation, stamp in [(1, None), (1, 100), (1, 100), (1, 100), (1, 100), (1, 200), (2, None), (2, 200)]
        ]
        with (
            patch.object(browser, "SIZE", (64, 36)),
            patch.object(session, "page", page),
            patch.object(session, "connected", return_value=True),
            patch.object(session, "_run_quietly", side_effect=[*states, None]),
            patch.object(session, "_webrtc_frame", side_effect=lambda: np.zeros((36, 64, 3), np.uint8)),
            patch("src.image.kibo_hunt.special_kibo_badges", return_value=[pin, field]),
            patch("src.image.kibo_hunt.time.perf_counter", side_effect=[1, 1.1, 1.2, 1.3]),
        ):
            page.is_closed.return_value = False
            for expected in ((), (), (pin, field), ()):
                frame = capture.get_frame()
                self.assertIsNotNone(frame)
                self.assertEqual(confirmation.scan(frame, capture), expected)
            with ThreadPoolExecutor(1) as pool:
                self.assertIsNone(pool.submit(lambda: capture.stream_frame_id).result())
            self.assertIsNotNone(capture.stream_frame_id)
            self.assertIsNone(capture.get_frame())
            self.assertIsNone(capture.stream_frame_id)

    @unittest.skipUnless(os.environ.get("OK_AP_CLOUD_TEST") == "1", "requires Windows with Microsoft Edge")
    def test_official_exit_overlay_and_queue_control(self):
        from playwright.sync_api import sync_playwright

        from cloud.stream_recovery import PAGE

        with sync_playwright() as pw:
            edge = pw.chromium.launch(channel="msedge", headless=True)
            page = edge.new_page()
            page.route("**/*", lambda route: route.fulfill(body="<body></body>", content_type="text/html"))
            page.goto(browser.ORIGIN + "/cloudgame/play")
            page.set_content("<button>退出游戏</button>")
            self.assertEqual(page.evaluate(PAGE, {}), "play")
            page.set_content("<div role=dialog><p>游戏退出</p><span>错误码：1020</span></div>")
            self.assertEqual(page.evaluate(PAGE, {}), "ended")
            page.goto(browser.ORIGIN + "/cloudgame")
            page.set_content("<p>正在排队</p><button>开始游戏</button>")
            self.assertEqual(page.evaluate(PAGE, {"phase": "start", "action": "enter"}), "queue")
            page.set_content("<button onclick='this.dataset.entered=1'>开始游戏</button>")
            self.assertEqual(page.evaluate(PAGE, {"phase": "start", "action": "enter"}), "entering")
            self.assertEqual(page.locator("button").get_attribute("data-entered"), "1")
            edge.close()

    def test_check_opens_and_closes_the_requested_browser_profile(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(launcher, "CLOUD_CONFIG_FOLDER", tmp):
            for args, expected in [
                ([], browser.PROFILE),
                (["--backend", "browser", "--profile", tmp], Path(tmp).resolve()),
            ]:
                with (
                    self.subTest(args=args),
                    patch("sys.argv", ["main_cloud.py", "--check", *args]),
                    patch("main_cloud.os.chdir"),
                    patch("main_cloud.ctypes.windll.user32.SetProcessDpiAwarenessContext"),
                    patch.object(browser, "BrowserSession", autospec=True) as create,
                    patch("cloud.launcher.check") as check,
                ):
                    main()
                    create.assert_called_once_with(expected, None)
                    create.return_value.start_browser.assert_called_once_with()
                    check.assert_called_once_with(create.return_value, 120, False)
                    create.return_value.close.assert_called_once_with()

    def test_check_uses_the_saved_cloud_browser_unless_overridden(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(launcher, "CLOUD_CONFIG_FOLDER", tmp),
            patch("main_cloud.os.chdir"),
            patch("main_cloud.ctypes.windll.user32.SetProcessDpiAwarenessContext"),
            patch("cloud.launcher.check"),
        ):
            option = launcher.cloud_options
            config = Config(option.name, option.default_config, folder=tmp)
            saved = str(Path(tmp) / "My Browser" / "chrome.exe")
            config[launcher.CLOUD_BROWSER_KEY] = saved
            override = Path("other/msedge.exe")
            for args, expected in [([], saved), (["--browser", str(override)], override.resolve())]:
                with (
                    self.subTest(args=args),
                    patch("sys.argv", ["main_cloud.py", "--check", *args]),
                    patch.object(browser, "BrowserSession") as create,
                ):
                    main()
                    create.assert_called_once_with(browser.PROFILE, expected)
            self.assertEqual(Config(option.name, option.default_config, folder=tmp)[launcher.CLOUD_BROWSER_KEY], saved)

    def test_custom_browser_replaces_the_edge_channel(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name, channel, is_edge in (
                (None, "msedge", True),
                ("chrome.exe", None, False),
                ("MsEdge.exe", None, True),
            ):
                executable = Path(tmp) / name if name else None
                if executable:
                    executable.touch()
                with (
                    self.subTest(executable=executable),
                    patch.object(browser, "async_playwright") as playwright,
                ):
                    launch = AsyncMock()
                    launch.return_value.browser = None  # Stops right after the launch call.
                    driver = SimpleNamespace(
                        chromium=SimpleNamespace(launch_persistent_context=launch), stop=AsyncMock()
                    )
                    playwright.return_value.start = AsyncMock(return_value=driver)
                    session = browser.BrowserSession(tmp, executable)
                    self.addCleanup(session.close)
                    with self.assertRaises(ConnectionError):
                        session.start_browser()
                    kwargs = launch.call_args.kwargs
                    self.assertEqual(kwargs["channel"], channel)
                    self.assertEqual(kwargs["executable_path"], str(executable.resolve()) if executable else None)
                    self.assertEqual("--edge-skip-compat-layer-relaunch" in kwargs["args"], is_edge)

    def test_missing_browser_path_fails_before_launching(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(browser, "async_playwright") as playwright:
            missing = Path(tmp) / "chrome.exe"
            session = browser.BrowserSession(tmp, missing)
            self.addCleanup(session.close)
            with self.assertRaises(FileNotFoundError) as error:
                session.start_browser()
            self.assertIn(str(missing.resolve()), str(error.exception))
            playwright.assert_not_called()

    def test_unknown_backend_is_rejected_before_launch(self):
        with (
            patch("sys.argv", ["main_cloud.py", "--backend", "unsupported"]),
            patch("sys.stderr"),
            patch.object(browser, "BrowserSession") as create,
            self.assertRaises(SystemExit) as error,
        ):
            main()
        self.assertEqual(error.exception.code, 2)
        create.assert_not_called()

    def test_browser_waits_for_the_new_window_to_minimize_and_release_focus(self):
        with (
            patch.object(browser, "win32gui") as windows,
            patch.object(browser.win32process, "GetWindowThreadProcessId", return_value=(1, 123)),
            patch("cloud.browser.asyncio.sleep") as wait,
        ):
            windows.EnumWindows.side_effect = lambda callback, found: callback(77, found)
            windows.GetClassName.return_value = "Chrome_WidgetWin_1"
            windows.IsWindowVisible.return_value = True
            windows.IsIconic.side_effect = [False, True, True]
            windows.GetForegroundWindow.side_effect = [77, 55]
            self.assertEqual(asyncio.run(browser.BrowserSession._window_for(123)), 77)
            self.assertEqual(wait.await_count, 2)
            windows.ShowWindow.assert_not_called()
            windows.SetForegroundWindow.assert_not_called()

    @unittest.skipUnless(os.environ.get("OK_AP_CLOUD_TEST") == "1", "requires Windows with Microsoft Edge")
    def test_minimized_upstream_stream_and_route_input_offline(self):
        origin = FIXTURE_ORIGIN

        # The browser has a fresh profile. Both possible pages use a reserved
        # test domain and are fulfilled in memory before any network request.
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(browser, "ORIGIN", origin),
            patch.object(browser, "GUARD", browser.GUARD.replace("https://azurpromilia.manjuu.com", origin)),
        ):
            session = OfflineBrowser(tmp)
            try:
                session.start_browser()
                assert session.page is not None and session.inputs is not None and session._webrtc is not None
                self.assertTrue(win32gui.IsIconic(session.hwnd))
                self.assertNotEqual(session.hwnd, win32gui.GetForegroundWindow())
                window = SimpleNamespace(hwnd=session.hwnd)
                capture = CloudCapture(window, threading.Event(), session)
                device = CloudInteraction(capture, window)
                self.assertIsNone(capture.get_frame())
                self.assertFalse(session._screencasting)
                self.assertFalse(session.call("resume"), "The check must leave Start alone")
                with self.assertRaises(RuntimeError):
                    device.click(100, 100)
                session._run(session.page.goto(origin + "/cloudgame/play"))
                deadline = time.monotonic() + 10
                colors = set()
                while len(colors) < 2 and time.monotonic() < deadline:
                    frame = capture.get_frame()
                    if frame is not None:
                        self.assertEqual(frame.shape, (1080, 1920, 3))
                        self.assertGreater(frame[20, 20, 1], 80, "The game must fill the 1080p output")
                        colors.add(frame[440, 995, 0] > frame[440, 995, 2])
                    time.sleep(0.04)
                self.assertEqual(len(colors), 2, (session.requests, session.messages))
                # The executor waits a second after a failed read. A live stream must
                # recover on its next request even when captures are spaced that far apart.
                time.sleep(1.0)
                self.assertIsNotNone(capture.get_frame())
                self.assertFalse(device.send_key_down("a", max_hold=0))
                self.assertFalse(session._run(session.page.evaluate("events.some(e => e.code === 'KeyA')")))
                task = object.__new__(SuperQueueTask)
                task._control = None
                task._executor = SimpleNamespace(
                    device_manager=SimpleNamespace(hwnd_window=window),
                    interaction=device,
                    paused=False,
                    exit_event=threading.Event(),
                    current_job=None,
                )
                session._run(
                    session.page.evaluate("""video.addEventListener('mousemove', e => {
                    if (e.isTrusted) window.turnX = (e.clientX - video.getBoundingClientRect().left)
                                                   * 1920 / video.getBoundingClientRect().width;
                })""")
                )
                with (
                    patch.object(mouse, "window_input_handlers"),
                    patch.object(launcher, "og", SimpleNamespace(device_manager=SimpleNamespace(interaction=device))),
                    patch.object(mouse, "user32") as native,
                ):
                    launcher._bind_task_input(session)
                    with RouteKeys(device, task._can_drive) as moving:
                        moving.set("w")
                        self.assertTrue(task._route_turn(84, 0))
                        self.assertTrue(
                            session._run(session.page.evaluate("walking")),
                            "A minimized camera turn must finish before the movement lease expires",
                        )
                    self.assertAlmostEqual(session._run(session.page.evaluate("window.turnX")), 1044, delta=3)
                    self.assertEqual(native.mock_calls, [])
                session._run(session.page.evaluate("events.length = 0"))
                with RouteKeys(device, task._can_drive) as keys:
                    keys.set("w")
                    time.sleep(0.30)
                    keys.set("w")
                    blocked, resume = threading.Event(), threading.Event()
                    read = session._webrtc.request

                    def stalled_frame():
                        blocked.set()
                        resume.wait(4)
                        return read()

                    with patch.object(session._webrtc, "request", side_effect=stalled_frame):
                        reader = threading.Thread(target=capture.get_frame)
                        reader.start()
                        try:
                            self.assertTrue(blocked.wait(2))
                            session._run(session.page.wait_for_function("!walking", polling=30, timeout=2000))
                            self.assertTrue(reader.is_alive())
                        finally:
                            resume.set()
                            reader.join(3)
                    self.assertGreater(session._run(session.page.evaluate("position")), 0)
                device.swipe(600, 400, 1350, 700, 100)
                device.scroll(750, 450, 1)
                events = session._run(session.page.evaluate("events"))
                self.assertEqual([e["kind"] for e in events if e["code"] == "KeyW"], ["keydown", "keyup"])
                up = next(e for e in events if e["kind"] == "mouseup")
                self.assertEqual(up["target"], "VIDEO")
                self.assertAlmostEqual(up["x"], 1350, delta=3)
                self.assertAlmostEqual(up["y"], 700, delta=3)
                self.assertTrue(any(e["kind"] == "wheel" for e in events))
                self.assertTrue(all(e["trusted"] for e in events))

                # Run the actual waypoint follower. The fixture encodes its position
                # into a grey patch in the video instead of drawing a real minimap.
                session._run(session.page.evaluate("position = 0"))
                time.sleep(0.18)

                def frames(*_args, **_kwargs):
                    end = time.monotonic() + 6
                    while time.monotonic() < end:
                        if (frame := capture.get_frame()) is not None:
                            yield frame
                        time.sleep(0.035)

                task.loop = frames
                task.active_time = time.monotonic
                locator = SimpleNamespace(
                    position=(0, 0),
                    area=SimpleNamespace(projection=SimpleNamespace(rotation_deg=0)),
                    locate=lambda f, **_: (0, round(float(f[140, 200, 1]) / 8)),
                )
                with (
                    RouteKeys(device, task._can_drive) as keys,
                    patch("src.route.navigation.minimap_heading", return_value=0),
                ):
                    task._follow_line(locator, [RoutePose((0, z), False) for z in (0, 4, 8, 12)], keys)
                self.assertAlmostEqual(session._run(session.page.evaluate("position")), 12, delta=2)
                self.assertFalse(session._run(session.page.evaluate("walking")))
                self.assertFalse(device.keys)

                session._run(session.page.evaluate("events.length = 0"))
                device.send_key_down("d")
                device.mouse_down(1350, 700)
                session._run(
                    session.page.evaluate("document.body.appendChild(document.createElement('input')).focus()")
                )
                with self.assertRaises(RuntimeError):
                    device.send_key_up("d")
                with self.assertRaises(RuntimeError):
                    device.mouse_up()
                session._run(session.page.evaluate("document.querySelector('input').remove()"))
                session._run(
                    session.page.wait_for_function(
                        "events.some(e => e.code === 'KeyD' && e.kind === 'keyup') && "
                        "events.some(e => e.kind === 'mouseup' && e.target === 'VIDEO')",
                        polling=30,
                        timeout=2000,
                    )
                )
                device.send_key_up("d")
                device.mouse_up()
                receipt = session.inputs._receipt

                async def lose_press_reply(action, control, stamp):
                    if action == "down":
                        raise RuntimeError("fixture lost receipt")
                    return await receipt(action, control, stamp)

                with patch.object(session.inputs, "_receipt", side_effect=lose_press_reply):
                    with self.assertRaisesRegex(RuntimeError, "fixture lost receipt"):
                        device.send_key_down("u")
                    session._run(
                        session.page.wait_for_function(
                            "events.some(e => e.code === 'KeyU' && e.kind === 'keyup')", polling=30, timeout=2000
                        )
                    )
                self.assertNotIn("KeyU", device.keys)
                device.send_key("u")
                self.assertNotEqual(session.hwnd, win32gui.GetForegroundWindow())
                self.assertTrue(win32gui.IsIconic(session.hwnd))
                device.send_key_down("z")
                session._run(session.page.evaluate("clearInterval(ticks)"))
                time.sleep(0.8)
                self.assertIsNone(capture.get_frame(), "A frozen video must not be accepted")
                session._run(session.page.reload(wait_until="domcontentloaded"))
                session._run(session.page.wait_for_function("!!window.__okApSurface?.()", polling=30, timeout=5000))
                self.assertFalse(session._screencasting)
                device.send_key_up("z")
                device.send_key("z")
                self.assertEqual(
                    session._run(session.page.evaluate("events.filter(e => e.code === 'KeyZ').map(e => e.kind)")),
                    ["keydown", "keyup"],
                )
                self.assertTrue(all(url.startswith(origin + "/") for url in session.requests), session.requests)
            finally:
                session.close()

    def open_offline_game(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(browser, "GUARD", browser.GUARD.replace(browser.ORIGIN, FIXTURE_ORIGIN)))
        self.enterContext(patch.object(browser, "ORIGIN", FIXTURE_ORIGIN))
        session = OfflineBrowser(tmp)
        self.addCleanup(session.close)
        session.start_browser()
        assert session.page is not None
        session._run(session.page.goto(FIXTURE_ORIGIN + "/cloudgame/play"))
        session._run(session.page.wait_for_function("!!window.__okApSurface()", polling=30))
        window = SimpleNamespace(hwnd=session.hwnd)
        capture = CloudCapture(window, threading.Event(), session)
        self.assertEqual(session._run(session._install_tap_async())[0], "ok", session.messages)
        return session, capture, CloudInteraction(capture, window)

    @unittest.skipUnless(os.environ.get("OK_AP_CLOUD_TEST") == "1", "requires Windows with Microsoft Edge")
    def test_repeated_webrtc_requests_keep_the_decoded_frame_id(self):
        session, capture, _ = self.open_offline_game()
        session._run(session.page.wait_for_function("__okApStream()?.at(-1) != null", polling=30))
        session.evaluate("clearInterval(ticks)")
        time.sleep(0.1)
        self.assertIsNotNone(capture.get_frame())
        first = capture.stream_frame_id
        self.assertIsNotNone(first)
        self.assertIsNotNone(capture.get_frame())
        self.assertEqual(capture.stream_frame_id, first)
        session.evaluate("() => { window.frozen = __okWebRtcTap.latest; return draw(); }")
        session._run(session.page.wait_for_function("__okWebRtcTap.latest !== frozen", polling=20))
        self.assertIsNotNone(capture.get_frame())
        self.assertNotEqual(capture.stream_frame_id, first)

    @unittest.skipUnless(os.environ.get("OK_AP_CLOUD_TEST") == "1", "requires Windows with Microsoft Edge")
    def test_mapped_keyboard_events_reach_the_offline_game(self):
        session, _, device = self.open_offline_game()
        self.bindings.update({"shift": "ctrl", "f": "g", "g": "f"})
        device.send_key_down("lshift")
        device.send_key("f", down_time=0)
        self.bindings.clear()
        device.send_key_up("shift")
        device.send_key("f", down_time=0)
        events = session.evaluate("events.filter(e => e.code).map(e => [e.kind, e.code, e.ctrl])")
        self.assertEqual(
            events,
            [
                ["keydown", "ControlLeft", True],
                ["keydown", "KeyG", True],
                ["keyup", "KeyG", True],
                ["keyup", "ControlLeft", False],
                ["keydown", "KeyF", False],
                ["keyup", "KeyF", False],
            ],
        )

    @unittest.skipUnless(os.environ.get("OK_AP_CLOUD_TEST") == "1", "requires Windows with Microsoft Edge")
    def test_direct_route_renewal_expires_once_while_capture_is_blocked(self):
        session, capture, device = self.open_offline_game()
        first = time.monotonic() + 0.55
        self.assertTrue(device.hold_route_key("w", first))
        self.assertTrue(device.hold_route_key("w", first + 0.6))
        entered, resume = threading.Event(), threading.Event()

        def block():
            entered.set()
            resume.wait(4)

        with ThreadPoolExecutor(1) as pool, patch.object(session._webrtc, "request", side_effect=block):
            reader = pool.submit(capture.get_frame)
            try:
                self.assertTrue(entered.wait(2))
                time.sleep(max(0, first + 0.12 - time.monotonic()))
                self.assertTrue(session._run(session.page.evaluate("walking")))
                session._run(session.page.wait_for_function("!walking", polling=20, timeout=1800))
                self.assertGreaterEqual(time.monotonic(), first + 0.6)
                self.assertFalse(reader.done())
                device.send_key_up("w")
                self.assertEqual(
                    session._run(session.page.evaluate("events.filter(e => e.code === 'KeyW').map(e => e.kind)")),
                    ["keydown", "keyup"],
                )
            finally:
                resume.set()

    @unittest.skipUnless(os.environ.get("OK_AP_CLOUD_TEST") == "1", "requires Windows with Microsoft Edge")
    def test_down_receipt_can_arrive_after_browser_release(self):
        session, _, device = self.open_offline_game()
        entered, resume = threading.Event(), threading.Event()
        original = session.inputs._receipt

        async def delayed(action, control, token):
            result = await original(action, control, token)
            if action == "down":
                self.assertIs(result, True)
                entered.set()
                await asyncio.to_thread(resume.wait, 4)
            return result

        with (
            ThreadPoolExecutor(1) as pool,
            patch.object(session.inputs, "_receipt", side_effect=delayed),
            RouteKeys(device, lambda: True) as keys,
        ):
            pending = pool.submit(keys.set, "w")
            try:
                self.assertTrue(entered.wait(2))
                session._run(
                    session.page.wait_for_function("events.some(e => e.kind === 'keyup')", polling=20, timeout=2400)
                )
                self.assertFalse(pending.done())
            finally:
                resume.set()
            pending.result(2)
            self.assertFalse(keys.held)
        self.assertFalse(device.keys)
        self.assertFalse(session._run(session.page.evaluate("walking")))

        # If dispatch itself is delayed, expiry must revoke its grant before
        # the late keyDown can reach the game.
        entered.clear()
        resume.clear()
        dispatch = session.inputs.cdp.send

        async def delayed_dispatch(method, fields):
            if fields.get("type") == "keyDown":
                entered.set()
                await asyncio.to_thread(resume.wait, 4)
            return await dispatch(method, fields)

        async def wait_for_expiry():
            while "key:KeyW" in session.inputs.held:
                await asyncio.sleep(0.015)

        session.evaluate("events.length = 0")
        with ThreadPoolExecutor(1) as pool, patch.object(session.inputs.cdp, "send", side_effect=delayed_dispatch):
            pending = pool.submit(device.hold_route_key, "w", time.monotonic() + 0.4)
            try:
                self.assertTrue(entered.wait(2))
                session._run(wait_for_expiry(), timeout=2)
                self.assertFalse(pending.done())
            finally:
                resume.set()
            self.assertFalse(pending.result(2))
        self.assertEqual(session.evaluate("events.filter(e => e.code === 'KeyW')"), [])

    @unittest.skipUnless(os.environ.get("OK_AP_CLOUD_TEST") == "1", "requires Windows with Microsoft Edge")
    def test_drag_reflow_and_matching_move_wheel_receipts(self):
        session, _, device = self.open_offline_game()
        evaluate = session.evaluate
        device.mouse_down(300, 400)
        device.move(1300, 650)
        evaluate("document.querySelector('#gameVideo').style.width = '50vw'")
        device.mouse_up()
        up = evaluate("events.find(e => e.kind === 'mouseup')")
        self.assertEqual(up["target"], "VIDEO")
        self.assertAlmostEqual(up["x"], 1300, delta=3)
        self.assertAlmostEqual(up["y"], 650, delta=3)

        device.mouse_down(300, 400)
        evaluate("""() => { const child = document.createElement('div'); child.id='sibling';
          child.style='position:absolute;right:0;bottom:0;width:40%;height:100%'; video.parentNode.append(child); }""")
        with self.assertRaises(RuntimeError):
            device.move(1700, 500)
        self.assertEqual(device.position, (300, 400))
        device.mouse_up()
        evaluate("document.querySelector('#sibling').remove()")

        evaluate("""() => { const child = document.createElement('div'); child.id = 'retired';
          child.style = 'position:absolute;inset:0'; video.parentNode.append(child); }""")
        device.mouse_down(300, 400)
        before = evaluate("events.filter(e => e.kind === 'mouseup').length")
        evaluate("document.querySelector('#retired').remove()")
        device.mouse_up()
        self.assertEqual(evaluate("events.filter(e => e.kind === 'mouseup').length"), before)
        device.click(300, 400, down_time=0)
        self.assertEqual(evaluate("events.filter(e => e.kind === 'mouseup').at(-1).target"), "VIDEO")

        dispatch = session.inputs.cdp.send
        for kind in ("mouseMoved", "mouseWheel"):

            async def covered(method, fields, expected=kind):
                if fields.get("type") == expected:
                    await session.page.evaluate("""() => { const el = document.createElement('div'); el.id='cover';
                      el.style='position:fixed;inset:0'; document.body.append(el); }""")
                return await dispatch(method, fields)

            before = device.position
            with patch.object(session.inputs.cdp, "send", side_effect=covered), self.assertRaises(RuntimeError):
                if kind == "mouseMoved":
                    device.move(700, 550)
                else:
                    device.scroll(300, 400, 1)
            self.assertEqual(device.position, before if kind == "mouseMoved" else (300, 400))
            evaluate("document.querySelector('#cover').remove()")
        device.scroll(450, 550, 1)
        self.assertEqual(evaluate("events.filter(e => e.kind === 'wheel').length"), 1)

    @unittest.skipUnless(os.environ.get("OK_AP_CLOUD_TEST") == "1", "requires Windows with Microsoft Edge")
    def test_game_track_is_bound_before_reading_and_canvas_uses_its_own_track(self):
        session, capture, _ = self.open_offline_game()
        evaluate = session.evaluate
        session._run(session.page.wait_for_function("decoy.videoWidth > 0"))
        self.assertTrue(evaluate("decoy.getBoundingClientRect().width > video.getBoundingClientRect().width"))
        self.assertTrue(evaluate("__okWebRtcTap.source === video.srcObject.getVideoTracks()[0]"))
        self.assertTrue(evaluate("__okWebRtcTap.element === video && !(__okWebRtcTap.ws instanceof window.WebSocket)"))
        permission = "async () => (await navigator.permissions.query({name:'loopback-network'})).state"
        self.assertNotEqual(evaluate(permission), "granted")
        evaluate("() => { canvas.width = 1920; canvas.height = 1080; }")
        session._run(
            session.page.wait_for_function("video.videoWidth === 1920 && __okApStream()?.at(-1) != null", polling=30)
        )
        frame = capture.get_frame()
        self.assertIsNotNone(frame)
        self.assertEqual(frame.shape[:2], (1080, 1920))
        evaluate("""() => { canvas.id = video.id; canvas.style.width = '100%'; video.replaceWith(canvas); }""")
        self.assertEqual(session._run(session._install_tap_async())[0], "ok")
        self.assertTrue(evaluate("__okWebRtcTap.element === canvas && __okWebRtcTap.source.canvas === canvas"))
        session._run(session.page.goto(FIXTURE_ORIGIN + "/cloudgame"))
        self.assertNotEqual(evaluate(permission), "granted")

    @unittest.skipUnless(os.environ.get("OK_AP_CLOUD_TEST") == "1", "requires Windows with Microsoft Edge")
    def test_modifier_masks_and_ambiguous_down_receipts(self):
        session, _, device = self.open_offline_game()
        evaluate = session.evaluate
        device.send_key_down("ctrl", max_hold=0.5)
        device.send_key("a", down_time=0)
        session._run(session.page.wait_for_function("events.some(e => e.code === 'ControlLeft' && e.kind === 'keyup')"))
        device.send_key("b", down_time=0)
        device.click(480, 400, down_time=0)
        self.assertEqual(
            evaluate("events.filter(e => ['KeyA','KeyB'].includes(e.code) && e.kind==='keydown').map(e=>e.ctrl)"),
            [True, False],
        )
        self.assertFalse(evaluate("events.find(e=>e.kind==='mousedown').ctrl"))
        device.send_key_up("ctrl")

        dispatch, receipt = session.inputs.cdp.send, session.inputs._receipt

        async def unread(action, control, token):
            if action == "down":
                raise RuntimeError("lost receipt")
            return await receipt(action, control, token)

        with (
            patch.object(session.inputs, "_receipt", side_effect=unread),
            self.assertRaisesRegex(RuntimeError, "lost receipt"),
        ):
            device.send_key_down("u")
        session._run(session.page.wait_for_function("events.some(e => e.code === 'KeyU' && e.kind === 'keyup')"))

        async def change_focus(method, fields):
            if fields.get("type") == "keyDown":
                await session.page.evaluate("document.body.appendChild(document.createElement('input')).focus()")
            return await dispatch(method, fields)

        with patch.object(session.inputs.cdp, "send", side_effect=change_focus), self.assertRaises(RuntimeError):
            device.send_key_down("u")
        self.assertNotIn("KeyU", device.keys)
        self.assertEqual(evaluate("events.filter(e => e.code === 'KeyU').map(e => e.kind)"), ["keydown", "keyup"])

    def test_outer_timeout_cancels_submission_on_a_stalled_loop(self):
        session = browser.BrowserSession(".")
        self.addCleanup(session.close)
        stalled, resume, executed = threading.Event(), threading.Event(), threading.Event()

        def stall():
            stalled.set()
            resume.wait(3)

        async def operation():
            executed.set()

        session.loop.call_soon_threadsafe(stall)
        try:
            self.assertTrue(stalled.wait(1))
            with self.assertRaises(TimeoutError):
                session._run(operation(), timeout=0.05)
        finally:
            resume.set()
        session._run(asyncio.sleep(0))
        self.assertFalse(executed.is_set())
        parked = threading.Event()

        async def wait_for_close(*_):
            parked.set()
            await asyncio.Event().wait()

        with ThreadPoolExecutor(1) as pool, patch.object(session, "_call", side_effect=wait_for_close):
            pending = pool.submit(session.call, "release")
            self.assertTrue(parked.wait(1))
            session.close()
            with self.assertRaises(ConnectionError):
                pending.result(1)
        with self.assertRaises(ConnectionError):
            session.call("release")
