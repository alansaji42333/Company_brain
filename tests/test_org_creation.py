"""POST /api/v1/orgs — org creation endpoint."""
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest_asyncio.fixture
async def api(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from app import auth, config, database

    monkeypatch.setattr(config, "JWT_SECRET", "test-secret")
    monkeypatch.setattr(auth, "JWT_SECRET", "test-secret")
    monkeypatch.setattr(config, "AUTH0_ENABLED", False)
    monkeypatch.setattr(auth, "AUTH0_ENABLED", False)

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'org_creation.db'}")
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "async_session", session_factory)

    async def _create():
        async with engine.begin() as conn:
            await conn.run_sync(database.Base.metadata.create_all)

    await _create()

    from app.server import app
    app.state.redis = None
    client = TestClient(app)
    try:
        yield client, session_factory
    finally:
        await engine.dispose()


def _token(user_id: str, org_id: str | None = None) -> str:
    from jose import jwt
    payload = {"sub": user_id}
    if org_id:
        payload["org_id"] = org_id
    return jwt.encode(payload, "test-secret", algorithm="HS256")


def test_create_org_endpoint_works(api):
    client, _session_factory = api
    headers = {"Authorization": f"Bearer {_token('creator_user')}"}

    res = client.post("/api/v1/orgs", json={"name": "Acme Inc"}, headers=headers)
    assert res.status_code == 200, res.text
    created_id = res.json()["id"]

    list_res = client.get("/api/v1/orgs", headers=headers)
    assert list_res.status_code == 200, list_res.text
    org_ids = {o["id"] for o in list_res.json()["orgs"]}
    assert created_id in org_ids


def test_create_org_response_fields(api):
    client, _session_factory = api
    headers = {"Authorization": f"Bearer {_token('creator_user_2')}"}

    res = client.post("/api/v1/orgs", json={"name": "Acme Inc"}, headers=headers)
    assert res.status_code == 200, res.text
    body = res.json()
    assert "id" in body and body["id"]
    assert body["name"] == "Acme Inc"
    assert isinstance(body["slug"], str) and len(body["slug"]) > 0
    assert body["role"] == "admin"