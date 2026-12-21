import asyncio
import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("FLASK_SECRET_KEY", "test-only-123456789012345678901234567890")
os.environ.setdefault("AWS_EC2_METADATA_DISABLED", "true")
import app


class DMCooldownTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.times = patch.object(app, "LAST_DM_TIMES", {})
        self.times.start()
        self.addCleanup(self.times.stop)
        self.request = SimpleNamespace(headers={}, session={"member_username": "test"},
                                       json=AsyncMock(return_value={"content": "hello"}))

    async def test_tiers_failure_and_concurrency(self):
        entered, resume = asyncio.Event(), asyncio.Event()
        async def query(sql, params=None):
            if sql.startswith("INSERT INTO dm_messages"):
                entered.set()
                await resume.wait()
                if fail[0]:
                    raise RuntimeError("test")
            if sql.startswith("SELECT m.id"):
                return [{"id": 1, "created_at": None}]
            return []
        fail = [True]
        with patch.object(app, "_require_member", AsyncMock(return_value=(1, None))), \
             patch.object(app, "_user_id_by_public_id", AsyncMock(return_value=2)), \
             patch.object(app, "can_dm", AsyncMock(return_value=(True, ""))), \
             patch.object(app, "_get_or_create_conversation", AsyncMock(return_value=3)), \
             patch.object(app, "get_member_public_id", AsyncMock(return_value="u1")), \
             patch.object(app, "member_is_seasoned", AsyncMock(return_value=True)) as seasoned, \
             patch.object(app, "execute_query", query), \
             patch.object(app.dm_manager, "send_to_user", AsyncMock()):
            task = asyncio.create_task(app.api_dm_send(self.request, "u2"))
            await entered.wait()
            concurrent = await app.api_dm_send(self.request, "u2")
            self.assertEqual(concurrent.status_code, 409)
            resume.set()
            self.assertEqual((await task).status_code, 500)
            self.assertNotIn(1, app.LAST_DM_TIMES)
            fail[0] = False
            self.assertEqual((await app.api_dm_send(self.request, "u2")).status_code, 200)
            self.assertEqual((await app.api_dm_send(self.request, "u2")).status_code, 429)
            app.LAST_DM_TIMES[1] = time.time() - 1.5
            self.assertEqual((await app.api_dm_send(self.request, "u2")).status_code, 200)
            seasoned.return_value = False
            self.assertEqual((await app.api_dm_send(self.request, "u2")).status_code, 429)
            app.LAST_DM_TIMES[1] = time.time() - 2
            self.assertEqual((await app.api_dm_send(self.request, "u2")).status_code, 429)
            app.LAST_DM_TIMES[1] = time.time() - 3.1
            self.assertEqual((await app.api_dm_send(self.request, "u2")).status_code, 200)
            self.assertFalse(app._DM_SEND_INFLIGHT)
