"""Offerwall.GG callback verification and SQLite ledger operations.

This module deliberately does not know about AdGem and does not expose a
manual account-linking endpoint. Unmatched rows remain durable for a future,
staff-authorized reconciliation flow; never link one by display name.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_DOWN, localcontext
from typing import Any, Mapping
from urllib.parse import parse_qsl, urlencode

import aiosqlite

import points_service

PROVIDER = "offerwall_gg"
SCALE = 10_000
MAX_BODY_BYTES = 16_384
MAX_DB_AMOUNT_SCALED = (2**63) - 1
MAX_USER_REF_LENGTH = 128
MAX_TRANSACTION_ID_LENGTH = 64
# test=1 receipts are diagnostics only. Expired rows are removed at startup and
# whenever another test callback arrives; the ledger tables are not affected.
TEST_RECEIPT_KEEP_DAYS = 180
# Upper bound per purge so a backlog never holds the shared write lock for long.
TEST_RECEIPT_PURGE_BATCH = 500
_AMOUNT_RE = re.compile(r"-?[0-9]+(?:\.[0-9]{1,4})?\Z", re.ASCII)
_USER_REF_RE = re.compile(r"[A-Za-z0-9_-]{16,128}\Z", re.ASCII)
_USER_REF_PRE_HMAC_RE = re.compile(r"[A-Za-z0-9_-]{1,128}\Z", re.ASCII)
_TRANSACTION_ID_RE = re.compile(r"[A-Za-z0-9._~-]{1,64}\Z", re.ASCII)
_SIGNATURE_RE = re.compile(r"[0-9a-fA-F]{64}\Z", re.ASCII)
_PUBLIC_KEY_RE = re.compile(r"[A-Za-z0-9_-]{32}\Z", re.ASCII)
_KNOWN_FIELDS = {
    "userId", "transactionId", "currencyAmount", "status", "signature",
    "test", "offerId", "offerName", "goalId", "currencyName", "payoutUsd", "timestamp",
}


class InvalidPostback(ValueError):
    """Input is malformed or the callback signature is invalid."""


def build_signed_wall_url(public_key: str, user_ref: str, secret_key: str) -> str:
    """Build Offerwall.GG's hosted wall URL using its documented signed-link format.

    The provider's quickstart signs the sorted query ``appId`` and ``userId``
    parameters with HMAC-SHA256. The secret stays server-side; only the opaque
    user reference and the resulting signature are included in the iframe URL.
    """
    if not isinstance(public_key, str) or not _PUBLIC_KEY_RE.fullmatch(public_key):
        raise ValueError("invalid_public_key")
    if not isinstance(user_ref, str) or not _USER_REF_RE.fullmatch(user_ref):
        raise ValueError("invalid_user_ref")
    if not isinstance(secret_key, str) or not secret_key:
        raise ValueError("missing_secret_key")

    params = {"appId": public_key, "userId": user_ref}
    canonical_query = urlencode(sorted(params.items()))
    signature = hmac.new(
        secret_key.encode("utf-8"), canonical_query.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    wall_query = urlencode([("userId", user_ref), ("signature", signature)])
    return f"https://offerwall.gg/wall/{public_key}?{wall_query}"


@dataclass(frozen=True)
class Settings:
    secret_key: str
    currency_units_per_usd: Decimal | None
    points_per_usd: Decimal | None
    max_currency_amount: Decimal | None


def _positive_decimal(raw: str | None) -> Decimal | None:
    if raw is None or not raw:
        return None
    try:
        value = Decimal(raw)
    except (InvalidOperation, ValueError):
        return None
    if not value.is_finite() or value <= 0:
        return None
    return value


def settings_from_env() -> Settings:
    """Load server-only settings without logging their values.

    No production conversion defaults are supplied. A missing or malformed
    conversion setting leaves a verified callback in a pending state.
    """
    return Settings(
        secret_key=os.environ.get("OFFERWALL_GG_POSTBACK_SECRET", ""),
        currency_units_per_usd=_positive_decimal(
            os.environ.get("OFFERWALL_GG_CURRENCY_UNITS_PER_USD")
        ),
        points_per_usd=_positive_decimal(os.environ.get("OFFERWALL_GG_POINTS_PER_USD")),
        max_currency_amount=_positive_decimal(
            os.environ.get("OFFERWALL_GG_MAX_CURRENCY_AMOUNT")
        ),
    )


def validate_runtime_environment(database_path: str) -> str:
    """Fail closed unless this process has an explicit, isolated environment.

    The other environment's secret is never loaded; only its SHA-256
    fingerprint is supplied for an equality check. This is configuration
    validation, not a substitute for filesystem permission isolation.
    """
    mode = os.environ.get("OFFERWALL_GG_ENVIRONMENT", "").strip().lower()
    if mode not in {"production", "test"}:
        raise RuntimeError("Offerwall.GG environment mode is not configured")
    settings = settings_from_env()
    if not settings.secret_key:
        raise RuntimeError("Offerwall.GG postback secret is not configured")
    if (settings.currency_units_per_usd is None or settings.points_per_usd is None
            or settings.max_currency_amount is None):
        raise RuntimeError("Offerwall.GG conversion settings are invalid")

    production_db = os.environ.get("OFFERWALL_GG_PRODUCTION_DB_PATH", "")
    test_db = os.environ.get("OFFERWALL_GG_TEST_DB_PATH", "")
    if not production_db or not test_db:
        raise RuntimeError("Offerwall.GG database paths are not configured")
    production_db = os.path.normcase(os.path.realpath(production_db))
    test_db = os.path.normcase(os.path.realpath(test_db))
    active_db = os.path.normcase(os.path.realpath(database_path))
    if production_db == test_db:
        raise RuntimeError("Offerwall.GG production and test databases must differ")
    expected_db = production_db if mode == "production" else test_db
    if active_db != expected_db:
        raise RuntimeError("SQLite database path does not match Offerwall.GG environment")

    other_secret_fingerprint = os.environ.get("OFFERWALL_GG_OTHER_SECRET_SHA256", "")
    if not re.fullmatch(r"[0-9a-f]{64}", other_secret_fingerprint):
        raise RuntimeError("Offerwall.GG other-environment secret fingerprint is invalid")
    own_fingerprint = hashlib.sha256(settings.secret_key.encode("utf-8")).hexdigest()
    if hmac.compare_digest(own_fingerprint, other_secret_fingerprint):
        raise RuntimeError("Offerwall.GG environment secrets must differ")
    return mode


def parse_form_body(body: bytes) -> dict[str, str]:
    """Parse one URL-encoded POST body, rejecting duplicate/unknown fields."""
    if len(body) > MAX_BODY_BYTES:
        raise InvalidPostback("body_too_large")
    try:
        raw = body.decode("utf-8", errors="strict")
        if re.search(r"%(?![0-9a-fA-F]{2})", raw):
            raise InvalidPostback("invalid_encoding")
        pairs = parse_qsl(
            raw, keep_blank_values=True, strict_parsing=True,
            encoding="utf-8", errors="strict", max_num_fields=32,
        )
    except (UnicodeDecodeError, ValueError) as exc:
        if isinstance(exc, InvalidPostback):
            raise
        raise InvalidPostback("invalid_form") from exc

    values: dict[str, str] = {}
    for key, value in pairs:
        if key not in _KNOWN_FIELDS or key in values:
            raise InvalidPostback("unknown_or_duplicate_field")
        values[key] = value
    return values


def verify_and_parse(fields: Mapping[str, str], secret_key: str) -> dict[str, Any]:
    """Verify the exact provider strings before parsing currencyAmount.

    Form decoding has already occurred exactly once. No whitespace trimming,
    decimal normalization, or other rewriting is done to the signed values.
    """
    user_ref = fields.get("userId")
    transaction_id = fields.get("transactionId")
    amount_text = fields.get("currencyAmount")
    signature = fields.get("signature")
    status = fields.get("status")
    test_flag = fields.get("test", "0")
    if not all(isinstance(value, str) and value for value in
               (user_ref, transaction_id, amount_text, signature, status)):
        raise InvalidPostback("missing_required_field")
    # Keep a bounded, delimiter-safe form before HMAC, but defer the 16-character
    # minimum until after verification so a signed Dashboard test can use a short ID.
    if not _USER_REF_PRE_HMAC_RE.fullmatch(user_ref):
        raise InvalidPostback("invalid_user_ref")
    if (len(transaction_id) > MAX_TRANSACTION_ID_LENGTH
            or not _TRANSACTION_ID_RE.fullmatch(transaction_id)
            or ":" in transaction_id):
        raise InvalidPostback("invalid_transaction_id")
    if len(amount_text) > 64 or len(status) > 16 or len(test_flag) > 1:
        raise InvalidPostback("field_too_long")
    if not _SIGNATURE_RE.fullmatch(signature):
        raise InvalidPostback("invalid_signature_format")
    if not secret_key:
        raise RuntimeError("Offerwall.GG postback secret is not configured")

    signed_message = f"{user_ref}:{transaction_id}:{amount_text}".encode("utf-8")
    expected = hmac.new(secret_key.encode("utf-8"), signed_message, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature.lower()):
        raise InvalidPostback("invalid_signature")

    # Semantic parsing starts only after the exact received strings pass HMAC.
    # The dashboard test button sends a signed callback with test=1, which must
    # be acknowledged without crediting, whatever userId it carries. test is not
    # covered by the signature, but setting it can only withhold a change.
    if test_flag not in {"0", "1"}:
        raise InvalidPostback("invalid_test_flag")
    if test_flag != "1" and len(user_ref) < 16:
        raise InvalidPostback("invalid_user_ref")
    if status not in {"credited", "reversed"}:
        raise InvalidPostback("invalid_status")
    if not _AMOUNT_RE.fullmatch(amount_text):
        raise InvalidPostback("invalid_currency_amount")
    try:
        amount = Decimal(amount_text)
    except InvalidOperation as exc:
        raise InvalidPostback("invalid_currency_amount") from exc
    if not amount.is_finite() or amount == 0:
        raise InvalidPostback("invalid_currency_amount")
    if (status == "credited" and amount <= 0) or (status == "reversed" and amount >= 0):
        raise InvalidPostback("status_amount_sign_mismatch")

    scaled_decimal = amount * SCALE
    if scaled_decimal != scaled_decimal.to_integral_value():
        raise InvalidPostback("currency_precision_exceeded")
    amount_scaled = int(scaled_decimal)
    if abs(amount_scaled) > MAX_DB_AMOUNT_SCALED:
        raise InvalidPostback("currency_amount_out_of_range")

    return {
        "user_ref": user_ref,
        "transaction_id": transaction_id,
        "status": status,
        "test": test_flag == "1",
        "currency_amount_text": amount_text,
        "currency_amount_scaled": amount_scaled,
    }


def _calculate_points(amount_scaled: int, settings: Settings) -> int | None:
    units = settings.currency_units_per_usd
    points_per_usd = settings.points_per_usd
    max_amount = settings.max_currency_amount
    if units is None or points_per_usd is None or max_amount is None:
        return None
    amount = Decimal(amount_scaled) / SCALE
    if amount <= 0 or amount > max_amount:
        raise InvalidPostback("currency_amount_out_of_range")
    with localcontext() as ctx:
        ctx.prec = 50
        points = (amount * points_per_usd / units).to_integral_value(rounding=ROUND_DOWN)
    result = int(points)
    if result < 0 or result > MAX_DB_AMOUNT_SCALED:
        raise InvalidPostback("converted_points_out_of_range")
    return result


async def _purge_test_receipts(conn: Any) -> None:
    await conn.execute(
        "DELETE FROM offerwall_test_receipts WHERE rowid IN ("
        "SELECT rowid FROM offerwall_test_receipts "
        "WHERE received_at < datetime('now', ?) LIMIT ?)",
        [f"-{TEST_RECEIPT_KEEP_DAYS} days", TEST_RECEIPT_PURGE_BATCH],
    )


async def _forget_deleted_users(conn: Any) -> None:
    """Detach Offerwall.GG rows from deleted members.

    SQLite can hand a deleted member's integer id to a new account, which
    would then inherit the old reference, its credits and its reversals. A
    trigger covers every delete path; rows orphaned before it existed are
    cleaned once, when it is first created.
    """
    if not await _fetchone(
        conn, "SELECT 1 AS ok FROM sqlite_master WHERE type = 'table' AND name = 'users'", []
    ):
        return
    if await _fetchone(
        conn,
        "SELECT 1 AS ok FROM sqlite_master WHERE type = 'trigger' "
        "AND name = 'offerwall_forget_deleted_user'",
        [],
    ):
        return
    await conn.execute(
        "DELETE FROM offerwall_user_refs WHERE user_id NOT IN (SELECT id FROM users)"
    )
    await conn.execute(
        "UPDATE offerwall_transactions SET user_id = NULL "
        "WHERE user_id IS NOT NULL AND user_id NOT IN (SELECT id FROM users)"
    )
    await conn.execute("""
        CREATE TRIGGER offerwall_forget_deleted_user AFTER DELETE ON users
        BEGIN
            DELETE FROM offerwall_user_refs WHERE user_id = OLD.id;
            UPDATE offerwall_transactions SET user_id = NULL WHERE user_id = OLD.id;
        END
    """)


async def ensure_schema() -> None:
    """Create additive Offerwall.GG tables and indexes; never alter old rows."""
    async with points_service.transaction() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS offerwall_user_refs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider TEXT NOT NULL,
                user_ref TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                UNIQUE(provider, user_ref),
                UNIQUE(provider, user_id)
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS offerwall_transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider TEXT NOT NULL,
                transaction_id TEXT NOT NULL,
                user_ref TEXT NOT NULL,
                user_id INTEGER,
                state TEXT NOT NULL,
                credit_currency_amount_1e4 INTEGER,
                reversal_currency_amount_1e4 INTEGER,
                currency_units_per_usd TEXT,
                points_per_usd TEXT,
                calculated_points INTEGER,
                actual_credited_points INTEGER NOT NULL DEFAULT 0,
                actual_reversed_points INTEGER NOT NULL DEFAULT 0,
                unrecovered_points INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                UNIQUE(provider, transaction_id)
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS offerwall_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider TEXT NOT NULL,
                transaction_id TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('credited', 'reversed')),
                user_ref TEXT NOT NULL,
                currency_amount_text TEXT NOT NULL,
                currency_amount_1e4 INTEGER NOT NULL,
                test_flag INTEGER NOT NULL DEFAULT 0 CHECK(test_flag IN (0, 1)),
                received_at TEXT NOT NULL DEFAULT (datetime('now')),
                processing_result TEXT NOT NULL,
                UNIQUE(provider, transaction_id, status)
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS offerwall_test_receipts (
                provider TEXT NOT NULL,
                transaction_id TEXT NOT NULL,
                status TEXT NOT NULL,
                user_ref TEXT NOT NULL,
                currency_amount_text TEXT NOT NULL,
                received_at TEXT NOT NULL DEFAULT (datetime('now')),
                PRIMARY KEY (provider, transaction_id, status)
            )
        """)
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_offerwall_test_receipts_received "
            "ON offerwall_test_receipts(received_at)"
        )
        await _purge_test_receipts(conn)
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_offerwall_transactions_user_created "
            "ON offerwall_transactions(user_id, created_at DESC)"
        )
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_offerwall_transactions_state_updated "
            "ON offerwall_transactions(state, updated_at)"
        )
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_offerwall_transactions_unrecovered "
            "ON offerwall_transactions(unrecovered_points) WHERE unrecovered_points > 0"
        )
        await _forget_deleted_users(conn)


