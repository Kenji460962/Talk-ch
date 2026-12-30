"""Temporary ASGI-only inspection of Offerwall callback field names.

This module has no database, point-service, or production-postback imports.
The outer dispatcher is placed before the existing FastAPI middleware stack.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from urllib.parse import parse_qsl

MAX_DIAGNOSTIC_BODY_BYTES = 16 * 1024
_PATH_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{32,128}\Z", re.ASCII)
_FIELD_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}\Z", re.ASCII)


class _InvalidDiagnosticRequest(ValueError):
    pass


def _parse_pairs(raw: bytes) -> list[tuple[str, str]]:
    try:
        text = raw.decode("utf-8", errors="strict")
        if re.search(r"%(?![0-9a-fA-F]{2})", text):
            raise _InvalidDiagnosticRequest
        return parse_qsl(
            text, keep_blank_values=True, strict_parsing=True,
            encoding="utf-8", errors="strict", max_num_fields=64,
        )
    except (UnicodeDecodeError, ValueError):
        raise _InvalidDiagnosticRequest from None


def _safe_names(pairs: list[tuple[str, str]]) -> tuple[list[str], list[str]]:
    names = [key if _FIELD_NAME_RE.fullmatch(key) else "<invalid>" for key, _ in pairs]
    counts = Counter(names)
    unique = sorted(set(names))
    duplicates = sorted(name for name, count in counts.items() if count > 1)
    return unique, duplicates


async def _send(send, status: int, payload: dict) -> None:
    body = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"),
                            (b"cache-control", b"no-store"),
                            (b"content-length", str(len(body)).encode("ascii"))]})
    await send({"type": "http.response.body", "body": body, "more_body": False})


def create_diagnostic_app(path_token: str):
    if not isinstance(path_token, str) or not _PATH_TOKEN_RE.fullmatch(path_token):
        raise ValueError("invalid diagnostic path token")
    expected_path = f"/_temporary/offerwall-postback/{path_token}"

    async def diagnostic(scope, receive, send):
        if scope["type"] != "http":
            return
        method = scope.get("method", "")
        if method != "POST":
            safe_method = method if re.fullmatch(r"[A-Z]{1,16}", method, re.ASCII) else "OTHER"
            await _send(send, 405, {"error": "POST required", "method": safe_method})
            return

        raw_type = next((value for key, value in scope.get("headers", [])
                         if key.lower() == b"content-type"), b"").decode("latin-1")
        parts = [part.strip() for part in raw_type.split(";")]
        if not parts or parts[0].lower() != "application/x-www-form-urlencoded":
            await _send(send, 415, {"error": "unsupported content type"})
            return
        if any(part and part.lower() not in {"charset=utf-8", 'charset="utf-8"'}
               for part in parts[1:]):
            await _send(send, 415, {"error": "unsupported content type"})
            return

        try:
            raw_query = scope.get("query_string", b"")
            if len(raw_query) > MAX_DIAGNOSTIC_BODY_BYTES:
                await _send(send, 413, {"error": "request too large"})
                return
            query_pairs = _parse_pairs(raw_query)
            chunks = []
            size = 0
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    break
                if message["type"] != "http.request":
                    continue
                chunk = message.get("body", b"")
                size += len(chunk)
                if size > MAX_DIAGNOSTIC_BODY_BYTES:
                    await _send(send, 413, {"error": "request too large"})
                    return
                chunks.append(chunk)
                if not message.get("more_body", False):
                    break
            body_pairs = _parse_pairs(b"".join(chunks))
        except _InvalidDiagnosticRequest:
            await _send(send, 400, {"error": "invalid form encoding"})
            return

        query_names, duplicate_query = _safe_names(query_pairs)
        body_names, duplicate_body = _safe_names(body_pairs)
        await _send(send, 200, {
            "method": "POST",
            "content_type": "application/x-www-form-urlencoded",
            "query_keys": query_names,
            "body_keys": body_names,
            "duplicate_query_keys": duplicate_query,
            "duplicate_body_keys": duplicate_body,
            "keys_in_both": sorted((set(query_names) & set(body_names)) - {"<invalid>"}),
        })

    class DiagnosticPathDispatcher:
        def __init__(self, downstream):
            self.downstream = downstream

        async def __call__(self, scope, receive, send):
            # Intercept before all existing app middleware (including DB-backed guards).
            if scope.get("type") == "http" and scope.get("path") == expected_path:
                await diagnostic(scope, receive, send)
                return
            await self.downstream(scope, receive, send)

    return DiagnosticPathDispatcher
