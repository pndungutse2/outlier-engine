"""Milestone 0 tests: the API boots and /health behaves correctly
whether or not the database is reachable. Runs without Postgres (DB is mocked),
so CI needs no services.
"""

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.main import app

transport = httpx.ASGITransport(app=app)


@pytest.fixture
async def client():
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def test_root_redirects_to_dashboard(client):
    r = await client.get("/", follow_redirects=False)
    assert r.status_code == 307
    assert r.headers["location"] == "/dashboard"


async def test_status(client):
    r = await client.get("/status")
    assert r.status_code == 200
    body = r.json()
    assert body["service"] == "outlier-engine"


async def test_health_db_up(client):
    fake_conn = AsyncMock()

    @asynccontextmanager
    async def fake_connect():
        yield fake_conn

    with patch("app.main.engine") as mock_engine:
        mock_engine.connect = MagicMock(side_effect=fake_connect)
        r = await client.get("/health")

    assert r.status_code == 200
    assert r.json() == {"status": "ok", "checks": {"api": "ok", "database": "ok"}}


async def test_health_db_down(client):
    @asynccontextmanager
    async def broken_connect():
        raise ConnectionError("db unreachable")
        yield  # pragma: no cover

    with patch("app.main.engine") as mock_engine:
        mock_engine.connect = MagicMock(side_effect=broken_connect)
        r = await client.get("/health")

    assert r.status_code == 503
    assert r.json()["checks"]["database"] == "unreachable"
