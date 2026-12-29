import asyncio
import hashlib
import hmac
import io
import os
import sqlite3
import tempfile
import unittest
from decimal import Decimal
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode

import httpx
from starlette.requests import Request as StarletteRequest

os.environ.setdefault("FLASK_SECRET_KEY", "isolated-test-key-012345678901234567890123456789")
os.environ.setdefault("AWS_EC2_METADATA_DISABLED", "true")

import app
import offerwall_gg_service as offerwall
import points_service


SECRET = "isolated-test-secret-never-for-production"
SETTINGS = offerwall.Settings(
    secret_key=SECRET,
    currency_units_per_usd=Decimal("1"),
    points_per_usd=Decimal("100"),
    max_currency_amount=Decimal("100000"),
)


def signed_fields(user_ref, transaction_id, amount, status="credited", test="0"):
    signed = f"{user_ref}:{transaction_id}:{amount}".encode("utf-8")
    signature = hmac.new(SECRET.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return {
        "userId": user_ref,
        "transactionId": transaction_id,
        "currencyAmount": amount,
        "status": status,
        "test": test,
        "signature": signature,
    }


class OfferwallGGTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.offerwall_env_patch = patch.dict(os.environ, {
            "OFFERWALL_GG_ENVIRONMENT": "test",
            "OFFERWALL_GG_POSTBACK_SECRET": SECRET,
            "OFFERWALL_GG_CURRENCY_UNITS_PER_USD": "1",
            "OFFERWALL_GG_POINTS_PER_USD": "100",
            "OFFERWALL_GG_MAX_CURRENCY_AMOUNT": "100000",
            "OFFERWALL_GG_PRODUCTION_DB_PATH": str(Path(self.tmp.name) / "production.sqlite3"),
            "OFFERWALL_GG_TEST_DB_PATH": str(Path(self.tmp.name) / "offerwall-test.sqlite3"),
            "OFFERWALL_GG_OTHER_SECRET_SHA256": hashlib.sha256(
                b"different-test-environment-secret"
            ).hexdigest(),
        })
        self.offerwall_env_patch.start()
        # Rebuild middleware per test so rate-limit budgets do not leak between tests.
        app.app.middleware_stack = None
        # The app module owns process-wide asyncio locks. IsolatedAsyncioTestCase
        # creates a new loop per test, so install a fresh lock before each DB.
        app._db_lock = app.SQLiteWriteLock()
        app._db_init_lock = asyncio.Lock()
        points_service.init(app._get_db_conn, app._db_lock)
        self.path_patch = patch.object(
            app, "SQLITE_DB_PATH", str(Path(self.tmp.name) / "offerwall-test.sqlite3")
        )
        self.path_patch.start()
        if app._db_conn is not None:
            await app._db_conn.close()
        app._db_conn = None
        app._db_runtime_ready = False
        conn = await app._get_db_conn()
        # Minimal production-compatible schema for the enabled BAN middleware.
        # Do not bypass the middleware in HTTP tests: its normal read path uses
        # each of these columns/tables before dispatching the callback route.
        await conn.executescript("""
            CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT, public_id TEXT);
            CREATE TABLE banned_ips (ip_address TEXT PRIMARY KEY);
            CREATE TABLE banned_tokens (token TEXT PRIMARY KEY, reason TEXT, banned_at TEXT);
            CREATE TABLE banned_devices (
                ip_key TEXT NOT NULL, device_hash TEXT NOT NULL, reason TEXT, banned_at TEXT,
                PRIMARY KEY (ip_key, device_hash)
            );
            CREATE TABLE banned_fps (fp TEXT PRIMARY KEY, reason TEXT, banned_at TEXT);
            CREATE TABLE banned_members (
                public_id TEXT PRIMARY KEY, reason TEXT, banned_at TEXT
            );
            CREATE TABLE replies (
                id INTEGER PRIMARY KEY, fp TEXT, visitor_token TEXT
            );
            CREATE INDEX idx_banned_devices_ip_hash ON banned_devices(ip_key, device_hash);
            CREATE INDEX idx_replies_fp_visitor_token ON replies(fp, visitor_token);
        """)
        await points_service.ensure_schema()
        await conn.executemany(
            "INSERT INTO users (id, username, points) VALUES (?, ?, ?)",
            [(1, "A", 0), (2, "B", 0), (3, "C", 0), (4, "D", 0)],
        )
        await conn.commit()
        await offerwall.ensure_schema()
        self.refs = {user_id: await offerwall.get_or_create_user_ref(user_id) for user_id in (1, 2, 3)}

    async def asyncTearDown(self):
        app._db_runtime_ready = False
        if app._db_conn is not None:
            await app._db_conn.close()
        app._db_conn = None
        self.path_patch.stop()
        self.offerwall_env_patch.stop()
        self.tmp.cleanup()

    async def row(self, sql, params=()):
        conn = await app._get_db_conn()
        async with app._db_lock:
            cur = await conn.execute(sql, params)
            row = await cur.fetchone()
            await cur.close()
        return dict(row) if row else None

    async def request_callback(self, fields, content_type="application/x-www-form-urlencoded", query=""):
        headers = {"content-type": content_type}
        body = urlencode(fields).encode("utf-8")
        transport = httpx.ASGITransport(app=app.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://isolated.test") as client:
            return await client.post(
                "/api/postbacks/offerwall-gg" + ("?" + query if query else ""),
                content=body,
                headers=headers,
            )

    async def request_callback_direct(self, fields, content_type="application/x-www-form-urlencoded"):
        body = urlencode(fields).encode("utf-8")
        body_chunks = [body]

        async def receive():
            if body_chunks:
                return {"type": "http.request", "body": body_chunks.pop(0), "more_body": False}
            return {"type": "http.disconnect"}

        scope = {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/postbacks/offerwall-gg",
            "raw_path": b"/api/postbacks/offerwall-gg",
            "query_string": b"",
            "headers": [(b"content-type", content_type.encode("ascii"))],
            "server": ("isolated.test", 80),
            "client": ("127.0.0.1", 1),
            "root_path": "",
        }
        return await app.offerwall_gg_postback(StarletteRequest(scope, receive))

    async def test_schema_and_stable_opaque_user_reference(self):
        first = self.refs[1]
        second = await offerwall.get_or_create_user_ref(1)
        self.assertEqual(first, second)
        self.assertNotEqual(first, "1")
        self.assertGreaterEqual(len(first), 16)
        self.assertEqual(await offerwall.get_or_create_user_ref(2), self.refs[2])
        conn = await app._get_db_conn()
        rows = await (await conn.execute("PRAGMA table_info(offerwall_transactions)")).fetchall()
        self.assertIn("unrecovered_points", {row[1] for row in rows})
        indexes = await (await conn.execute("PRAGMA index_list(offerwall_events)")).fetchall()
        self.assertTrue(any("sqlite_autoindex_offerwall_events" in row[1] for row in indexes))

    async def test_runtime_environment_validation_fails_closed(self):
        base = {
            "OFFERWALL_GG_ENVIRONMENT": "test",
            "OFFERWALL_GG_POSTBACK_SECRET": SECRET,
            "OFFERWALL_GG_CURRENCY_UNITS_PER_USD": "1",
            "OFFERWALL_GG_POINTS_PER_USD": "100",
            "OFFERWALL_GG_MAX_CURRENCY_AMOUNT": "100000",
            "OFFERWALL_GG_PRODUCTION_DB_PATH": str(Path(self.tmp.name) / "production.sqlite3"),
            "OFFERWALL_GG_TEST_DB_PATH": str(Path(self.tmp.name) / "offerwall-test.sqlite3"),
            "OFFERWALL_GG_OTHER_SECRET_SHA256": hashlib.sha256(b"other-secret").hexdigest(),
        }
        active_db = str(Path(self.tmp.name) / "offerwall-test.sqlite3")
        offerwall.validate_runtime_environment(active_db)  # setup config is valid
        cases = [
            ({"OFFERWALL_GG_POSTBACK_SECRET": ""}, "secret"),
            ({"OFFERWALL_GG_CURRENCY_UNITS_PER_USD": "bad"}, "conversion"),
            ({"OFFERWALL_GG_ENVIRONMENT": ""}, "mode"),
            ({"OFFERWALL_GG_TEST_DB_PATH": base["OFFERWALL_GG_PRODUCTION_DB_PATH"]}, "same db"),
            ({"OFFERWALL_GG_OTHER_SECRET_SHA256": hashlib.sha256(SECRET.encode()).hexdigest()}, "same secret"),
        ]
        for changes, label in cases:
            with self.subTest(label=label), patch.dict(os.environ, base | changes, clear=True):
                with self.assertRaises(RuntimeError):
                    offerwall.validate_runtime_environment(active_db)
        with patch.dict(os.environ, base, clear=True):
            with self.assertRaises(RuntimeError):
                offerwall.validate_runtime_environment(str(Path(self.tmp.name) / "production.sqlite3"))

    async def test_signature_uses_exact_original_amount_text(self):
        fields = signed_fields(self.refs[1], "tx-exact", "1.2300")
        parsed = offerwall.verify_and_parse(fields, SECRET)
        self.assertEqual(parsed["currency_amount_scaled"], 12300)
        altered = dict(fields, currencyAmount="1.23")
        with self.assertRaises(offerwall.InvalidPostback):
            offerwall.verify_and_parse(altered, SECRET)

    async def test_credit_duplicate_and_concurrent_duplicate_are_idempotent(self):
        fields = signed_fields(self.refs[1], "tx-credit", "1.2300")
        results = await asyncio.gather(*[
            offerwall.process_postback(fields, SETTINGS) for _ in range(8)
        ])
        self.assertEqual(await points_service.get_balance(1), 123)
        history = await self.row(
            "SELECT COUNT(*) AS n FROM point_history WHERE idempotency_key = ?",
            ["offerwall_gg:credit:tx-credit"],
        )
        event = await self.row(
            "SELECT COUNT(*) AS n FROM offerwall_events WHERE transaction_id = ?", ["tx-credit"]
        )
        tx = await self.row(
            "SELECT state, calculated_points, actual_credited_points FROM offerwall_transactions "
            "WHERE transaction_id = ?", ["tx-credit"]
        )
        self.assertEqual(history["n"], 1)
        self.assertEqual(event["n"], 1)
        self.assertEqual(tx, {"state": "credited", "calculated_points": 123, "actual_credited_points": 123})
        self.assertTrue(any(result["duplicate"] for result in results))

    async def test_reversal_debits_only_available_balance_and_records_shortfall(self):
        credit = signed_fields(self.refs[1], "tx-short", "10.0000")
        await offerwall.process_postback(credit, SETTINGS)
        await points_service.add_points(1, -700, "test_spend", idempotency_key="test:spend-short")
        reversal = signed_fields(self.refs[1], "tx-short", "-10.0000", status="reversed")
        results = await asyncio.gather(*[
            offerwall.process_postback(reversal, SETTINGS) for _ in range(4)
        ])
        self.assertEqual(await points_service.get_balance(1), 0)
        tx = await self.row(
            "SELECT state, actual_credited_points, actual_reversed_points, unrecovered_points "
            "FROM offerwall_transactions WHERE transaction_id = ?", ["tx-short"]
        )
        self.assertEqual(tx, {
            "state": "reversed", "actual_credited_points": 1000,
            "actual_reversed_points": 300, "unrecovered_points": 700,
        })
        self.assertTrue(any(result["duplicate"] for result in results))
        self.assertEqual(await points_service.count_history(1), 3)

    async def test_full_reversal_debits_original_award_once(self):
        await offerwall.process_postback(
            signed_fields(self.refs[1], "tx-full-reversal", "2.0000"), SETTINGS
        )
        reversal = signed_fields(
            self.refs[1], "tx-full-reversal", "-2.0000", status="reversed"
        )
        results = await asyncio.gather(*[
            offerwall.process_postback(reversal, SETTINGS) for _ in range(5)
        ])
        self.assertEqual(await points_service.get_balance(1), 0)
        tx = await self.row(
            "SELECT state, actual_credited_points, actual_reversed_points, unrecovered_points "
            "FROM offerwall_transactions WHERE transaction_id = ?", ["tx-full-reversal"]
        )
        self.assertEqual(tx, {
            "state": "reversed", "actual_credited_points": 200,
            "actual_reversed_points": 200, "unrecovered_points": 0,
        })
        self.assertTrue(any(item["duplicate"] for item in results))

    async def test_reversal_first_then_matching_credit_never_pays(self):
        reversal = signed_fields(self.refs[2], "tx-reverse-first", "-2.5000", status="reversed")
        first = await offerwall.process_postback(reversal, SETTINGS)
        self.assertEqual(first["state"], "pending_reversal")
        credit = signed_fields(self.refs[2], "tx-reverse-first", "2.5000")
        second = await offerwall.process_postback(credit, SETTINGS)
        self.assertEqual(second["state"], "reversed_before_credit")
        self.assertEqual(await points_service.get_balance(2), 0)
        tx = await self.row(
            "SELECT state, calculated_points, actual_credited_points, actual_reversed_points "
            "FROM offerwall_transactions WHERE transaction_id = ?", ["tx-reverse-first"]
        )
        self.assertEqual(tx, {
            "state": "reversed_before_credit", "calculated_points": 250,
            "actual_credited_points": 0, "actual_reversed_points": 0,
        })

    async def test_reversal_amount_mismatch_is_quarantined_without_debit(self):
        await offerwall.process_postback(signed_fields(self.refs[1], "tx-mismatch", "2.0000"), SETTINGS)
        result = await offerwall.process_postback(
            signed_fields(self.refs[1], "tx-mismatch", "-1.0000", status="reversed"), SETTINGS
        )
        self.assertEqual(result["state"], "manual_review_amount_mismatch")
        self.assertEqual(await points_service.get_balance(1), 200)
        tx = await self.row(
            "SELECT state, actual_reversed_points FROM offerwall_transactions WHERE transaction_id = ?",
            ["tx-mismatch"],
        )
        self.assertEqual(tx, {"state": "manual_review", "actual_reversed_points": 0})

    async def test_unmatched_user_is_persisted_and_retry_can_resolve_existing_mapping(self):
        missing_ref = "unmatched_user_ref_0123456789"
        fields = signed_fields(missing_ref, "tx-unmatched", "3.0000")
        first = await offerwall.process_postback(fields, SETTINGS)
        self.assertEqual(first["state"], "unmatched_credit")
        tx = await self.row(
            "SELECT state, user_id FROM offerwall_transactions WHERE transaction_id = ?", ["tx-unmatched"]
        )
        self.assertEqual(tx, {"state": "unmatched_credit", "user_id": None})
        conn = await app._get_db_conn()
        async with points_service.transaction() as conn:
            await conn.execute(
                "INSERT INTO offerwall_user_refs(provider, user_ref, user_id) VALUES (?, ?, ?)",
                [offerwall.PROVIDER, missing_ref, 4],
            )
        retry = await offerwall.process_postback(fields, SETTINGS)
        self.assertEqual(retry["state"], "credited")
        self.assertEqual(await points_service.get_balance(4), 300)
        retry_again = await offerwall.process_postback(fields, SETTINGS)
        self.assertTrue(retry_again["duplicate"])
        self.assertEqual(await points_service.get_balance(4), 300)

    async def test_test_flag_never_changes_balance_for_member_reference(self):
        test = signed_fields(self.refs[1], "tx-test-unsigned", "9.0000", test="1")
        outcome = await offerwall.process_postback(test, SETTINGS)
        self.assertEqual(outcome["state"], "test_ignored")
        self.assertEqual(await points_service.get_balance(1), 0)
        self.assertEqual(await points_service.count_history(1), 0)
        for table in ("offerwall_transactions", "offerwall_events"):
            self.assertEqual(await self.row(f"SELECT COUNT(*) AS n FROM {table}"), {"n": 0})

        # A test callback must not consume the transaction id.
        credited = await offerwall.process_postback(dict(test, test="0"), SETTINGS)
        self.assertEqual(credited["state"], "credited")
        self.assertEqual(await points_service.get_balance(1), 900)

    async def test_tampered_test_flag_leaves_receipt_and_real_delivery_still_applies(self):
        credit = signed_fields(self.refs[1], "tx-tampered", "4.0000")
        reversal = signed_fields(self.refs[1], "tx-tampered", "-4.0000", status="reversed")
        count = "SELECT COUNT(*) AS n FROM offerwall_test_receipts"

        # Only the altered copy arrives: nothing is paid, but it is traceable.
        for _ in range(2):
            await offerwall.process_postback(dict(credit, test="1"), SETTINGS)
        self.assertEqual(await points_service.get_balance(1), 0)
        self.assertEqual(await self.row(count), {"n": 1})
        receipt = await self.row("SELECT * FROM offerwall_test_receipts")
        self.assertEqual(
            (receipt["transaction_id"], receipt["status"], receipt["user_ref"],
             receipt["currency_amount_text"]),
            ("tx-tampered", "credited", self.refs[1], "4.0000"),
        )

        # The genuine delivery is not blocked or sent to manual review.
        self.assertEqual((await offerwall.process_postback(credit, SETTINGS))["state"], "credited")
        await offerwall.process_postback(dict(reversal, test="1"), SETTINGS)
        self.assertEqual(await points_service.get_balance(1), 400)
        self.assertEqual((await offerwall.process_postback(reversal, SETTINGS))["state"], "reversed")
        self.assertEqual(await points_service.get_balance(1), 0)
        self.assertEqual(await self.row(count), {"n": 2})

    async def test_receipt_table_is_added_to_existing_database_without_data_loss(self):
        credit = signed_fields(self.refs[1], "tx-upgrade", "1.0000")
        await offerwall.process_postback(credit, SETTINGS)
        conn = await app._get_db_conn()
        await conn.execute("DROP TABLE offerwall_test_receipts")
        await conn.commit()

        await offerwall.ensure_schema()
        await offerwall.ensure_schema()

        self.assertEqual(await self.row("SELECT COUNT(*) AS n FROM offerwall_test_receipts"), {"n": 0})
        self.assertEqual(await self.row("SELECT COUNT(*) AS n FROM offerwall_events"), {"n": 1})
        self.assertEqual(await points_service.get_balance(1), 100)

    async def test_http_receipt_write_failure_returns_503_and_retry_succeeds(self):
        test = signed_fields(self.refs[1], "tx-receipt-fail", "1.0000", test="1")
        conn = await app._get_db_conn()
        await conn.execute(
            "CREATE TRIGGER fail_receipt BEFORE INSERT ON offerwall_test_receipts "
            "BEGIN SELECT RAISE(ABORT, 'forced'); END"
        )
        await conn.commit()
        self.assertEqual((await self.request_callback(test)).status_code, 503)

        await conn.execute("DROP TRIGGER fail_receipt")
        await conn.commit()
        self.assertEqual((await self.request_callback(test)).status_code, 200)
        self.assertEqual(await self.row("SELECT COUNT(*) AS n FROM offerwall_test_receipts"), {"n": 1})
        self.assertEqual(await points_service.count_history(1), 0)

    async def test_concurrent_duplicate_test_callbacks_keep_one_receipt(self):
        test = signed_fields(self.refs[1], "tx-receipt-race", "1.0000", test="1")
        await asyncio.gather(*(offerwall.process_postback(test, SETTINGS) for _ in range(10)))
        self.assertEqual(await self.row("SELECT COUNT(*) AS n FROM offerwall_test_receipts"), {"n": 1})

    async def test_expired_test_receipts_are_purged(self):
        conn = await app._get_db_conn()
        for transaction_id, age in (("tx-old", "-181 days"), ("tx-recent", "-179 days")):
            await conn.execute(
                "INSERT INTO offerwall_test_receipts VALUES "
                "('offerwall_gg', ?, 'credited', 'ref', '1', datetime('now', ?))",
                [transaction_id, age],
            )
        await conn.commit()
        await offerwall.ensure_schema()
        self.assertIsNone(await self.row(
            "SELECT 1 AS ok FROM offerwall_test_receipts WHERE transaction_id = 'tx-old'"
        ))
        self.assertEqual(await self.row("SELECT COUNT(*) AS n FROM offerwall_test_receipts"), {"n": 1})

    async def delete_user_and_reuse_id(self, user_id):
        conn = await app._get_db_conn()
        await conn.execute("DELETE FROM users WHERE id = ?", [user_id])
        await conn.execute(
            "INSERT INTO users (id, username, points) VALUES (?, 'newcomer', 1000)", [user_id]
        )
        await conn.commit()

    async def test_reused_member_id_never_inherits_reference_credit_or_reversal(self):
        conn = await app._get_db_conn()
        await conn.execute("DELETE FROM users WHERE id = 4")
        await conn.commit()
        paid = signed_fields(self.refs[3], "tx-before-delete", "2.0000")
        await offerwall.process_postback(paid, SETTINGS)
        await self.delete_user_and_reuse_id(3)

        late = signed_fields(self.refs[3], "tx-after-delete", "5.0000")
        self.assertEqual((await offerwall.process_postback(late, SETTINGS))["state"], "unmatched_credit")
        reversal = signed_fields(self.refs[3], "tx-before-delete", "-2.0000", status="reversed")
        self.assertEqual((await offerwall.process_postback(reversal, SETTINGS))["state"], "unmatched_reversed")

        self.assertEqual(await points_service.get_balance(3), 1000)
        self.assertNotEqual(await offerwall.get_or_create_user_ref(3), self.refs[3])

    async def test_existing_orphan_references_are_cleared_before_id_reuse(self):
        await offerwall.process_postback(
            signed_fields(self.refs[3], "tx-orphan", "2.0000"), SETTINGS
        )
        conn = await app._get_db_conn()
        # State of a database written by the previous version: no trigger yet.
        await conn.execute("DROP TRIGGER IF EXISTS offerwall_forget_deleted_user")
        await conn.execute("DELETE FROM users WHERE id = 3")
        await conn.commit()

        await offerwall.ensure_schema()

        self.assertIsNone(await self.row("SELECT 1 AS ok FROM offerwall_user_refs WHERE user_id = 3"))
        self.assertEqual(
            await self.row("SELECT user_id FROM offerwall_transactions WHERE transaction_id = 'tx-orphan'"),
            {"user_id": None},
        )

    async def test_receipt_purge_is_bounded_per_call(self):
        conn = await app._get_db_conn()
        await conn.executemany(
            "INSERT INTO offerwall_test_receipts VALUES "
            "('offerwall_gg', ?, 'credited', 'ref', '1', datetime('now', '-200 days'))",
            [(f"tx-bulk-{i}",) for i in range(1200)],
        )
        await conn.commit()
        count = "SELECT COUNT(*) AS n FROM offerwall_test_receipts"
        for remaining in (700, 200, 0):
            await offerwall.ensure_schema()
            self.assertEqual(await self.row(count), {"n": remaining})

    async def test_schema_initialization_without_users_table_still_succeeds(self):
        conn = await app._get_db_conn()
        await conn.execute("DROP TRIGGER IF EXISTS offerwall_forget_deleted_user")
        await conn.execute("DROP TABLE users")
        await conn.commit()
        await offerwall.ensure_schema()

    async def test_http_full_stack_credit_reversal_and_test_notifications(self):
        credit = signed_fields(self.refs[1], "tx-http-flow", "2.5000")
        reversal = signed_fields(self.refs[1], "tx-http-flow", "-2.5000", status="reversed")
        steps = (
            (dict(credit, test="1"), 0, 0),
            (credit, 250, 1),
            (credit, 250, 1),
            (dict(reversal, test="1"), 250, 1),
            (reversal, 0, 2),
            (reversal, 0, 2),
            (credit, 0, 2),
        )
        for fields, balance, history in steps:
            response = await self.request_callback(fields)
            self.assertEqual((response.status_code, response.text), (200, "OK"))
            self.assertEqual(await points_service.get_balance(1), balance)
            self.assertEqual(await points_service.count_history(1), history)

    async def test_http_short_dashboard_test_ref_is_accepted_without_database_writes(self):
        fields = signed_fields("dashboard", "tx-http-short-test", "2.5000", test="1")
        fields.update({"goalId": "", "offerName": "日本語のテスト案件", "timestamp": "1756588800"})
        before_transactions = await self.row("SELECT COUNT(*) AS n FROM offerwall_transactions")
        before_events = await self.row("SELECT COUNT(*) AS n FROM offerwall_events")
        first = await self.request_callback_direct(fields)
        second = await self.request_callback_direct(fields)

        self.assertEqual((first.status_code, first.body), (200, b"OK"))
        self.assertEqual((second.status_code, second.body), (200, b"OK"))
        self.assertEqual(await points_service.get_balance(1), 0)
        self.assertEqual(await points_service.count_history(1), 0)
        self.assertEqual(await self.row("SELECT COUNT(*) AS n FROM offerwall_transactions"), before_transactions)
        self.assertEqual(await self.row("SELECT COUNT(*) AS n FROM offerwall_events"), before_events)

    async def test_short_user_ref_needs_valid_signature_and_test_flag(self):
        invalid_signature = signed_fields("dashboard", "tx-short-bad-signature", "1.0000", test="1")
        invalid_signature["signature"] = "0" * 64
        response = await self.request_callback_direct(invalid_signature)
        self.assertEqual((response.status_code, response.body), (403, b"invalid callback"))

        ordinary = signed_fields("dashboard", "tx-short-ordinary", "1.0000", test="0")
        response = await self.request_callback_direct(ordinary)
        self.assertEqual((response.status_code, response.body), (400, b"invalid callback"))

        missing_test = signed_fields("dashboard", "tx-short-no-test", "1.0000", test="0")
        missing_test.pop("test")
        response = await self.request_callback_direct(missing_test)
        self.assertEqual((response.status_code, response.body), (400, b"invalid callback"))

        for transaction_id in ("tx-short-ordinary", "tx-short-no-test", "tx-short-bad-signature"):
            self.assertIsNone(await self.row(
                "SELECT id FROM offerwall_transactions WHERE transaction_id = ?", [transaction_id]
            ))
            self.assertIsNone(await self.row(
                "SELECT id FROM offerwall_events WHERE transaction_id = ?", [transaction_id]
            ))
        self.assertEqual(await points_service.get_balance(1), 0)
        self.assertEqual(await points_service.count_history(1), 0)

    async def test_http_test_flag_with_bad_signature_is_rejected(self):
        fields = signed_fields(self.refs[1], "tx-long-test", "3.0000", test="1")
        fields["signature"] = "0" * 64
        response = await self.request_callback(fields)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(await points_service.count_history(1), 0)

    async def test_normal_user_ref_length_boundaries_remain_accepted(self):
        for user_ref, transaction_id in (("A" * 16, "tx-ref-min-16"), ("B" * 128, "tx-ref-max-128")):
            fields = signed_fields(user_ref, transaction_id, "1.0000", test="0")
            result = await offerwall.process_postback(fields, SETTINGS)
            self.assertEqual(result["state"], "unmatched_credit")

    async def test_test_short_user_ref_rejects_bad_charset_and_overlength(self):
        cases = (
            ("bad!ref", "tx-short-bad-char"),
            ("L" * 129, "tx-short-too-long"),
        )
        for user_ref, transaction_id in cases:
            with self.subTest(transaction_id=transaction_id):
                fields = signed_fields(user_ref, transaction_id, "1.0000", test="1")
                response = await self.request_callback_direct(fields)
                self.assertEqual((response.status_code, response.body), (400, b"invalid callback"))
        for _user_ref, transaction_id in cases:
            self.assertIsNone(await self.row(
                "SELECT id FROM offerwall_transactions WHERE transaction_id = ?", [transaction_id]
            ))
            self.assertIsNone(await self.row(
                "SELECT id FROM offerwall_events WHERE transaction_id = ?", [transaction_id]
            ))
        self.assertEqual(await points_service.get_balance(1), 0)
        self.assertEqual(await points_service.count_history(1), 0)

    async def test_http_rejects_malformed_form_boundaries(self):
        transport = httpx.ASGITransport(app=app.app)
        cases = [
            (b"userId=%ZZ", "invalid_encoding"),
            (b"userId", "invalid_form"),
            (b"userId=&transactionId=tx", "missing_required_field"),
        ]
        for body, _reason in cases:
            with self.subTest(reason=_reason):
                async with httpx.AsyncClient(transport=transport, base_url="http://isolated.test") as client:
                    response = await client.post(
                        "/api/postbacks/offerwall-gg", content=body,
                        headers={"content-type": "application/x-www-form-urlencoded"},
                    )
                self.assertEqual((response.status_code, response.text), (400, "invalid callback"))

    async def test_invalid_postback_log_is_allowlisted_and_response_is_unchanged(self):
        fields = signed_fields(self.refs[1], "private-test-transaction", "3.2500")
        fields["status"] = "pending"
        captured = io.StringIO()
        with redirect_stdout(captured):
            response = await self.request_callback(fields)

        self.assertEqual((response.status_code, response.text), (400, "invalid callback"))
        self.assertEqual(captured.getvalue(), "Offerwall.GG postback rejected: invalid_status\n")
        for sensitive in (SECRET, self.refs[1], "private-test-transaction", "3.2500"):
            self.assertNotIn(sensitive, captured.getvalue())

        # Exception text outside the static allowlist must never reach logs.
        transport = httpx.ASGITransport(app=app.app)
        captured = io.StringIO()
        with (
            patch.object(offerwall, "parse_form_body", side_effect=offerwall.InvalidPostback(
                "private-value-must-not-be-logged"
            )),
            redirect_stdout(captured),
        ):
            async with httpx.AsyncClient(transport=transport, base_url="http://isolated.test") as client:
                response = await client.post(
                    "/api/postbacks/offerwall-gg", content=b"ignored",
                    headers={"content-type": "application/x-www-form-urlencoded"},
                )
        self.assertEqual((response.status_code, response.text), (400, "invalid callback"))
        self.assertEqual(captured.getvalue(), "Offerwall.GG postback rejected: invalid_postback\n")

    async def test_invalid_user_ref_diagnostics_are_static_and_once_per_category(self):
        cases = (
            ("short-id", "user_ref_too_short", "diag-short"),
            ("short!bad", "user_ref_too_short_and_invalid_characters", "diag-short-bad"),
            ("A" * 15 + "!", "user_ref_invalid_characters", "diag-bad-char"),
            ("L" * 129, "user_ref_too_long", "diag-too-long"),
        )

        async def call_route_directly(fields):
            body = urlencode(fields).encode("utf-8")
            body_chunks = [body]

            async def receive():
                if body_chunks:
                    return {"type": "http.request", "body": body_chunks.pop(0), "more_body": False}
                return {"type": "http.disconnect"}

            scope = {
                "type": "http",
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": "/api/postbacks/offerwall-gg",
                "raw_path": b"/api/postbacks/offerwall-gg",
                "query_string": b"",
                "headers": [(b"content-type", b"application/x-www-form-urlencoded")],
                "server": ("isolated.test", 80),
                "client": ("127.0.0.1", 1),
                "root_path": "",
            }
            return await app.offerwall_gg_postback(StarletteRequest(scope, receive))

        captured = io.StringIO()
        with (
            patch.object(app, "_OFFERWALL_GG_USER_REF_DIAGNOSTICS_EMITTED", set()),
            redirect_stdout(captured),
        ):
            for user_ref, _category, transaction_id in cases:
                fields = signed_fields(user_ref, transaction_id, "1.0000")
                first = await call_route_directly(fields)
                retry = await call_route_directly(fields)
                self.assertEqual((first.status_code, first.body), (400, b"invalid callback"))
                self.assertEqual((retry.status_code, retry.body), (400, b"invalid callback"))

        output = captured.getvalue()
        diagnostic_lines = [
            line for line in output.splitlines()
            if line.startswith("Offerwall.GG user ref diagnostic: ")
        ]
        self.assertEqual(
            diagnostic_lines,
            [f"Offerwall.GG user ref diagnostic: {category}" for _, category, _ in cases],
        )
        for user_ref, category, transaction_id in cases:
            self.assertEqual(
                output.count(f"Offerwall.GG user ref diagnostic: {category}\n"),
                1,
            )
            self.assertNotIn(user_ref, output)
            self.assertNotIn(transaction_id, output)
        for sensitive in (SECRET, "1.0000"):
            self.assertNotIn(sensitive, output)
        self.assertEqual(
            output.count("Offerwall.GG postback rejected: invalid_user_ref"),
            len(cases) * 2,
        )

    async def test_invalid_postback_reason_log_flushes_without_input_values(self):
        fields = signed_fields(self.refs[1], "tx-flush-check", "3.2500")
        fields["status"] = "pending"
        with patch("builtins.print") as log_print:
            response = await self.request_callback(fields)

        self.assertEqual((response.status_code, response.text), (400, "invalid callback"))
        log_print.assert_called_once_with(
            "Offerwall.GG postback rejected: invalid_status", flush=True
        )
        log_text = str(log_print.call_args)
        for sensitive in (SECRET, self.refs[1], "tx-flush-check", "3.2500"):
            self.assertNotIn(sensitive, log_text)

    async def test_missing_conversion_configuration_persists_pending_then_can_replay(self):
        fields = signed_fields(self.refs[2], "tx-config", "2.0000")
        no_rate = offerwall.Settings(SECRET, None, None, None)
        pending = await offerwall.process_postback(fields, no_rate)
        self.assertEqual(pending["state"], "configuration_pending")
        self.assertEqual(await points_service.get_balance(2), 0)
        applied = await offerwall.process_postback(fields, SETTINGS)
        self.assertEqual(applied["state"], "credited")
        self.assertEqual(await points_service.get_balance(2), 200)

    async def test_zero_point_conversion_is_recorded_without_granting_one(self):
        tiny = offerwall.Settings(SECRET, Decimal("1"), Decimal("0.1"), Decimal("5"))
        fields = signed_fields(self.refs[3], "tx-zero", "0.0001")
        result = await offerwall.process_postback(fields, tiny)
        self.assertEqual(result["state"], "credited_zero")
        self.assertEqual(await points_service.get_balance(3), 0)
        count = await self.row(
            "SELECT COUNT(*) AS n FROM point_history WHERE source = 'offerwall_gg'"
        )
        self.assertEqual(count["n"], 0)

    async def test_database_failure_rolls_back_event_transaction_and_points(self):
        conn = await app._get_db_conn()
        await conn.execute("""
            CREATE TRIGGER fail_offerwall_history BEFORE INSERT ON point_history
            WHEN NEW.source = 'offerwall_gg'
            BEGIN SELECT RAISE(ABORT, 'isolated test failure'); END
        """)
        await conn.commit()
        fields = signed_fields(self.refs[1], "tx-db-fail", "4.0000")
        with self.assertRaises(sqlite3.IntegrityError):
            await offerwall.process_postback(fields, SETTINGS)
        self.assertEqual(await points_service.get_balance(1), 0)
        self.assertIsNone(await self.row(
            "SELECT id FROM offerwall_transactions WHERE transaction_id = ?", ["tx-db-fail"]
        ))
        self.assertIsNone(await self.row(
            "SELECT id FROM offerwall_events WHERE transaction_id = ?", ["tx-db-fail"]
        ))
        self.assertFalse(conn.in_transaction)
        await conn.execute("DROP TRIGGER fail_offerwall_history")
        await conn.commit()
        result = await offerwall.process_postback(fields, SETTINGS)
        self.assertEqual(result["state"], "credited")
        self.assertEqual(await points_service.get_balance(1), 400)

    async def test_http_rejects_bad_content_type_query_and_duplicate_fields(self):
        fields = signed_fields(self.refs[1], "tx-http", "1.0000")
        wrong_type = await self.request_callback(fields, "application/json")
        self.assertEqual(wrong_type.status_code, 400)
        mixed = await self.request_callback(fields, query="test=0")
        self.assertEqual(mixed.status_code, 400)
        duplicate_body = urlencode(fields) + "&userId=" + self.refs[1]
        transport = httpx.ASGITransport(app=app.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://isolated.test") as client:
            duplicate = await client.post(
                "/api/postbacks/offerwall-gg", content=duplicate_body,
                headers={"content-type": "application/x-www-form-urlencoded"},
            )
        self.assertEqual(duplicate.status_code, 400)
        self.assertEqual(await points_service.get_balance(1), 0)

    async def test_http_signature_invalid_decimal_precision_and_sign_mismatch(self):
        bad = signed_fields(self.refs[1], "tx-http-bad", "1.0000")
        bad["signature"] = "0" * 64
        self.assertEqual((await self.request_callback(bad)).status_code, 403)
        too_precise = signed_fields(self.refs[1], "tx-precision", "1.00001")
        self.assertEqual((await self.request_callback(too_precise)).status_code, 400)
        mismatch = signed_fields(self.refs[1], "tx-sign", "-1.0000", status="credited")
        self.assertEqual((await self.request_callback(mismatch)).status_code, 400)
        self.assertEqual(await points_service.get_balance(1), 0)

    async def test_http_rejects_user_and_transaction_id_tampering(self):
        original = signed_fields(self.refs[1], "tx-tamper-original", "1.0000")
        changed_user = dict(original, userId=self.refs[2])
        changed_txid = dict(original, transactionId="tx-tamper-changed")
        self.assertEqual((await self.request_callback(changed_user)).status_code, 403)
        self.assertEqual((await self.request_callback(changed_txid)).status_code, 403)
        self.assertEqual(await points_service.get_balance(1), 0)
        self.assertEqual(await points_service.get_balance(2), 0)

    async def test_http_rejects_signed_invalid_status_and_non_decimal(self):
        invalid_status = signed_fields(self.refs[1], "tx-invalid-status", "1.0000")
        invalid_status["status"] = "pending"
        self.assertEqual((await self.request_callback(invalid_status)).status_code, 400)
        invalid_decimal = signed_fields(self.refs[1], "tx-invalid-decimal", "NaN")
        self.assertEqual((await self.request_callback(invalid_decimal)).status_code, 400)
        bad_test_flag = signed_fields(self.refs[1], "tx-invalid-test", "1.0000", test="2")
        self.assertEqual((await self.request_callback(bad_test_flag)).status_code, 400)
        self.assertEqual(await points_service.get_balance(1), 0)

    async def test_http_returns_503_when_durable_processing_fails(self):
        fields = signed_fields(self.refs[1], "tx-http-db-error", "1.0000")
        with patch.object(offerwall, "process_postback", side_effect=sqlite3.OperationalError(
            "isolated database failure"
        )):
            response = await self.request_callback(fields)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("isolated database failure", response.text)
        self.assertEqual(await points_service.get_balance(1), 0)

    async def test_existing_schema_initialization_is_idempotent_and_preserves_rows(self):
        first_ref = self.refs[1]
        await offerwall.process_postback(
            signed_fields(first_ref, "tx-schema-preserve", "1.0000"), SETTINGS
        )
        await offerwall.ensure_schema()
        self.assertEqual(await points_service.get_balance(1), 100)
        tx = await self.row(
            "SELECT state, actual_credited_points FROM offerwall_transactions "
            "WHERE transaction_id = ?", ["tx-schema-preserve"]
        )
        self.assertEqual(tx, {"state": "credited", "actual_credited_points": 100})
        self.assertEqual(await offerwall.get_or_create_user_ref(1), first_ref)

    async def test_oversized_amount_is_persisted_for_manual_review_without_credit(self):
        fields = signed_fields(self.refs[1], "tx-too-large", "100.0000")
        small_limit = offerwall.Settings(SECRET, Decimal("1"), Decimal("100"), Decimal("10"))
        result = await offerwall.process_postback(fields, small_limit)
        self.assertEqual(result["state"], "manual_review_amount_out_of_range")
        self.assertEqual(await points_service.get_balance(1), 0)

    async def test_transaction_context_rolls_back_before_commit(self):
        conn = await app._get_db_conn()
        with self.assertRaises(RuntimeError):
            async with points_service.transaction() as conn:
                await conn.execute("INSERT INTO offerwall_transactions "
                                   "(provider, transaction_id, user_ref, state) VALUES (?, ?, ?, ?)",
                                   [offerwall.PROVIDER, "tx-abort", self.refs[1], "received"])
                raise RuntimeError("abort")
        self.assertIsNone(await self.row(
            "SELECT id FROM offerwall_transactions WHERE transaction_id = ?", ["tx-abort"]
        ))
        self.assertFalse(conn.in_transaction)


if __name__ == "__main__":
    unittest.main()