async def get_or_create_user_ref(user_id: int) -> str:
    """Return a stable, random provider ID. The internal integer ID is not exposed."""
    if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
        raise ValueError("invalid_user_id")
    async with points_service.transaction() as conn:
        cur = await conn.execute("SELECT id FROM users WHERE id = ?", [user_id])
        exists = await cur.fetchone()
        await cur.close()
        if not exists:
            raise ValueError("user_not_found")
        cur = await conn.execute(
            "SELECT user_ref FROM offerwall_user_refs WHERE provider = ? AND user_id = ?",
            [PROVIDER, user_id],
        )
        row = await cur.fetchone()
        await cur.close()
        if row:
            return str(row[0])
        user_ref = secrets.token_urlsafe(24)
        await conn.execute(
            "INSERT INTO offerwall_user_refs (provider, user_ref, user_id) VALUES (?, ?, ?)",
            [PROVIDER, user_ref, user_id],
        )
        return user_ref


async def _fetchone(conn: Any, sql: str, params: list[Any]) -> dict[str, Any] | None:
    cur = await conn.execute(sql, params)
    row = await cur.fetchone()
    await cur.close()
    return dict(row) if row else None


async def _resolve_user_id(conn: Any, user_ref: str) -> int | None:
    row = await _fetchone(
        conn,
        "SELECT user_id FROM offerwall_user_refs WHERE provider = ? AND user_ref = ?",
        [PROVIDER, user_ref],
    )
    if not row:
        return None
    cur = await conn.execute("SELECT 1 FROM users WHERE id = ?", [row["user_id"]])
    exists = await cur.fetchone()
    await cur.close()
    return int(row["user_id"]) if exists else None


