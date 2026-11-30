"""Commit Document AI usage to startu-token-ledger.

ProcessResponse has no usage field. Recognized text is counted with the same
estimate middleware uses for request size: one token per CJK character, about
four other characters per token. Page token boxes win for input when the
processor returns them. Both counts are zero, or the caller did not send a
user and cycle, and nothing is submitted.
"""

from __future__ import annotations

import json
import logging
import os
import re
import uuid
from typing import Any

logger = logging.getLogger(__name__)

LEDGER_TIMEOUT_SECONDS = 10.0
SOURCE = "document-ai"
_CJK_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    cjk = len(_CJK_RE.findall(text))
    other = len(text) - cjk
    return cjk + (other + 3) // 4


def _recognized_text(document: dict[str, Any]) -> str:
    text = document.get("text")
    if isinstance(text, str) and text.strip():
        return text
    layout = document.get("documentLayout") or document.get("document_layout") or {}
    blocks = layout.get("blocks") if isinstance(layout, dict) else None
    parts: list[str] = []

    def walk(block: Any) -> None:
        if not isinstance(block, dict):
            return
        text_block = block.get("textBlock") or block.get("text_block")
        if isinstance(text_block, dict):
            raw = text_block.get("text")
            if isinstance(raw, str) and raw:
                parts.append(raw)
            for child in text_block.get("blocks") or []:
                walk(child)
        for child in block.get("blocks") or []:
            walk(child)

    for block in blocks or []:
        walk(block)
    return "\n".join(parts)


def document_ai_token_counts(document: dict[str, Any] | None) -> tuple[int, int] | None:
    """Return (input_tokens, output_tokens). None means do not submit."""
    if not isinstance(document, dict):
        return None
    output_tokens = estimate_tokens(_recognized_text(document))
    input_tokens = 0
    for page in document.get("pages") or []:
        if not isinstance(page, dict):
            continue
        tokens = page.get("tokens")
        if isinstance(tokens, list):
            input_tokens += len(tokens)
    if input_tokens <= 0:
        input_tokens = output_tokens
    if input_tokens <= 0 and output_tokens <= 0:
        return None
    return input_tokens, output_tokens


def _request_scope() -> tuple[str, str, str]:
    try:
        from fastmcp.server.dependencies import get_http_headers

        headers = get_http_headers()
    except Exception:
        headers = {}
    user_id = str(headers.get("x-tenant-id") or "").strip()
    cycle = str(headers.get("x-ledger-cycle-key") or "").strip()
    reservation = str(headers.get("x-ledger-reservation-id") or "").strip()
    if cycle:
        cycle = cycle.split("T")[0]
    return user_id, cycle, reservation


def _post(url: str, body: bytes, headers: dict[str, str]) -> str:
    import urllib.error
    import urllib.request

    request = urllib.request.Request(url, data=body, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=LEDGER_TIMEOUT_SECONDS) as response:
            response.read()
        return "ok"
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", errors="replace")
        logger.error("token-ledger commit failed: %s %s", exc.code, text)
        return "http"
    except Exception:
        logger.exception("token-ledger commit transport error")
        return "transport"


async def record_document_ai_usage(document: dict[str, Any] | None) -> None:
    """POST /usage/commit for one successful Document AI document. Never raises."""
    try:
        counts = document_ai_token_counts(document)
        if counts is None:
            return
        base = (os.getenv("TOKEN_LEDGER_URL") or "").strip().rstrip("/")
        if not base:
            return
        user_id, cycle, reservation = _request_scope()
        if not user_id or not cycle:
            logger.warning("document-ai usage not committed: user or cycle missing")
            return
        input_tokens, output_tokens = counts
        commit_id = str(uuid.uuid4())
        payload: dict[str, Any] = {
            "user_id": user_id,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "commit_id": commit_id,
            "source": SOURCE,
            "cycle_start_date": cycle,
        }
        if reservation:
            payload["reservation_id"] = reservation
        url = f"{base}/usage/commit"
        headers = {"Content-Type": "application/json"}
        token = (os.getenv("LEDGER_AUTH_TOKEN") or "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        body = json.dumps(payload).encode("utf-8")
        import asyncio

        result = await asyncio.to_thread(_post, url, body, headers)
        if result == "transport":
            result = await asyncio.to_thread(_post, url, body, headers)
        if result == "ok":
            logger.info(
                "document-ai usage committed user=%s cycle=%s input=%s output=%s",
                user_id,
                cycle,
                input_tokens,
                output_tokens,
            )
    except Exception:
        logger.exception("document-ai usage commit skipped")
