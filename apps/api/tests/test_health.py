import httpx

from support import ensure_test_db


async def test_health_reports_ok():
    ensure_test_db()
    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        response = await client.get("/api/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    # No lifespan ran here, so the skip totals fall back to zeros.
    assert body["rate_limit_skips"] == {"absent": 0, "malformed": 0}


async def test_health_reports_unavailable_without_database(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://x:x@localhost:1/x")
    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        response = await client.get("/api/health")
    assert response.status_code == 503


def _app():
    from api.main import app

    return app
