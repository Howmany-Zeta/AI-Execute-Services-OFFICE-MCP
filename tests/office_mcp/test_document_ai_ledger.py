"""Document AI usage is committed with the caller's user and billing cycle."""

from __future__ import annotations

import json

import pytest

from aiecs.clients.documentai_client import DocumentAIClient
from aiecs.clients.token_ledger import document_ai_token_counts, record_document_ai_usage


def test_empty_document_is_not_usage() -> None:
    assert document_ai_token_counts({"documentLayout": {"blocks": []}}) is None
    assert document_ai_token_counts(None) is None


def test_layout_text_counts_input_and_output() -> None:
    document = {
        "documentLayout": {
            "blocks": [{"textBlock": {"text": "测试"}}],
        }
    }
    assert document_ai_token_counts(document) == (2, 2)


def test_page_tokens_are_the_input_count() -> None:
    document = {
        "text": "abcd",
        "pages": [{"tokens": [{}, {}, {}]}],
    }
    assert document_ai_token_counts(document) == (3, 1)


class _Cfg:
    project = "p"
    location = "us"
    processor_id = "processor"
    processor_version = ""

    def is_configured(self) -> bool:
        return True


@pytest.mark.asyncio
async def test_online_process_records_the_document(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: dict = {}

    async def fake_record(document):
        recorded["document"] = document

    monkeypatch.setattr("aiecs.clients.token_ledger.record_document_ai_usage", fake_record)

    class _Result:
        document = object()

    class _Api:
        def process_document(self, request):
            return _Result()

    client = DocumentAIClient(cfg=_Cfg())
    monkeypatch.setattr(client, "_api_client", lambda: _Api())
    monkeypatch.setattr(client, "_document_to_dict", lambda document: {"text": "测试"})
    out = await client.process_pdf_online(raw_bytes=b"%PDF")
    assert out == {"text": "测试"}
    assert recorded["document"] == {"text": "测试"}


class _Body:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return b"{}"


@pytest.mark.asyncio
async def test_commit_posts_cycle_and_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list = []

    def fake_urlopen(request, timeout=0):
        captured.append(request)
        return _Body()

    monkeypatch.setenv("TOKEN_LEDGER_URL", "http://ledger:8010")
    monkeypatch.setenv("LEDGER_AUTH_TOKEN", "secret")
    monkeypatch.setattr(
        "aiecs.clients.token_ledger._request_scope",
        lambda: ("user_a", "2026-10-19", "res-1"),
    )
    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    await record_document_ai_usage({"text": "测试"})
    assert len(captured) == 1
    request = captured[0]
    assert request.full_url == "http://ledger:8010/usage/commit"
    assert request.get_header("Authorization") == "Bearer secret"
    body = json.loads(request.data.decode())
    assert body["user_id"] == "user_a"
    assert body["cycle_start_date"] == "2026-10-19"
    assert body["input_tokens"] == 2
    assert body["output_tokens"] == 2
    assert body["source"] == "document-ai"
    assert body["reservation_id"] == "res-1"
    assert body["commit_id"]


@pytest.mark.asyncio
async def test_commit_skips_without_user_or_cycle(monkeypatch: pytest.MonkeyPatch) -> None:
    called = {"n": 0}

    def fake_urlopen(request, timeout=0):
        called["n"] += 1
        return _Body()

    monkeypatch.setenv("TOKEN_LEDGER_URL", "http://ledger:8010")
    monkeypatch.setattr(
        "aiecs.clients.token_ledger._request_scope",
        lambda: ("", "", ""),
    )
    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    await record_document_ai_usage({"text": "测试"})
    assert called["n"] == 0
