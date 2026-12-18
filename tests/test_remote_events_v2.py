"""Event payloads, image pairing and exact releases with isolated local stores."""

import io
import json
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image

from src.account.context import AccountScope
from src.account.session import active_account, bind_session
from src.remote.events import StopEvents, account_tag, progress, safe_text, shiny_notice
from src.route.base_scheduler import RoutePause
from src.super_queue.model import Member, Plan
from src.super_queue.scheduler import Scheduler, State
from src.super_queue.shiny import ShinyGuard
from src.tasks.account_session import QueueEnvironment
from src.tasks.onetime import super_queue_task
from src.tasks.queue_members import MemberSession


class RemoteEventsTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.guard = ShinyGuard(root / "holds.json")
        self.enterContext(patch.object(super_queue_task, "shiny_guard", self.guard))
        self.accounts = root / "accounts.json"
        self.enterContext(patch("src.account.store._STORE_PATH", str(self.accounts)))
        self.executor = Mock(current_task=None, pause_start=None)
        self.app = SimpleNamespace(tr=str, config={})
        self.runtime = SimpleNamespace(executor=self.executor, app=self.app)
        self.host = super_queue_task.SuperQueueTask(self.executor, self.app)
        self.host.name = "超级队列"
        self.host.info = {"轮次": 3}
        self.host.running = True
        self.executor.current_task = self.host
        self.executor.onetime_tasks = [self.host]
        bind_session(self.executor, "private-player")
        self.events = self.listen(self.guard)
        self.frame = Image.new("RGB", (320, 180), "red")

    def listen(self, guard):
        result = StopEvents(self.runtime, guard=guard)
        self.addCleanup(result.close)
        return result

    def notice(self, policy="map", area=101000):
        account = active_account(self.host)
        hold = self.guard.protect(account, policy, area)
        return shiny_notice(self.host, "发现闪光", hold=hold, account=account)

    def dispatch(self, member):
        self.host._queue = Scheduler(State(Plan((member,), production=False)))
        self.host.queue_context = MemberSession(self.host, self.host.queue, self.host.queue.acquire(member.id, 1))

    def test_patrol_progress_uses_active_name_without_exposing_the_folder(self):
        key = "12345678-1234-4321-8123-123456789abc"
        self.dispatch(Member("patrol", key))
        self.host.info.update({"当前成员": key, "巡游": "1/1 · 新芽山谷78m"})
        plan = SimpleNamespace(directory=Path(key), name="新芽山谷78m")
        self.host.progress = SimpleNamespace(plan=plan)
        with patch("src.patrol.store.patrol_store.load", side_effect=AssertionError):
            info = progress(self.host, self.host)
            self.assertEqual(info["当前成员"], "新芽山谷78m")
            self.assertEqual(info["巡游"], "1/1 · 新芽山谷78m")
            self.assertEqual(safe_text(key), "[已隐藏]")
            plan.name = "private-player 的巡游"
            notice = self.notice()
        self.assertEqual(notice.info["当前成员"], "[已隐藏] 的巡游")
        self.assertNotIn(key, str(notice.info))

    def test_package_progress_ignores_stale_patrol_and_keeps_redaction(self):
        self.host.progress = SimpleNamespace(plan=SimpleNamespace(directory=Path("old"), name="旧巡游"))
        folder = Path(self.enterContext(TemporaryDirectory())) / "new"
        folder.mkdir()
        for kind in ("patrol", "route"):
            with self.subTest(kind=kind), patch(f"src.{kind}.store.{kind}_store.load") as load:
                self.dispatch(Member(kind, "new"))
                load.return_value = SimpleNamespace(name="新路线", directory=folder, type_id="collect", runnable=True)
                self.assertEqual(progress(self.host, self.host)["当前成员"], "新路线")
                load.assert_called_once_with("new", initialize_meta=False)
                load.return_value.name = r"F:\private\secret"
                self.assertEqual(progress(self.host, self.host)["当前成员"], "[已隐藏]")
                load.side_effect = FileNotFoundError
                self.assertEqual(
                    progress(self.host, self.host)["当前成员"], "无效巡游" if kind == "patrol" else "无效路线"
                )
                self.dispatch(Member(kind, "new", label="指定名称"))
                self.assertEqual(progress(self.host, self.host)["当前成员"], "指定名称")

    def test_local_freeze_preserves_original_member_without_recording_a_stop(self):
        route = Member("route", "first", label="第一条路线")
        self.host._queue = Scheduler(State(Plan((route,), shiny_policy="map", production=False)))
        self.host.queue_context = MemberSession(self.host, self.host.queue, self.host.queue.acquire(route.id, 1))
        self.host.log_info = Mock()
        exc = RoutePause("shiny", self.frame, area_id=101000)
        self.host.on_shiny_found(exc)
        self.host.log_info.assert_not_called()
        self.host.on_shiny_found(exc, final=True)
        self.host.log_info.assert_called_once()
        self.executor.pause.assert_not_called()
        self.host.queue_context = None
        self.host.info.clear()
        notice = self.host.log_info.call_args.args[0]
        self.events.notification(notice, frames=[self.host.log_info.call_args.kwargs["images"]])
        (event,) = self.events.since(0)
        (hold,) = self.events.holds()
        self.assertIsNone(self.events.latest())
        self.assertEqual(event["kind"], "shiny_freeze")
        self.assertEqual(event["info"], {"当前成员": "第一条路线", "轮次": "3"})
        self.assertEqual((event["policy"], event["areas"]), ("map", [101000]))
        self.assertEqual(event["account"], account_tag("private-player"))
        self.assertNotIn("private-player", json.dumps([event, hold]))
        assert exc.shiny_hold is not None
        self.assertNotIn(exc.shiny_hold.token, json.dumps([event, hold]))
        self.assertEqual(event["hold_id"], hold["id"])
        self.assertEqual(hold["timestamp"], event["timestamp"])
        self.assertIsNotNone(datetime.fromisoformat(event["timestamp"]).tzinfo)
        self.assertEqual(hold["seq"], event["seq"])
        self.assertTrue(event["has_image"])

    def test_missing_frame_does_not_lose_global_stop_or_reuse_previous_image(self):
        self.events.notification(self.notice("map"), frames=self.frame)
        bind_session(self.executor, "")
        self.events.notification(self.notice("risky"))
        previous, stop = self.events.since(0)
        self.assertEqual((stop["kind"], stop["policy"]), ("shiny", "stop"))
        self.assertEqual(stop["account"], "当前会话")
        self.assertFalse(stop["has_image"])
        self.assertIsNone(self.events.image(stop["seq"]))
        self.assertIsNotNone(self.events.image(previous["seq"]))
        self.assertEqual(self.events.latest(), stop)
        self.assertTrue(self.events.clear_hold(stop["hold_id"]))
        self.assertEqual(self.events.latest(), stop)
        self.assertFalse(self.events.clear_hold(stop["hold_id"]))
        self.assertTrue(self.guard.protected("private-player"))

    def test_expired_confirmation_cannot_release_newer_sighting_or_bind_its_image(self):
        first = self.notice()
        (row,) = self.events.holds()
        second = self.notice("risky", 100000)
        # A queued Qt callback with the old image can arrive after the new hold.
        self.events.notification(first, frames=self.frame)
        self.assertFalse(self.events.clear_hold(row["id"]))
        (latest,) = self.events.holds()
        self.assertNotEqual(latest["id"], row["id"])
        self.assertIsNone(latest["seq"])
        self.assertEqual(latest["areas"], [100000, 101000])
        self.events.notification(second, frames=self.frame)
        self.assertEqual(self.events.holds()[0]["seq"], 2)
        self.assertTrue(self.events.clear_hold(latest["id"]))
        self.assertEqual(self.events.holds(), [])
        (cleared,) = self.events.since(2)
        self.assertEqual(cleared["kind"], "shiny_clear")
        self.assertEqual(cleared["hold_id"], latest["id"])
        self.assertFalse(cleared["has_image"])
        self.assertIsNone(self.events.latest())

    def test_http_local_freeze_is_separate_from_stop_with_desktop_clear(self):
        from tests.test_remote_bridge import RemoteTests

        case = RemoteTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        account = "test-player"
        hold = case.guard.protect(account, "risky", 100000)
        notice = shiny_notice(case.host, "已冻结相关路线", hold=hold, account=account)
        case.bus.notification.emit(notice, None, False, True, None, None, [self.frame])
        (event,) = case.request("/events?since=0")[1]["events"]
        (record,) = case.request("/holds")[1]["holds"]
        self.assertEqual(record["id"], event["hold_id"])
        self.assertEqual(event["kind"], "shiny_freeze")
        self.assertEqual(case.request(f"/events/{record['seq']}/image")[0], 200)
        self.assertIsNone(case.request("/status")[1]["last_stop"])
        self.assertTrue(case.guard.clear(account, expected=hold))
        (released,) = case.request(f"/events?since={event['seq']}")[1]["events"]
        self.assertEqual((released["kind"], released["hold_id"]), ("shiny_clear", record["id"]))
        self.assertEqual(case.request("/holds")[1]["holds"], [])
        self.assertEqual(case.request("/holds/clear", {"hold_id": record["id"]})[0], 409)

    def test_history_rollover_does_not_replace_the_recent_stop_with_a_freeze(self):
        self.events.notification(self.notice("stop"), frames=self.frame)
        stop = self.events.latest()
        bind_session(self.executor, "another-player")
        for _ in range(34):
            self.events.notification(self.notice())
        self.assertEqual(len(self.events.since(0)), 32)
        self.assertEqual(self.events.latest(), stop)
        self.assertIsNotNone(self.events.image(stop["seq"]))
        self.assertIsNone(self.events.image(stop["seq"] + 1))

    def test_new_sighting_between_lookup_and_release_is_preserved(self):
        self.notice()
        (row,) = self.events.holds()
        original = self.guard.clear

        def race(account, *, expected):
            self.guard.protect(account, "stop", 100000)
            return original(account, expected=expected)

        with patch.object(self.guard, "clear", side_effect=race):
            self.assertFalse(self.events.clear_hold(row["id"]))
        self.assertTrue(self.guard.stopped(active_account(self.host)))
        self.assertNotEqual(self.events.holds()[0]["id"], row["id"])
        self.assertEqual(self.events.since(0), [])

    def test_desktop_clear_announces_only_after_success_and_disconnects(self):
        account = active_account(self.host)
        hold = self.guard.protect(account, "map", 100000)
        with patch("src.super_queue.shiny.atomic_write", side_effect=OSError), self.assertRaises(OSError):
            self.guard.clear(account, expected=hold)
        self.assertEqual(self.events.since(0), [])
        self.assertTrue(self.guard.clear(account, expected=hold))
        (event,) = self.events.since(0)
        self.assertEqual((event["kind"], event["account"]), ("shiny_clear", account_tag(account)))
        self.events.close()
        self.guard.protect(account, "map", 100000)
        self.assertTrue(self.guard.clear(account))
        self.assertEqual(self.events.since(event["seq"]), [])

    def test_restarted_bridge_keeps_timestamp_and_identifier_but_no_image_sequence(self):
        self.events.notification(self.notice(), frames=self.frame)
        (row,) = self.events.holds()
        self.assertIsNotNone(row["timestamp"])
        self.assertEqual(row["seq"], 1)
        self.events.close()
        restored = self.listen(ShinyGuard(self.guard.path))
        self.assertEqual(restored.holds(), [{**row, "seq": None}])
        data = json.loads(self.guard.path.read_bytes())
        data["accounts"][active_account(self.host)].pop("timestamp")
        self.guard.path.write_text(json.dumps(data), encoding="utf-8")
        cold = self.listen(ShinyGuard(self.guard.path))
        self.assertEqual(cold.holds(), [{**row, "seq": None, "timestamp": None}])

    def test_masking_protects_both_images_and_keeps_source_frames_intact(self):
        def mask(image):
            image[-40:, :40] = 0
            return image

        self.app.config["screenshot_processor"] = mask
        frame = np.full((180, 320, 3), 255, np.uint8)
        self.events.notification(self.notice(), frames=self.frame)
        self.events.notification("error", error=True)
        self.events.screenshot(frame, "error/error_DailyTask_ValueError")
        self.assertIsNone(self.events.image(2))
        self.events.screenshot(frame, "error/error_SuperQueueTask_ValueError")
        for seq in (1, 2):
            with Image.open(io.BytesIO(self.events.image(seq))) as image:
                pixels = np.asarray(image)
                self.assertLess(pixels[170, 10].max(), 5)
                self.assertGreater(pixels[20, 300, 0], 240)
        self.assertEqual(self.frame.getpixel((10, 170)), (255, 0, 0))
        self.assertEqual(frame.min(), 255)
        self.assertEqual(self.events.latest()["kind"], "error")

    def test_masking_failure_only_sends_text(self):
        self.app.config["screenshot_processor"] = Mock(side_effect=RuntimeError("private"))
        with self.assertLogs("src.remote.events", level="WARNING"):
            self.events.notification(self.notice("stop"), frames=self.frame)
        self.assertFalse(self.events.latest()["has_image"])
        self.assertIsNone(self.events.image(1))
        self.assertIsNone(self.events.holds()[0]["seq"])

    def test_registered_names_are_hidden_in_status_and_delayed_notifications(self):
        uid = "acc_00000000000b"
        registry = {
            uid: {"username": "BobExample"},
            "acc_00000000000c": {"username": "小明"},
            "acc_00000000000d": {"username": "AB"},
        }
        accounts = {"account_registry": registry, "inactive_account_ids": {"OldExample": "acc_00000000000a"}}
        self.accounts.write_text(json.dumps(accounts), encoding="utf-8")
        bind_session(self.executor, uid)
        row = Member("route", "first", label="Preparing BobExample")
        plan = Plan((row,), production=False)
        self.host.info = {"路线": "OldExample 正在运行", "轮次": 4, "详情": "正在为小明和AB准备 TABLE"}
        self.host.pending_plan = plan
        self.assertEqual(progress(self.host)["路线"], "[已隐藏] 正在运行")
        self.assertEqual(progress(self.host)["详情"], "正在为[已隐藏]和[已隐藏]准备 TABLE")
        self.host.pending_plan = None
        self.host.environment = QueueEnvironment(AccountScope(uid, "BobExample"))
        self.host._queue = Scheduler(State(plan))
        self.host.queue_context = MemberSession(self.host, self.host.queue, self.host.queue.acquire(row.id, 1))
        self.assertEqual(progress(self.host, self.host)["当前成员"], "Preparing [已隐藏]")
        hold = self.guard.protect(uid, "map", 100000)
        notice = shiny_notice(self.host, f"BobExample OldExample {uid}", hold=hold, account=uid)
        self.host.queue_context = None
        self.host.snapshot = self.host.queue.state
        self.host.environment = None
        self.host._queue = None
        bind_session(self.executor, "")
        self.events.notification(f"BobExample OldExample {uid}", error=True, frames=self.frame)
        self.host.snapshot = None
        self.host.info.clear()
        self.events.notification(notice, frames=self.frame)
        error, freeze = self.events.since(0)
        self.assertEqual(freeze["account"], account_tag(uid))
        self.assertEqual(freeze["info"]["当前成员"], "Preparing [已隐藏]")
        self.assertEqual(error["info"]["轮次"], "4")
        for payload in (error, freeze):
            for value in ("BobExample", "OldExample", uid, "小明", "和AB准备"):
                self.assertNotIn(value, json.dumps(payload, ensure_ascii=False))

    def test_registry_error_hides_labels_but_preserves_protection_and_notifications(self):
        bind_session(self.executor, "idB")
        self.host.info["路线"] = "Preparing BobExample"
        with patch("src.remote.events.read_account_snapshot", side_effect=OSError("registry unavailable")):
            self.assertNotIn("BobExample", json.dumps(progress(self.host)))
            hold = self.guard.protect("idB", "stop", 100000)
            notice = shiny_notice(self.host, "BobExample idB", hold=hold, account="idB")
            self.events.notification(notice, frames=self.frame)
            self.events.notification("BobExample idB", error=True, frames=self.frame)
        events = self.events.since(0)
        self.assertEqual([event["kind"] for event in events], ["shiny", "error"])
        self.assertNotIn("BobExample", json.dumps(events))
        self.assertNotIn("idB", json.dumps(events))
        self.assertTrue(self.guard.stopped("idB"))

    def test_no_login_paths_credentials_or_identifiers_in_progress_or_errors(self):
        self.host.current_user = "user-hidden"
        self.host.info.update(
            {
                "账户": "private-player",
                "登录凭据": "my-password",
                "token": "short-key",
                "路线": r"F:\users\user-hidden\some folder\private",
                "标识": "/home/abc/private.txt",
                "secret": "test",
                "进度": "user-hidden 2/6",
            }
        )
        self.events.notification(
            "user-hidden private-player {password}", params={"password": "hidden-value"}, error=True
        )
        result = json.dumps([self.events.latest(), progress(self.host)])
        for value in (
            "user-hidden",
            "private-player",
            "my-password",
            "short-key",
            "some folder",
            "/home",
            "hidden-value",
        ):
            self.assertNotIn(value, result)
        self.assertIn("2/6", result)
        for message in ("Bearer abc", "bob@example.org", r"\\fileserver\private", "token=1234", "acc_15e8dd94522d"):
            self.assertEqual(safe_text(message), "[已隐藏]")
        self.assertEqual(safe_text("first\nline"), "first line")
