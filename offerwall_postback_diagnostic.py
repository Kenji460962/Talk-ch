"""Temporary, side-effect-free inspection of Offerwall callback field names.

The router does not import the application database or point-processing code.
It is disabled unless a sufficiently random path token is explicitly configured.
"""
from __future__ import annotations

import re
from collections import Counter
from urllib.parse import parse_qsl

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

MAX_DIAGNOSTIC_BODY_BYTES = 16 * 1024
_PATH_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{32,128}\Z", re.ASCII)
_FIELD_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}\Z", re.ASCII)


class _InvalidDiagnosticRequest(ValueError):
    pass


def _parse_pairs(raw: bytes) -> list[tuple[str, str]]:
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise _InvalidDiagnosticRequest from None
    if re.search(r"%(?![0-9a-fA-F]{2})", text):
        raise _InvalidDiagnosticRequest
    try:
        return parse_qsl(
            text,
            keep_blank_values=True,
            strict_parsing=True,
            encoding="utf-8",
            errors="strict",
            max_num_fields=64,
        )
    except (UnicodeDecodeError, ValueError):
        raise _InvalidDiagnosticRequest from None


def _safe_names(pairs: list[tuple[str, str]]) -> tuple[list[str], list[str]]:
    names = [key if _FIELD_NAME_RE.fullmatch(key) else "<invalid>" for key, _ in pairs]
    counts = Counter(names)
    return sorted(set(names)), sorted(name for name, count in counts.items() if count > 1)


def create_router(path_token: str) -> APIRouter:
    """Create the temporary endpoint using an operator-generated random token."""
    if not isinstance(path_token, str) or not _PATH_TOKEN_RE.fullmatch(path_token):
        raise ValueError("invalid diagnostic path token")

    router = APIRouter()
    path = f"/_temporary/offerwall-postback/{path_token}"

    @router.api_route(path, methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"])
    async def inspect_postback_shape(request: Request):
        # Do not access request.url, headers wholesale, cookies, or log the request.
        if request.method != "POST":
            return JSONResponse({"error": "POST required", "method": request.method}, status_code=405)

        raw_content_type = request.headers.get("content-type", "")
        content_type_parts = [part.strip() for part in raw_content_type.split(";")]
        if not content_type_parts or content_type_parts[0].lower() != "application/x-www-form-urlencoded":
            return JSONResponse({"error": "unsupported content type"}, status_code=415)
        for parameter in content_type_parts[1:]:
            if parameter and parameter.lower() not in {"charset=utf-8", 'charset="utf-8"'}:
                return JSONResponse({"error": "unsupported content type"}, status_code=415)

        try:
            query_pairs = _parse_pairs(request.scope.get("query_string", b""))
            body_chunks: list[bytes] = []
            body_size = 0
            async for chunk in request.stream():
                body_size += len(chunk)
                if body_size > MAX_DIAGNOSTIC_BODY_BYTES:
                    return JSONResponse({"error": "request too large"}, status_code=413)
                body_chunks.append(chunk)
            body_pairs = _parse_pairs(b"".join(body_chunks))
        except _InvalidDiagnosticRequest:
            return JSONResponse({"error": "invalid form encoding"}, status_code=400)

        query_names, duplicate_query_names = _safe_names(query_pairs)
        body_names, duplicate_body_names = _safe_names(body_pairs)
        return JSONResponse({
            "method": "POST",
            "content_type": "application/x-www-form-urlencoded",
            "query_keys": query_names,
            "body_keys": body_names,
            "duplicate_query_keys": duplicate_query_names,
            "duplicate_body_keys": duplicate_body_names,
            "keys_in_both": sorted(set(query_names) & set(body_names) - {"<invalid>"}),
        })

    return router
