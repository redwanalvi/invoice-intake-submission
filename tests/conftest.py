from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import Settings


class InProcessClient:
    """Synchronous test facade over HTTPX's in-process ASGI transport."""

    def __init__(self, app):
        self.app = app

    def request(self, method: str, url: str, **kwargs):
        async def send_request():
            transport = ASGITransport(app=self.app)
            async with AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as client:
                return await client.request(method, url, **kwargs)

        return asyncio.run(send_request())

    def get(self, url: str, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs):
        return self.request("POST", url, **kwargs)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        max_upload_bytes=10 * 1024 * 1024,
        max_document_pages=10,
        max_image_pixels=20_000_000,
        render_dpi=180,
        render_max_edge=2200,
        registration_mode="auto",
        llm_provider="gemini",
        llm_model="",
        llm_fallback_model="gemini-3.5-flash-lite",
        llm_api_key="",
        accounting_base_url="http://localhost:8080",
        accounting_api_key="",
    )