async def _update_transaction(conn: Any, transaction_id: str, **values: Any) -> None:
    values["updated_at"] = "now"
    assignments = []
    params = []
    for key, value in values.items():
        if key == "updated_at" and value == "now":
            assignments.append("updated_at = datetime('now')")
        else:
            assignments.append(f"{key} = ?")
            params.append(value)
    params.extend([PROVIDER, transaction_id])
    await conn.execute(
        f"UPDATE offerwall_transactions SET {', '.join(assignments)} "
        "WHERE provider = ? AND transaction_id = ?",
        params,
    )


async def _apply_credit(conn: Any, tx: dict[str, Any], settings: Settings) -> str:
    amount_scaled = int(tx["credit_currency_amount_1e4"])
    reversal_scaled = tx["reversal_currency_amount_1e4"]
    if reversal_scaled is not None:
        if int(reversal_scaled) != -amount_scaled:
            await _update_transaction(conn, tx["transaction_id"], state="manual_review")
            return "manual_review_amount_mismatch"
        try:
            calculated = _calculate_points(amount_scaled, settings)
        except InvalidPostback:
            await _update_transaction(conn, tx["transaction_id"], state="manual_review")
            return "manual_review_amount_out_of_range"
        final_state = "reversed_before_credit" if tx.get("user_id") is not None else "unmatched_reversed"
        await _update_transaction(
            conn, tx["transaction_id"], state=final_state,
            user_id=tx.get("user_id"), calculated_points=calculated,
            currency_units_per_usd=(str(settings.currency_units_per_usd)
                                    if settings.currency_units_per_usd is not None else None),
            points_per_usd=(str(settings.points_per_usd)
                            if settings.points_per_usd is not None else None),
            actual_credited_points=0, actual_reversed_points=0, unrecovered_points=0,
        )
        return final_state

    user_id = tx.get("user_id")
    if user_id is None:
        await _update_transaction(conn, tx["transaction_id"], state="unmatched_credit")
        return "unmatched_credit"
    try:
        calculated = _calculate_points(amount_scaled, settings)
    except InvalidPostback:
        await _update_transaction(conn, tx["transaction_id"], state="manual_review")
        return "manual_review_amount_out_of_range"
    if calculated is None:
        await _update_transaction(conn, tx["transaction_id"], state="configuration_pending")
        return "configuration_pending"

    rate_snapshot = {
        "currency_units_per_usd": str(settings.currency_units_per_usd),
        "points_per_usd": str(settings.points_per_usd),
        "calculated_points": calculated,
    }
    if calculated == 0:
        await _update_transaction(
            conn, tx["transaction_id"], state="credited_zero",
            actual_credited_points=0, **rate_snapshot,
        )
        return "credited_zero"

    result = await points_service.apply_delta_in_transaction(
        conn, int(user_id), calculated,
        reason="offerwall_gg_credit",
        description="Offerwall.GG 報酬",
        source="offerwall_gg",
        idempotency_key=f"offerwall_gg:credit:{tx['transaction_id']}",
    )
    if not result["success"]:
        await _update_transaction(conn, tx["transaction_id"], state="manual_review")
        return "manual_review_point_ledger_conflict" if result["duplicate"] else "manual_review_user_missing"
    await _update_transaction(
        conn, tx["transaction_id"], state="credited",
        actual_credited_points=calculated, **rate_snapshot,
    )
    return "credited"


