"""Runs the service against a fake Easee and ntfy. Never contacts the real charger.

uv run python -m unittest test_charge_retry
"""
import asyncio
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

# Set before the settings load, so that the real values in .env are never used
os.environ.update(
    EASEE_EMAIL="fake@example.com",
    EASEE_PASSWORD="fake",
    EASEE_CHARGER_ID="FAKE",
    NTFY_SERVER="https://ntfy.test",
    NTFY_TOPIC="topic",
    NTFY_TOKEN="token",
)

import httpx

import main
import notify
from charge_retry import ChargeRetry
from config import settings

RealClient = httpx.AsyncClient


def ago(minutes: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(minutes=minutes)


class FakeWorld:
    """Easee's cloud, the charger behind it, and ntfy."""

    def __init__(self):
        self.online = True
        self.mode = 2
        self.mode_at = ago(5)
        self.heard_at = ago(5)
        self.starts = 0
        self.stops = 0
        self.works_on_attempt = 1
        self.login_status = 200
        self.status_code = 200
        self.ntfy_failures = 0
        self.sent = []

    def set_mode(self, mode):
        self.mode, self.mode_at, self.heard_at = mode, ago(0), ago(0)

    def handle(self, request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        if host == "ntfy.test":
            if self.ntfy_failures:
                self.ntfy_failures -= 1
                return httpx.Response(500)
            assert request.headers["Authorization"] == "Bearer token"
            self.sent.append(json.loads(request.content))
            return httpx.Response(200)
        assert host == "api.easee.com", f"unexpected request to {request.url}"
        if path == "/api/accounts/login":
            return httpx.Response(self.login_status, json={"accessToken": "t"})
        if path == "/state/FAKE/observations":
            return httpx.Response(self.status_code, json={"observations": [
                {"id": 109, "value": self.mode, "timestamp": self.mode_at.isoformat(), "dataType": 4},
                {"id": 120, "value": 0.0, "timestamp": self.heard_at.isoformat(), "dataType": 3},
                {"id": 250, "value": self.online, "timestamp": ago(0).isoformat(), "dataType": 2},
            ]})
        if path == "/api/chargers/FAKE/commands/start_charging":
            self.starts += 1
            if self.online and self.starts >= self.works_on_attempt:
                self.set_mode(3)
            return httpx.Response(202, json={})
        if path == "/api/chargers/FAKE/commands/stop_charging":
            self.stops += 1
            return httpx.Response(202, json={})
        raise AssertionError(f"unexpected request to {request.url}")


class ChargeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.world = FakeWorld()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = Path(folder.name) / "state.json"
        self.retry = ChargeRetry()
        for patch in (
            mock.patch.object(httpx, "AsyncClient", lambda **kw: RealClient(
                transport=httpx.MockTransport(self.world.handle), **kw)),
            mock.patch.object(main, "charge_retry", self.retry),
            mock.patch.object(notify, "RETRY_DELAYS", (0, 0.05)),
            mock.patch.multiple(settings, state_file=str(self.state), retry_interval_seconds=0.06,
                                check_delay_seconds=0.02, retry_timeout_seconds=5),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    async def asyncTearDown(self):
        await self.retry.shutdown()

    async def call(self, path):
        async with RealClient(transport=httpx.ASGITransport(main.app), base_url="http://test") as client:
            return await client.get(path)

    async def until(self, condition):
        async with asyncio.timeout(3):
            while not condition():
                await asyncio.sleep(0.005)

    async def finished(self):
        await self.until(lambda: not self.retry.running)

    async def test_success_on_first_attempt(self):
        response = await self.call("/start-charge/")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.state.exists())
        await self.finished()
        self.assertEqual(self.world.starts, 1)
        self.assertEqual([m["title"] for m in self.world.sent], ["Car is charging"])
        self.assertFalse(self.state.exists())

    async def test_acknowledged_but_not_started_is_retried(self):
        self.world.works_on_attempt = 3
        await self.call("/start-charge/")
        await self.finished()
        self.assertEqual(self.world.starts, 3)
        self.assertEqual(len(self.world.sent), 1)

    async def test_unplugged_is_an_error(self):
        self.world.mode = 1
        response = await self.call("/start-charge/")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"], "The car is not plugged in")
        self.assertFalse(self.retry.running)
        self.assertEqual((self.world.starts, self.world.sent), (0, []))

    async def test_disconnected_while_offline_is_retried(self):
        self.world.mode, self.world.online = 1, False
        response = await self.call("/start-charge/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("unreachable", response.json()["message"])
        await self.until(lambda: self.world.starts >= 2)
        self.world.online = True
        await self.finished()
        self.assertEqual(self.world.sent[0]["title"], "Car is charging")

    async def test_old_disconnected_is_not_trusted(self):
        self.world.mode, self.world.mode_at, self.world.heard_at = 1, ago(300), ago(60)
        self.assertEqual((await self.call("/start-charge/")).status_code, 200)

    async def test_unplugged_found_while_retrying_stops(self):
        self.world.online = False
        self.world.works_on_attempt = 99
        await self.call("/start-charge/")
        await self.until(lambda: self.world.starts >= 1)
        self.world.set_mode(1)
        self.world.online = True
        await self.finished()
        self.assertEqual(self.world.sent[0]["title"], "Car is not plugged in")

    async def test_old_charging_is_not_success(self):
        for online in (True, False):
            with self.subTest(online=online):
                self.world.mode, self.world.online, self.world.works_on_attempt = 3, online, 99
                self.world.starts = 0
                await self.call("/start-charge/")
                await self.until(lambda: self.world.starts >= 3)
                self.assertEqual(self.world.sent, [])
                await self.retry.cancel()

    async def test_completed_counts_as_done(self):
        self.world.mode, self.world.works_on_attempt = 4, 99
        await self.call("/start-charge/")
        await self.finished()
        self.assertEqual(self.world.sent[0]["title"], "Car has finished charging")

    async def test_timeout_notifies_failure(self):
        self.world.online = False
        settings.retry_timeout_seconds = 0.15
        await self.call("/start-charge/")
        await self.finished()
        self.assertEqual(self.world.sent[0]["title"], "Car is not charging")
        self.assertIn("offline", self.world.sent[0]["message"])
        self.assertFalse(self.state.exists())

    async def test_stop_cancels_retries(self):
        self.world.works_on_attempt = 99
        await self.call("/start-charge/")
        await self.until(lambda: self.world.starts >= 1)
        response = await self.call("/stop-charge/")
        self.assertIn("cancelled", response.json()["message"])
        starts = self.world.starts
        await asyncio.sleep(0.2)
        self.assertEqual((self.world.starts, self.world.stops), (starts, 1))
        self.assertFalse(self.state.exists())

    async def test_second_start_does_not_add_a_loop(self):
        self.world.works_on_attempt = 99
        await self.call("/start-charge/")
        task, deadline = self.retry._task, self.retry._pending.deadline
        response = await self.call("/start-charge/")
        self.assertIn("Already", response.json()["message"])
        self.assertIs(self.retry._task, task)
        self.assertGreater(self.retry._pending.deadline, deadline)

    async def test_start_while_the_last_result_is_being_sent(self):
        self.world.ntfy_failures = 1
        await self.call("/start-charge/")
        await self.until(lambda: self.retry._finishing)
        response = await self.call("/start-charge/")
        self.assertNotIn("Already", response.json()["message"])
        await self.finished()
        await self.until(lambda: len(self.world.sent) == 2)

    async def test_restart_resumes(self):
        self.world.online = False
        await self.call("/start-charge/")
        await self.until(lambda: self.world.starts >= 1)
        await self.retry.shutdown()
        self.assertTrue(self.state.exists())
        self.world.online = True
        self.retry = ChargeRetry()
        self.retry.resume()
        await self.finished()
        self.assertEqual(self.world.sent[0]["title"], "Car is charging")
        self.assertFalse(self.state.exists())

    async def test_damaged_state_file_is_ignored(self):
        for content in ("{", "[]", '{"deadline": "x"}'):
            self.state.write_text(content)
            self.retry.resume()
            self.assertFalse(self.retry.running)

    async def test_unwritable_state_file_still_charges(self):
        settings.state_file = "/nonexistent/state.json"
        await self.call("/start-charge/")
        await self.finished()
        self.assertEqual(self.world.sent[0]["title"], "Car is charging")

    async def test_wrong_password_is_an_error(self):
        self.world.login_status = 401
        self.assertEqual((await self.call("/start-charge/")).status_code, 400)
        self.assertFalse(self.retry.running)

    async def test_easee_outage_is_retried(self):
        self.world.login_status = 503
        self.assertEqual((await self.call("/start-charge/")).status_code, 200)
        self.world.login_status = 200
        await self.finished()
        self.assertEqual(self.world.sent[0]["title"], "Car is charging")

    async def test_unreadable_status_still_sends_start(self):
        self.world.status_code = 429
        await self.call("/start-charge/")
        await self.until(lambda: self.world.starts >= 2)
        self.world.status_code = 200
        await self.finished()
        self.assertEqual(self.world.sent[0]["title"], "Car is charging")


if __name__ == "__main__":
    unittest.main()
