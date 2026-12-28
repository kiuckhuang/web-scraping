"""Returned error pages must not masquerade as successful scrapes."""
from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock

import bridge.main as main
import pytest
from fastapi import HTTPException


@pytest.mark.parametrize("content", [{"waf_challenge": True}, {"status": 403}, {"status": 503}])
def test_returned_browser_failure_triggers_jina(monkeypatch, content):
    monkeypatch.setattr(main, "HTTP_FASTPATH_ENABLED", False)
    monkeypatch.setattr(main, "JINA_SCRAPE_FALLBACK", True)
    monkeypatch.setattr(main, "EXA_SCRAPE_FALLBACK", False)

    async def browser(*args, **kwargs):
        return content

    async def jina(*args, **kwargs):
        return {"status": 200, "markdown": "real content"}

    monkeypatch.setattr(main, "browser_scrape", browser)
    monkeypatch.setattr(main, "jina_scrape", jina)
    out = asyncio.run(main._scrape_with_transports("https://example.com", mode="extract", session=None))
    assert out["transport"] == "jina"


@pytest.mark.parametrize("session,status", [(None, 404), ("login", 403)])
def test_not_found_and_named_sessions_do_not_use_cloud(monkeypatch, session, status):
    monkeypatch.setattr(main, "HTTP_FASTPATH_ENABLED", False)
    monkeypatch.setattr(main, "JINA_SCRAPE_FALLBACK", True)
    monkeypatch.setattr(main, "EXA_SCRAPE_FALLBACK", True)

    async def browser(*args, **kwargs):
        return {"status": status}

    fail = AsyncMock(side_effect=AssertionError("cloud fallback must not run"))
    monkeypatch.setattr(main, "TINYFISH_SCRAPE_FALLBACK", True)
    monkeypatch.setattr(main, "tinyfish_scrape", fail)
    monkeypatch.setattr(main, "browser_scrape", browser)
    monkeypatch.setattr(main, "jina_scrape", fail)
    monkeypatch.setattr(main, "exa_scrape", fail)
    with pytest.raises((RuntimeError, HTTPException)):
        asyncio.run(main._scrape_with_transports("https://example.com", mode="extract", session=session))
    fail.assert_not_called()


def test_scrape_diagnostics_report_only_validated_success(monkeypatch, caplog):
    monkeypatch.setattr(main, "HTTP_FASTPATH_ENABLED", False)
    monkeypatch.setattr(main, "browser_scrape", AsyncMock(return_value={"status": 403}))
    for provider, reader in (
        ("tinyfish", AsyncMock(return_value={"status": 503})),
        ("jina", AsyncMock(side_effect=TimeoutError("private detail"))),
        ("exa", AsyncMock(return_value={"status": 200})),
    ):
        monkeypatch.setattr(main, f"{provider.upper()}_SCRAPE_FALLBACK", True)
        monkeypatch.setattr(main, f"{provider}_scrape", reader)
    with caplog.at_level(logging.INFO, logger=main.__name__):
        result = asyncio.run(main._scrape_with_transports("https://example.com/private", mode="extract", session=None))
    assert result["transport"] == "exa"
    assert [m.split(" seconds=")[0] for m in caplog.messages if m.startswith("operation=scrape")] == [
        "operation=scrape provider=browser status=RuntimeError",
        "operation=scrape provider=tinyfish status=rejected",
        "operation=scrape provider=jina status=TimeoutError",
        "operation=scrape provider=exa status=ok",
    ]
    assert "private" not in caplog.text