async def _apply_reversal(conn: Any, tx: dict[str, Any]) -> str:
    reversal_scaled = int(tx["reversal_currency_amount_1e4"])
    credit_scaled = tx["credit_currency_amount_1e4"]
    if credit_scaled is None:
        state = "pending_reversal" if tx.get("user_id") is not None else "unmatched_reversal"
        await _update_transaction(conn, tx["transaction_id"], state=state)
        return state
    if reversal_scaled != -int(credit_scaled):
        await _update_transaction(conn, tx["transaction_id"], state="manual_review")
        return "manual_review_amount_mismatch"

    user_id = tx.get("user_id")
    credited = int(tx.get("actual_credited_points") or 0)
    if user_id is None:
        await _update_transaction(conn, tx["transaction_id"], state="unmatched_reversed")
        return "unmatched_reversed"
    if credited <= 0:
        final_state = "reversed" if tx.get("state") == "credited_zero" else "reversed_before_credit"
        await _update_transaction(
            conn, tx["transaction_id"], state=final_state,
            actual_reversed_points=0, unrecovered_points=0,
        )
        return final_state

    balance_row = await _fetchone(conn, "SELECT points FROM users WHERE id = ?", [user_id])
    if balance_row is None:
        await _update_transaction(conn, tx["transaction_id"], state="unmatched_reversed", user_id=None)
        return "unmatched_reversed"
    debit = min(max(0, int(balance_row["points"])), credited)
    if debit:
        result = await points_service.apply_delta_in_transaction(
            conn, int(user_id), -debit,
            reason="offerwall_gg_reversal",
            description="Offerwall.GG 報酬取消",
            source="offerwall_gg",
            idempotency_key=f"offerwall_gg:reversal:{tx['transaction_id']}",
        )
        if not result["success"]:
            await _update_transaction(conn, tx["transaction_id"], state="manual_review")
            return "manual_review_point_ledger_conflict"
    unrecovered = credited - debit
    await _update_transaction(
        conn, tx["transaction_id"], state="reversed",
        actual_reversed_points=debit, unrecovered_points=unrecovered,
    )
    return "reversed"


async def process_postback(fields: Mapping[str, str], settings: Settings) -> dict[str, Any]:
    """Verify and durably apply one callback; returns a non-sensitive outcome."""
    if not settings.secret_key:
        raise RuntimeError("Offerwall.GG postback secret is not configured")
    event = verify_and_parse(fields, settings.secret_key)

    # test=1 never touches the ledger tables or balances. The flag is unsigned,
    # so keep a receipt: a real callback altered in transit would be answered
    # 200 (no retry), and this row is what lets staff find and reconcile it.
    # A separate table keeps a later real callback for the same id unaffected.
    if event["test"]:
        async with points_service.transaction() as conn:
            await _purge_test_receipts(conn)
            await conn.execute(
                "INSERT OR IGNORE INTO offerwall_test_receipts "
                "(provider, transaction_id, status, user_ref, currency_amount_text) "
                "VALUES (?, ?, ?, ?, ?)",
                [PROVIDER, event["transaction_id"], event["status"], event["user_ref"],
                 event["currency_amount_text"]],
            )
        return {"state": "test_ignored", "duplicate": False}

    async with points_service.transaction() as conn:
        tx = await _fetchone(
            conn,
            "SELECT * FROM offerwall_transactions WHERE provider = ? AND transaction_id = ?",
            [PROVIDER, event["transaction_id"]],
        )
        if tx is None:
            user_id = await _resolve_user_id(conn, event["user_ref"])
            initial_state = "test_ignored" if event["test"] else "received"
            await conn.execute(
                "INSERT INTO offerwall_transactions "
                "(provider, transaction_id, user_ref, user_id, state) VALUES (?, ?, ?, ?, ?)",
                [PROVIDER, event["transaction_id"], event["user_ref"], user_id, initial_state],
            )
            tx = await _fetchone(
                conn,
                "SELECT * FROM offerwall_transactions WHERE provider = ? AND transaction_id = ?",
                [PROVIDER, event["transaction_id"]],
            )

        if tx["user_ref"] != event["user_ref"]:
            await conn.execute(
                "INSERT OR IGNORE INTO offerwall_events "
                "(provider, transaction_id, status, user_ref, currency_amount_text, "
                "currency_amount_1e4, test_flag, processing_result) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [PROVIDER, event["transaction_id"], event["status"], event["user_ref"],
                 event["currency_amount_text"], event["currency_amount_scaled"],
                 int(event["test"]), "conflicting_user_ref"],
            )
            await _update_transaction(conn, event["transaction_id"], state="manual_review")
            return {"state": "manual_review", "duplicate": False}

        existing_event = await _fetchone(
            conn,
            "SELECT * FROM offerwall_events WHERE provider = ? AND transaction_id = ? AND status = ?",
            [PROVIDER, event["transaction_id"], event["status"]],
        )
        if existing_event:
            same = (
                existing_event["user_ref"] == event["user_ref"]
                and int(existing_event["currency_amount_1e4"]) == event["currency_amount_scaled"]
                and int(existing_event["test_flag"]) == int(event["test"])
            )
            if not same:
                await conn.execute(
                    "UPDATE offerwall_events SET processing_result = ? "
                    "WHERE provider = ? AND transaction_id = ? AND status = ?",
                    ["conflicting_duplicate", PROVIDER, event["transaction_id"], event["status"]],
                )
                await _update_transaction(conn, event["transaction_id"], state="manual_review")
                return {"state": "manual_review", "duplicate": False}
            if tx["state"] not in {"unmatched_credit", "unmatched_reversal", "unmatched_reversed",
                                   "configuration_pending", "received"}:
                return {"state": tx["state"], "duplicate": True}
        else:
            await conn.execute(
                "INSERT INTO offerwall_events "
                "(provider, transaction_id, status, user_ref, currency_amount_text, "
                "currency_amount_1e4, test_flag, processing_result) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [PROVIDER, event["transaction_id"], event["status"], event["user_ref"],
                 event["currency_amount_text"], event["currency_amount_scaled"],
                 int(event["test"]), "received"],
            )

        if event["test"]:
            await conn.execute(
                "UPDATE offerwall_events SET processing_result = 'test_ignored' "
                "WHERE provider = ? AND transaction_id = ? AND status = ?",
                [PROVIDER, event["transaction_id"], event["status"]],
            )
            if tx["state"] in {"received", "test_ignored"}:
                await _update_transaction(conn, event["transaction_id"], state="test_ignored")
            return {"state": "test_ignored", "duplicate": bool(existing_event)}

        user_id = await _resolve_user_id(conn, event["user_ref"])
        if user_id is not None and tx.get("user_id") is None:
            await _update_transaction(conn, event["transaction_id"], user_id=user_id)
            tx["user_id"] = user_id

        if tx["state"] == "manual_review":
            await conn.execute(
                "UPDATE offerwall_events SET processing_result = 'manual_review' "
                "WHERE provider = ? AND transaction_id = ? AND status = ?",
                [PROVIDER, event["transaction_id"], event["status"]],
            )
            return {"state": "manual_review", "duplicate": bool(existing_event)}

        amount_scaled = int(event["currency_amount_scaled"])
        if event["status"] == "credited":
            if tx["credit_currency_amount_1e4"] is not None:
                if int(tx["credit_currency_amount_1e4"]) != amount_scaled:
                    await _update_transaction(conn, event["transaction_id"], state="manual_review")
                    return {"state": "manual_review", "duplicate": False}
            else:
                await _update_transaction(
                    conn, event["transaction_id"], credit_currency_amount_1e4=amount_scaled,
                )
                tx["credit_currency_amount_1e4"] = amount_scaled
            tx["transaction_id"] = event["transaction_id"]
            state = await _apply_credit(conn, tx, settings)
        else:
            if tx["reversal_currency_amount_1e4"] is not None:
                if int(tx["reversal_currency_amount_1e4"]) != amount_scaled:
                    await _update_transaction(conn, event["transaction_id"], state="manual_review")
                    return {"state": "manual_review", "duplicate": False}
            else:
                await _update_transaction(
                    conn, event["transaction_id"], reversal_currency_amount_1e4=amount_scaled,
                )
                tx["reversal_currency_amount_1e4"] = amount_scaled
            tx["transaction_id"] = event["transaction_id"]
            state = await _apply_reversal(conn, tx)

        await conn.execute(
            "UPDATE offerwall_events SET processing_result = ? "
            "WHERE provider = ? AND transaction_id = ? AND status = ?",
            [state, PROVIDER, event["transaction_id"], event["status"]],
        )
        return {"state": state, "duplicate": bool(existing_event)}
