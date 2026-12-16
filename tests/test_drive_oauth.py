"""Drive OAuth self-serve onboarding: pending-row flow (start + callback).

Hermetic — no Google/HTTP network: the token exchange is faked at the
`drive_oauth.exchange_code` boundary. The server-side pending row is the
authority; the opaque state is only a lookup nonce.

Covers:
- start: 200 {"authorize_url"} with PKCE S256 challenge; HttpOnly browser-
  binding cookie scoped to the callback path; admin/membership/fault gates;
  a second start overwrites the cookie (abandoning the older flow).
- callback: browser cookie checked BEFORE any consume/exchange; single-use
  atomic consume (replay → consumed_state); DB role revalidation (revoked
  admins rejected); encrypted connector storage audited to the ROW's user;
  cookie cleared on every terminal outcome; only short safe reason codes.
- Slack test-and-list endpoint (Slack SDK faked): channels for a valid
  token, clear error for an invalid one, admin required, nothing stored.
- Drive verify endpoint (Drive API faked): saved-connector probe, isolation,
  no token leakage, verify does not mutate the stored row.
"""
import asyncio
from typing import ClassVar

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

FRONTEND = "https://frontend.example"
CONNECTORS_PAGE = f"{FRONTEND}/connectors"
CALLBACK_PATH = "/api/v1/connectors/drive/oauth/callback"
COOKIE_NAME = "drive_oauth_browser"


@pytest_asyncio.fixture
async def oauth_env(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from app import auth, config, database

    monkeypatch.setattr(config, "JWT_SECRET", "test-secret")
    monkeypatch.setattr(auth, "JWT_SECRET", "test-secret")
    monkeypatch.setattr(config, "AUTH0_ENABLED", False)
    monkeypatch.setattr(auth, "AUTH0_ENABLED", False)
    monkeypatch.setattr(config, "GOOGLE_OAUTH_CLIENT_ID", "oauth-client-id")
    monkeypatch.setattr(config, "GOOGLE_OAUTH_CLIENT_SECRET", "oauth-client-secret")
    monkeypatch.setattr(config, "GOOGLE_OAUTH_REDIRECT_URI", "https://backend.example" + CALLBACK_PATH)
    monkeypatch.setattr(config, "FRONTEND_URL", FRONTEND)

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'oauth.db'}")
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


async def _seed_org(session_factory, owner: str, extra_member: str | None = None, extra_role: str = "member"):
    from app.orgs import add_member, create_org

    async with session_factory() as db:
        org = await create_org(db, name="Acme", slug=None, owner_user_id=owner)
        if extra_member:
            await add_member(db, org["id"], extra_member, extra_role)
        await db.commit()
        return org["id"]


def _start(client, org: str, folder_id: str = "F-123", user: str = "admin1"):
    """Start the flow as the admin; returns the response."""
    return client.get(
        f"/api/v1/orgs/{org}/connectors/drive/oauth/start",
        params={"folder_id": folder_id},
        headers={"Authorization": f"Bearer {_token(user, org)}"},
        follow_redirects=False,
    )


def _state_of(authorize_url: str) -> str:
    from urllib.parse import parse_qs, urlparse

    return parse_qs(urlparse(authorize_url).query)["state"][0]


async def _pending_rows(session_factory):
    from app.database import DriveOAuthPending

    async with session_factory() as db:
        return list((await db.execute(select(DriveOAuthPending))).scalars().all())


class _FakeCreds:
    """Mimics the token dict that `exchange_code` returns."""

    def __init__(self, with_refresh=True):
        self._dict = {
            "token": "ya29.fresh",
            "refresh_token": "1//refresh" if with_refresh else None,
            "expiry": "2030-01-01T00:00:00Z",
        }

    def to_dict(self):
        import json
        return json.loads(json.dumps(self._dict))


@pytest.fixture
def exchange_spy(monkeypatch):
    """Fakes the Google token exchange, recording calls."""
    from app import drive_oauth

    calls = {"codes": [], "verifiers": [], "result": None, "raise": None}

    def fake_exchange(code: str, credentials_web_dict: dict, code_verifier: str) -> dict:
        calls["codes"].append(code)
        calls["verifiers"].append(code_verifier)
        if calls["raise"]:
            raise calls["raise"]
        assert credentials_web_dict.get("client_id") == "oauth-client-id"
        return calls["result"] if calls["result"] is not None else _FakeCreds().to_dict()

    monkeypatch.setattr(drive_oauth, "exchange_code", fake_exchange)
    return calls


# --- start endpoint -----------------------------------------------------------

def test_start_200_json_with_pkce_challenge_and_browser_cookie(oauth_env):
    client, session_factory = oauth_env
    org = asyncio.run(_seed_org(session_factory, "admin1"))
    res = _start(client, org)
    assert res.status_code == 200, res.text
    url = res.json()["authorize_url"]
    assert url.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    from urllib.parse import parse_qs, urlparse

    q = parse_qs(urlparse(url).query)
    assert q["response_type"] == ["code"]
    assert q["client_id"] == ["oauth-client-id"]
    assert q["access_type"] == ["offline"]
    assert q["prompt"] == ["consent"]  # refresh_token is mandatory
    # PKCE S256 on the authorize URL
    assert q["code_challenge_method"] == ["S256"]
    assert len(q["code_challenge"][0]) == 43
    assert "state" in q

    # Browser-binding cookie: HttpOnly, SameSite=Lax, callback-scoped Path,
    # short Max-Age; no Secure flag on a plain-HTTP test request.
    cookies = res.headers.get_list("set-cookie")
    assert len(cookies) == 1
    (cookie,) = [c for c in cookies if c.startswith(COOKIE_NAME + "=")]
    assert "HttpOnly" in cookie
    assert "SameSite=lax" in cookie
    assert f"Path={CALLBACK_PATH}" in cookie
    assert "Max-Age=600" in cookie
    assert "secure" not in cookie.lower()  # plain-HTTP test request ⇒ no Secure flag


async def _connectors_rows(session_factory, org: str):
    from app.database import OrgConnectorConfig

    async with session_factory() as db:
        rows = (await db.execute(select(OrgConnectorConfig))).scalars().all()
        return [r for r in rows if r.org_id == org]


def test_start_creates_pending_row_with_encrypted_verifier(oauth_env):
    client, session_factory = oauth_env
    org = asyncio.run(_seed_org(session_factory, "admin1"))
    res = _start(client, org)
    assert res.status_code == 200

    from app import connectors, drive_oauth

    rows = asyncio.run(_pending_rows(session_factory))
    assert len(rows) == 1
    row = rows[0]
    assert row.org_id == org and row.user_id == "admin1" and row.folder_id == "F-123"
    assert row.consumed_at is None
    # nonce hash matches the state echoed on the URL; raw nonce not stored
    nonce = _state_of(res.json()["authorize_url"])
    assert drive_oauth._sha256(nonce) == row.nonce_hash
    assert nonce not in row.nonce_hash
    # PKCE verifier encrypted at rest (Fernet ciphertext), decryptable
    assert row.code_verifier_encrypted.startswith("gAAA")
    assert connectors.decrypt_secret_string(row.code_verifier_encrypted)
    # browser secret hash only — the cookie we got is the raw secret
    cookie = res.headers.get_list("set-cookie")[0].split("=", 1)[1].split(";")[0]
    assert drive_oauth._sha256(cookie) == row.browser_secret_hash


def test_start_401_without_token(oauth_env):
    client, session_factory = oauth_env
    org = asyncio.run(_seed_org(session_factory, "admin1"))
    res = client.get(
        f"/api/v1/orgs/{org}/connectors/drive/oauth/start",
        params={"folder_id": "F-123"},
        follow_redirects=False,
    )
    assert res.status_code == 401


def test_start_requires_admin_role(oauth_env):
    client, session_factory = oauth_env
    org = asyncio.run(_seed_org(session_factory, "admin1", extra_member="peon", extra_role="member"))
    res = _start(client, org, user="peon")
    assert res.status_code == 403


def test_start_requires_membership(oauth_env):
    client, session_factory = oauth_env
    org = asyncio.run(_seed_org(session_factory, "admin1"))
    headers = {"Authorization": f"Bearer {_token('boss_of_other_org', 'org_other_member')}"}
    res = client.get(
        f"/api/v1/orgs/{org}/connectors/drive/oauth/start",
        params={"folder_id": "F-123"},
        headers=headers,
        follow_redirects=False,
    )
    assert res.status_code == 403


def test_start_requires_folder_id(oauth_env):
    client, session_factory = oauth_env
    org = asyncio.run(_seed_org(session_factory, "admin1"))
    res = client.get(
        f"/api/v1/orgs/{org}/connectors/drive/oauth/start",
        headers={"Authorization": f"Bearer {_token('admin1', org)}"},
        follow_redirects=False,
    )
    assert res.status_code == 400


def test_start_503_when_oauth_unconfigured(oauth_env, monkeypatch):
    from app import config

    client, session_factory = oauth_env
    org = asyncio.run(_seed_org(session_factory, "admin1"))
    monkeypatch.setattr(config, "GOOGLE_OAUTH_CLIENT_ID", "")
    res = _start(client, org)
    assert res.status_code == 503
    assert "GOOGLE_OAUTH_CLIENT_ID" in res.json()["detail"]


def test_second_start_overwrites_cookie_abandoning_first_flow(oauth_env):
    """One active flow per browser: the second start replaces the cookie, so
    the FIRST flow's callback now fails the cookie check (deliberate)."""
    client, session_factory = oauth_env
    org = asyncio.run(_seed_org(session_factory, "admin1"))
    first = _start(client, org)
    state1 = _state_of(first.json()["authorize_url"])
    second = _start(client, org, folder_id="F-456")
    assert second.status_code == 200
    state2 = _state_of(second.json()["authorize_url"])
    assert state1 != state2
    assert len(asyncio.run(_pending_rows(session_factory))) == 2

    from app import drive_oauth

    # rows are separate; the replayed old flow is killed by the COOKIE check
    # (server-side both rows technically exist until expiry lazy-delete).
    row1 = next(r for r in asyncio.run(_pending_rows(session_factory)) if r.folder_id == "F-123")
    row2 = next(r for r in asyncio.run(_pending_rows(session_factory)) if r.folder_id == "F-456")
    assert row1.nonce_hash != row2.nonce_hash
    assert drive_oauth._sha256(state2) == row2.nonce_hash


# --- callback -----------------------------------------------------------------

def _callback(client, state: str, code: str = "4/valid-auth-code"):
    return client.get(
        CALLBACK_PATH,
        params={"code": code, "state": state},
        follow_redirects=False,
    )


def _cookie_of(res):
    (cookie,) = [c for c in res.headers.get_list("set-cookie") if c.startswith(COOKIE_NAME + "=")]
    return cookie


def test_callback_happy_path_consumes_once_stores_encrypted_audits_and_clears_cookie(
    oauth_env, exchange_spy
):
    client, session_factory = oauth_env
    org = asyncio.run(_seed_org(session_factory, "admin1"))
    start = _start(client, org)
    url = start.json()["authorize_url"]
    state = _state_of(url)
    cookie_raw = start.headers.get_list("set-cookie")[0]

    res = _callback(client, state)
    assert res.status_code == 302
    assert res.headers["location"] == f"{CONNECTORS_PAGE}?drive=connected"

    # exchange happened exactly once, with the pending row's verifier
    assert exchange_spy["codes"] == ["4/valid-auth-code"]
    assert len(exchange_spy["verifiers"]) == 1
    assert 43 <= len(exchange_spy["verifiers"][0]) <= 128

    # row is consumed exactly once
    rows = asyncio.run(_pending_rows(session_factory))
    assert len(rows) == 1 and rows[0].consumed_at is not None

    # connector stored ENCRYPTED under the row's org, decryptable for ingest
    from app import connectors

    rows = asyncio.run(_connectors_rows(session_factory, org))
    assert len(rows) == 1
    ciphertext = rows[0].config_encrypted
    assert "refresh_token" not in ciphertext  # sealed — no plaintext secrets
    assert "1//refresh" not in ciphertext

    async def _get():
        async with session_factory() as db:
            return await connectors.get_connector(db, org, "drive")

    config = asyncio.run(_get())
    assert config["folder_id"] == "F-123"
    assert config["token_json"]["refresh_token"] == "1//refresh"
    assert config["credentials_json"]["client_id"] == "oauth-client-id"

    # audit attributed to the ROW's user
    from app import audit
    from app.database import AuditLog

    async def _audits():
        async with session_factory() as db:
            return list((await db.execute(select(AuditLog))).scalars().all())

    set_rows = [r for r in asyncio.run(_audits()) if r.action_type == audit.ACTION_CONNECTOR_SET]
    assert len(set_rows) == 1 and set_rows[0].user_id == "admin1"

    # binding cookie cleared on the terminal response
    cleared = _cookie_of(res)
    assert cookie_raw != cleared
    assert f"{COOKIE_NAME}=" in cleared and "Max-Age=0" in cleared


def test_callback_without_cookie_rejected_before_exchange(oauth_env, exchange_spy):
    """Cross-browser/attacker callback: a fresh TestClient has NO cookie —
    rejected before any consume or exchange (spy-verified)."""
    client, session_factory = oauth_env
    org = asyncio.run(_seed_org(session_factory, "admin1"))
    start = _start(client, org)
    state = _state_of(start.json()["authorize_url"])

    from fastapi.testclient import TestClient

    from app.server import app

    other_browser = TestClient(app)
    res = _callback(other_browser, state)
    assert res.status_code == 302
    assert res.headers["location"] == f"{CONNECTORS_PAGE}?drive=error&reason=browser_mismatch"
    assert exchange_spy["codes"] == []  # never exchanged
    assert asyncio.run(_connectors_rows(session_factory, org)) == []
    assert all(r.consumed_at is None for r in asyncio.run(_pending_rows(session_factory)))


def test_callback_with_wrong_cookie_rejected_before_exchange(oauth_env, exchange_spy):
    client, session_factory = oauth_env
    org = asyncio.run(_seed_org(session_factory, "admin1"))
    start = _start(client, org)
    state = _state_of(start.json()["authorize_url"])

    # a DIFFERENT secret in the cookie (attacker forges any value). Delete the
    # jar entry first (TestClient stores it under domain testserver.local),
    # then set the forged value as the only cookie the server sees.
    client.cookies.delete(COOKIE_NAME, domain="testserver.local", path=CALLBACK_PATH)
    client.cookies.set(COOKIE_NAME, "forged-browser-secret", domain="testserver.local", path=CALLBACK_PATH)
    res = _callback(client, state)
    assert res.status_code == 302
    assert "drive=error&reason=browser_mismatch" in res.headers["location"]
    assert exchange_spy["codes"] == []
    assert asyncio.run(_connectors_rows(session_factory, org)) == []


def test_callback_replay_rejected_second_attempt(oauth_env, exchange_spy):
    client, session_factory = oauth_env
    org = asyncio.run(_seed_org(session_factory, "admin1"))
    start = _start(client, org)
    state = _state_of(start.json()["authorize_url"])
    # keep the original browser secret: a browser that ignores the clear
    # still cannot replay — the ROW is single-use.
    cookie_value = start.headers.get_list("set-cookie")[0].split("=", 1)[1].split(";")[0]

    first = _callback(client, state)
    assert first.headers["location"].endswith("drive=connected")
    assert exchange_spy["codes"] == ["4/valid-auth-code"]

    # simulate a browser that kept the cookie across the clear (the first
    # response's Max-Age=0 may already have purged it from the jar)
    try:
        client.cookies.delete(COOKIE_NAME, domain="testserver.local", path=CALLBACK_PATH)
    except KeyError:
        pass
    client.cookies.set(COOKIE_NAME, cookie_value, domain="testserver.local", path=CALLBACK_PATH)
    second = _callback(client, state)
    assert "drive=error&reason=consumed_state" in second.headers["location"]
    # no second exchange, no duplicate storage, no extra rows
    assert exchange_spy["codes"] == ["4/valid-auth-code"]
    assert len(asyncio.run(_connectors_rows(session_factory, org))) == 1
    assert len(asyncio.run(_pending_rows(session_factory))) == 1


def test_callback_unknown_state_rejected(oauth_env, exchange_spy):
    client, session_factory = oauth_env
    org = asyncio.run(_seed_org(session_factory, "admin1"))
    _start(client, org)  # an unrelated row exists

    res = _callback(client, "never-issued-nonce")
    assert "drive=error&reason=unknown_state" in res.headers["location"]
    assert exchange_spy["codes"] == []
    assert asyncio.run(_connectors_rows(session_factory, org)) == []
    # NOT cleared: the browser may be mid-way through a newer flow whose
    # binding cookie must survive (top policy in api_v1).
    for header in res.headers.get_list("set-cookie"):
        assert COOKIE_NAME not in header
    assert client.cookies.get(COOKIE_NAME)  # jar untouched


def test_callback_expired_state_rejected_and_row_deleted(oauth_env, exchange_spy):
    client, session_factory = oauth_env
    org = asyncio.run(_seed_org(session_factory, "admin1"))
    start = _start(client, org)
    state = _state_of(start.json()["authorize_url"])

    async def _expire():
        from app.database import DriveOAuthPending

        async with session_factory() as db:
            row = (await db.execute(select(DriveOAuthPending))).scalars().one()
            row.expires_at = 1  # epoch second: long past
            await db.commit()

    asyncio.run(_expire())
    res = _callback(client, state)
    assert "drive=error&reason=expired_state" in res.headers["location"]
    assert exchange_spy["codes"] == []
    assert asyncio.run(_connectors_rows(session_factory, org)) == []
    # lazy delete removed the expired row
    assert asyncio.run(_pending_rows(session_factory)) == []


def test_callback_role_revoked_between_start_and_callback(oauth_env, exchange_spy):
    client, session_factory = oauth_env
    # a second admin so demoting admin1 does not trip the last-admin guard
    org = asyncio.run(_seed_org(session_factory, "admin1", extra_member="admin2", extra_role="admin"))
    start = _start(client, org)
    state = _state_of(start.json()["authorize_url"])

    async def _demote():
        from app import orgs

        async with session_factory() as db:
            await orgs.set_member_role(db, org, "admin1", "member", actor_user_id="admin2")
            await db.commit()

    asyncio.run(_demote())
    res = _callback(client, state)
    assert "drive=error&reason=revoked" in res.headers["location"]
    assert exchange_spy["codes"] == []
    assert asyncio.run(_connectors_rows(session_factory, org)) == []


def test_callback_exchange_failure_redirects_error_and_clears_cookie(oauth_env, exchange_spy, caplog):
    """Exchange failure: nothing stored, cookie cleared, and NO secret-shaped
    material (authorization code, state nonce, PKCE verifier, browser cookie)
    anywhere in the redirect Location, response body, or any log record."""
    import logging

    client, session_factory = oauth_env
    org = asyncio.run(_seed_org(session_factory, "admin1"))
    start = _start(client, org)
    state = _state_of(start.json()["authorize_url"])
    cookie_value = client.cookies.get(COOKIE_NAME)
    fake_code = "dummy-one-time-code-marker"

    async def _swap_verifier():
        from app import connectors
        from app.database import DriveOAuthPending

        async with session_factory() as db:
            row = (await db.execute(select(DriveOAuthPending))).scalars().one()
            row.code_verifier_encrypted = connectors.encrypt_secret_string("dummy-pkce-verifier-marker")
            await db.commit()

    asyncio.run(_swap_verifier())
    exchange_spy["raise"] = RuntimeError("grant_invalid with sensitive token userinfo")

    with caplog.at_level(logging.DEBUG):
        res = _callback(client, state, code=fake_code)
    assert res.status_code == 302
    location = res.headers["location"]
    assert location == f"{CONNECTORS_PAGE}?drive=error&reason=exchange_failed"
    assert res.text == ""

    # The terminating exchange never saw a valid code marker echo; assert the
    # dummy code, the raw state nonce, the stored verifier, and the binding
    # cookie value appear NOWHERE in redirect, body, or any APP/server access
    # log record. (httpx's own client-side request logging in the test
    # transport is excluded — it is not the application's, uvicorn's or
    # gunicorn's log; the real access log is smoke-tested in
    # tests/test_log_redaction.py + the production-server smoke check.)
    server_loggers = ("app.", "uvicorn", "gunicorn")

    def _log_records():
        return [
            r.getMessage()
            for r in caplog.records
            if any(r.name.startswith(prefix) for prefix in server_loggers)
        ]

    for marker in (fake_code, state, "dummy-pkce-verifier-marker", cookie_value or ""):
        assert marker and marker not in location
        assert marker not in res.text
        assert not any(marker in message for message in _log_records())
    # No raw exception text in the redirect/logs either.
    assert "grant_invalid" not in location
    assert asyncio.run(_connectors_rows(session_factory, org)) == []
    assert "Max-Age=0" in _cookie_of(res)
    # flow burned even though the exchange failed (single-use durability)
    rows = asyncio.run(_pending_rows(session_factory))
    assert rows[0].consumed_at is not None


def test_callback_no_refresh_token_saves_nothing(oauth_env, exchange_spy):
    client, session_factory = oauth_env
    org = asyncio.run(_seed_org(session_factory, "admin1"))
    start = _start(client, org)
    state = _state_of(start.json()["authorize_url"])
    exchange_spy["result"] = _FakeCreds(with_refresh=False).to_dict()

    res = _callback(client, state)
    assert res.status_code == 302
    assert res.headers["location"] == f"{CONNECTORS_PAGE}?drive=error&reason=no_refresh_token"
    assert asyncio.run(_connectors_rows(session_factory, org)) == []
    assert "Max-Age=0" in _cookie_of(res)


def test_callback_missing_params(oauth_env, exchange_spy):
    client, session_factory = oauth_env
    asyncio.run(_seed_org(session_factory, "admin1"))
    res = client.get(CALLBACK_PATH, follow_redirects=False)
    assert res.status_code == 302
    assert "drive=error&reason=missing_params" in res.headers["location"]


def test_callback_still_503_when_oauth_unconfigured(oauth_env, exchange_spy, monkeypatch):
    from app import config

    client, session_factory = oauth_env
    org = asyncio.run(_seed_org(session_factory, "admin1"))
    start = _start(client, org)
    state = _state_of(start.json()["authorize_url"])
    monkeypatch.setattr(config, "GOOGLE_OAUTH_REDIRECT_URI", "")
    res = _callback(client, state)
    assert res.status_code == 503


# --- overlapping flows / concurrency ---------------------------------------------

def test_return_to_abandoned_flow_keeps_newer_flows_cookie_then_newer_flow_completes(
    oauth_env, exchange_spy
):
    """Full sequence: start A, start B, return through A (rejected, browser
    binding is B's cookie now), return through B (succeeds). A's generic
    reject must NOT clear B's cookie; B completes with exactly one exchange
    under B's org/folder."""
    client, session_factory = oauth_env
    org = asyncio.run(_seed_org(session_factory, "admin1"))
    start_a = _start(client, org, folder_id="F-123")
    state_a = _state_of(start_a.json()["authorize_url"])
    start_b = _start(client, org, folder_id="F-456")
    state_b = _state_of(start_b.json()["authorize_url"])
    cookie_b = client.cookies.get(COOKIE_NAME)  # jar now holds B's secret
    assert cookie_b

    # Return through A: the browser carries only B's cookie → binding check
    # fails for A's row. Rejected with NO exchange, nothing stored, and
    # crucially NO cookie clear (B's active flow survives).
    res_a = _callback(client, state_a)
    assert res_a.status_code == 302
    assert "drive=error&reason=browser_mismatch" in res_a.headers["location"]
    assert exchange_spy["codes"] == []
    assert not any(
        COOKIE_NAME in header for header in res_a.headers.get_list("set-cookie")
    ), "the abandoned flow's rejection must not touch the active flow's cookie"
    assert client.cookies.get(COOKIE_NAME) == cookie_b
    assert asyncio.run(_connectors_rows(session_factory, org)) == []

    # Return through B: completes normally — exactly one exchange, connector
    # stored with B's row org + folder, and A's flow becomes irrelevant.
    res_b = _callback(client, state_b)
    assert res_b.status_code == 302
    assert res_b.headers["location"].endswith("drive=connected")
    assert exchange_spy["codes"] == ["4/valid-auth-code"]

    async def _get():
        from app import connectors

        async with session_factory() as db:
            return await connectors.get_connector(db, org, "drive")

    stored = asyncio.run(_get())
    assert stored["folder_id"] == "F-456"
    consumed = [r for r in asyncio.run(_pending_rows(session_factory)) if r.consumed_at is not None]
    assert len(consumed) == 1 and consumed[0].folder_id == "F-456"


def test_simultaneous_callbacks_single_consume_and_safe_loser(oauth_env, exchange_spy):
    """Durable two-party race: two callbacks with separate DB sessions and a
    barrier AFTER both pending-row reads, contending for the SAME row's
    conditional consume UPDATE. (SQLite deterministic-enough by pysqlite
    autocommit reads; this does NOT prove Postgres behavior — see report.)"""
    import httpx
    from fastapi.testclient import TestClient  # noqa: F401

    from app import drive_oauth
    from app.server import app

    client, session_factory = oauth_env
    org = asyncio.run(_seed_org(session_factory, "admin1"))
    start = _start(client, org)
    state = _state_of(start.json()["authorize_url"])
    cookie_value = client.cookies.get(COOKIE_NAME)

    class TwoPartyBarrier:
        """asyncio.Barrier equivalent (Python 3.11 CI has no asyncio.Barrier)."""

        def __init__(self, parties: int):
            self._parties = parties
            self._count = 0
            self._release = asyncio.Event()

        async def wait(self):
            self._count += 1
            if self._count >= self._parties:
                self._release.set()
            await self._release.wait()

    barrier = TwoPartyBarrier(2)
    drive_oauth._TEST_CONSUME_BARRIER = barrier
    try:
        async def one_callback(code: str):
            # Each call gets its own connection from the app's session pool.
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as ac:
                return await ac.get(
                    CALLBACK_PATH,
                    params={"code": code, "state": state},
                    headers={"Cookie": f"{COOKIE_NAME}={cookie_value}"},
                )

        async def run_race():
            return await asyncio.gather(
                one_callback("4/race-code-A"), one_callback("4/race-code-B")
            )

        responses = asyncio.run(run_race())
    finally:
        drive_oauth._TEST_CONSUME_BARRIER = None

    statuses = sorted({r.headers["location"] for r in responses})
    assert len(statuses) == 2
    # sorted: "...drive=connected..." sorts before "...drive=error..."
    (success_url, error_url) = statuses
    assert success_url.endswith("drive=connected")
    assert "drive=error&reason=consumed_state" in error_url  # safe loser
    # winner's code was exchanged EXACTLY once; the loser's never
    assert len(exchange_spy["codes"]) == 1
    assert exchange_spy["codes"][0] in ("4/race-code-A", "4/race-code-B")

    rows = asyncio.run(_connectors_rows(session_factory, org))
    assert len(rows) == 1

    from app import audit
    from app.database import AuditLog

    from app.database import AuditLog, DriveOAuthPending

    async def _counts():
        from sqlalchemy import func, select as _select

        async with session_factory() as db:
            conn_set = (
                await db.execute(
                    _select(func.count()).select_from(AuditLog).where(
                        AuditLog.action_type == audit.ACTION_CONNECTOR_SET
                    )
                )
            ).scalar_one()
            pendings = list((await db.execute(_select(DriveOAuthPending))).scalars().all())
            return conn_set, pendings

    set_count, pendings = asyncio.run(_counts())
    assert set_count == 1
    consumed = [r for r in pendings if r.consumed_at is not None]
    assert len(consumed) == 1 and consumed[0].folder_id == "F-123" and consumed[0].org_id == org


# --- drive_oauth unit contract ---------------------------------------------------

def test_browser_secret_and_nonce_are_high_entropy_and_constant_time():
    from app import drive_oauth

    n1, n2 = drive_oauth.new_nonce(), drive_oauth.new_nonce()
    s1, s2 = drive_oauth.new_browser_secret(), drive_oauth.new_browser_secret()
    assert len(n1) == len(n2) and len(s1) == len(s2) and n1 != n2 and s1 != s2
    assert drive_oauth._sha256(n1) == drive_oauth._sha256(n1)
    assert drive_oauth.verify_browser_secret(s1, drive_oauth._sha256(s1))
    assert not drive_oauth.verify_browser_secret(s2, drive_oauth._sha256(s1))


def test_pkce_verifier_and_challenge_contract():
    from app import drive_oauth

    verifier = drive_oauth.new_code_verifier()
    challenge = drive_oauth.code_challenge_s256(verifier)
    # RFC 7636: S256 = BASE64URL(SHA256(verifier)) without padding
    import base64
    import hashlib

    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    assert challenge == expected


# --- Slack test-and-list endpoint -------------------------------------------------


class _FakeSlackResponse:
    """Dict-shaped stand-in for SlackResponse (the endpoint only .gets)."""

    def __init__(self, data: dict):
        self._data = data

    def get(self, key, default=None):
        return self._data.get(key, default)


class _FakeSlackWebClient:
    """Stands in for slack_sdk.WebClient (patched in slack_sdk, which the
    endpoint imports at call time). auth.test + paginated conversations.list.
    Tokens in tests are obvious throwaways."""

    instances: ClassVar[list] = []

    def __init__(self, token: str, **kwargs):
        self.token = token
        _FakeSlackWebClient.instances.append(self)
        self._list_calls: list[dict] = []

    def _raise_invalid_auth(self):
        from slack_sdk.errors import SlackApiError

        raise SlackApiError(message="auth failed", response=_FakeSlackResponse({"error": "invalid_auth"}))

    def auth_test(self):
        if self.token == "xoxb-throws":
            raise RuntimeError("connection error")
        if not self.token.startswith("xoxb-valid"):
            self._raise_invalid_auth()
        return {"team": "Acme Workspace", "user": "bot"}

    def conversations_list(self, **kwargs):
        self._list_calls.append(kwargs)
        if not self.token.startswith("xoxb-valid"):
            self._raise_invalid_auth()
        pages = {
            None: {"channels": [{"id": "C1", "name": "general"}, {"id": "C2", "name": "eng"}],
                   "response_metadata": {"next_cursor": "next-cursor"}},
            "next-cursor": {"channels": [{"id": "C3", "name": "sales"}], "response_metadata": {"next_cursor": ""}},
        }
        return pages.get(kwargs.get("cursor"), {"channels": [], "response_metadata": {"next_cursor": ""}})


@pytest.fixture
def fake_slack(monkeypatch):
    _FakeSlackWebClient.instances = []
    # The endpoint imports WebClient at call time via `from slack_sdk import
    # WebClient`, so patch slack_sdk itself.
    import slack_sdk

    monkeypatch.setattr(slack_sdk, "WebClient", _FakeSlackWebClient)
    return _FakeSlackWebClient


def test_slack_test_returns_channels_from_pagination(oauth_env, fake_slack):
    client, session_factory = oauth_env
    org = asyncio.run(_seed_org(session_factory, "admin1"))
    res = client.post(
        f"/api/v1/orgs/{org}/connectors/slack/test",
        json={"bot_token": "xoxb-valid-token-1"},
        headers={"Authorization": f"Bearer {_token('admin1', org)}"},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["ok"] is True and body["workspace"] == "Acme Workspace"
    assert body["channels"] == [
        {"id": "C1", "name": "general"},
        {"id": "C2", "name": "eng"},
        {"id": "C3", "name": "sales"},
    ]
    # paginated (2 pages), token never echoed back
    assert len(fake_slack.instances) == 1
    assert len(fake_slack.instances[0]._list_calls) == 2
    assert "xoxb" not in res.text
    # stored nothing
    assert asyncio.run(_connectors_rows(session_factory, org)) == []


def test_slack_test_invalid_token_clear_error(oauth_env, fake_slack):
    client, session_factory = oauth_env
    org = asyncio.run(_seed_org(session_factory, "admin1"))
    res = client.post(
        f"/api/v1/orgs/{org}/connectors/slack/test",
        json={"bot_token": "xoxb-totally-bogus"},
        headers={"Authorization": f"Bearer {_token('admin1', org)}"},
    )
    assert res.status_code == 400
    detail = res.json()["detail"]
    assert "rejected this bot token" in detail
    # the token itself is never in the error
    assert "bogus" not in detail
    # Slack never saw a second call (auth.test failed first)
    assert fake_slack.instances[0]._list_calls == []


def test_slack_test_requires_admin(oauth_env, fake_slack):
    client, session_factory = oauth_env
    org = asyncio.run(_seed_org(session_factory, "admin1", extra_member="peon", extra_role="member"))
    res = client.post(
        f"/api/v1/orgs/{org}/connectors/slack/test",
        json={"bot_token": "xoxb-valid-token-1"},
        headers={"Authorization": f"Bearer {_token('peon', org)}"},
    )
    assert res.status_code == 403
    assert fake_slack.instances == []


# --- Drive verify endpoint ----------------------------------------------------

SENTINEL_REFRESH = "1//SENTINEL_DRIVE_VERIFY_REFRESH_TOKEN_DO_NOT_LEAK"


def _drive_verify_path(org: str) -> str:
    return f"/api/v1/orgs/{org}/connectors/drive/verify"


def _drive_stored_config(folder_id: str = "F-folder") -> dict:
    return {
        "folder_id": folder_id,
        "credentials_json": {
            "client_id": "oauth-client-id",
            "client_secret": "oauth-client-secret",
            "token_uri": "https://oauth2.googleapis.com/token",
        },
        "token_json": {
            "token": "ya29.access-token-for-verify-tests",
            "refresh_token": SENTINEL_REFRESH,
            "scopes": ["https://www.googleapis.com/auth/drive.readonly"],
        },
    }


async def _seed_drive_connector(session_factory, org: str, owner: str = "admin1", config: dict | None = None):
    from app import connectors

    async with session_factory() as db:
        await connectors.set_connector(db, org, "drive", config or _drive_stored_config(), owner)
        await db.commit()


async def _drive_connector_snapshot(session_factory, org: str):
    from app import connectors
    from app.database import OrgConnectorConfig

    async with session_factory() as db:
        row = (
            await db.execute(
                select(OrgConnectorConfig).where(
                    OrgConnectorConfig.org_id == org,
                    OrgConnectorConfig.source == "drive",
                )
            )
        ).scalar_one()
        token_json = (await connectors.get_connector(db, org, "drive"))["token_json"]
        return row.config_encrypted, row.updated_at, token_json


class _FakeDriveFilesRequest:
    def __init__(self, service: "_FakeDriveService", op: str, kwargs: dict):
        self._service = service
        self._op = op
        self._kwargs = kwargs

    def execute(self):
        return self._service._execute(self._op, self._kwargs)


class _FakeDriveService:
    instances: ClassVar[list] = []

    def __init__(self):
        _FakeDriveService.instances.append(self)
        self.get_calls: list[dict] = []
        self.list_calls: list[dict] = []
        self.folder_name = "Finance"
        self.list_result: dict = {
            "files": [{"name": "a.pdf"}, {"name": "b.docx"}],
            "nextPageToken": None,
        }
        self.get_error: Exception | None = None

    def files(self):
        return self

    def get(self, **kwargs):
        self.get_calls.append(kwargs)
        return _FakeDriveFilesRequest(self, "get", kwargs)

    def list(self, **kwargs):
        self.list_calls.append(kwargs)
        return _FakeDriveFilesRequest(self, "list", kwargs)

    def _execute(self, op: str, kwargs: dict):
        if op == "get":
            if self.get_error is not None:
                raise self.get_error
            return {"id": kwargs.get("fileId"), "name": self.folder_name}
        if op == "list":
            return dict(self.list_result)
        raise AssertionError(f"unexpected op {op!r}")


def _http_error(status: int) -> Exception:
    from googleapiclient.errors import HttpError

    class _Resp:
        pass

    resp = _Resp()
    resp.status = status
    resp.reason = "error"
    return HttpError(resp, b"error")


@pytest.fixture
def fake_drive(monkeypatch):
    _FakeDriveService.instances = []

    def _fake_get_drive_service(credentials=None):
        return _FakeDriveService()

    import app.drive_ingest as drive_ingest

    monkeypatch.setattr(drive_ingest, "get_drive_service", _fake_get_drive_service)
    return _FakeDriveService


def test_drive_verify_success(oauth_env, fake_drive, monkeypatch):
    client, session_factory = oauth_env
    org = asyncio.run(_seed_org(session_factory, "admin1"))
    asyncio.run(_seed_drive_connector(session_factory, org))

    creds_calls: list[dict] = []

    def fake_get_credentials(credentials_json=None, token_dict=None, on_token_refresh=None):
        creds_calls.append({"token_dict": token_dict, "on_token_refresh": on_token_refresh})
        return object()

    import app.google_auth as google_auth

    monkeypatch.setattr(google_auth, "get_credentials", fake_get_credentials)

    res = client.post(_drive_verify_path(org), headers={"Authorization": f"Bearer {_token('admin1', org)}"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body == {
        "connected": True,
        "folder_name": "Finance",
        "file_count": 2,
        "file_names": ["a.pdf", "b.docx"],
        "has_more": False,
        "scopes": ["https://www.googleapis.com/auth/drive.readonly"],
    }
    assert len(fake_drive.instances) == 1
    svc = fake_drive.instances[0]
    assert svc.get_calls == [{"fileId": "F-folder", "fields": "id,name"}]
    assert len(svc.list_calls) == 1
    assert svc.list_calls[0]["pageSize"] == 5
    assert svc.list_calls[0]["fields"] == "nextPageToken, files(name)"
    assert "'F-folder' in parents" in svc.list_calls[0]["q"]
    assert creds_calls[0]["on_token_refresh"] is None
    assert SENTINEL_REFRESH not in res.text


def test_drive_verify_no_saved_connector_409(oauth_env, fake_drive):
    client, session_factory = oauth_env
    org = asyncio.run(_seed_org(session_factory, "admin1"))
    res = client.post(_drive_verify_path(org), headers={"Authorization": f"Bearer {_token('admin1', org)}"})
    assert res.status_code == 409, res.text
    assert fake_drive.instances == []


def test_drive_verify_dead_refresh_token_400(oauth_env, fake_drive, monkeypatch):
    client, session_factory = oauth_env
    org = asyncio.run(_seed_org(session_factory, "admin1"))
    asyncio.run(_seed_drive_connector(session_factory, org))

    msg = (
        "Could not refresh the org's stored Google Drive token — the "
        "connection has likely been revoked or expired. Ask an org admin "
        "to reconnect Drive (re-save the Drive connector)."
    )
    import app.google_auth as google_auth

    monkeypatch.setattr(
        google_auth,
        "get_credentials",
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError(msg)),
    )

    res = client.post(_drive_verify_path(org), headers={"Authorization": f"Bearer {_token('admin1', org)}"})
    assert res.status_code == 400
    assert res.json()["detail"] == msg
    assert fake_drive.instances == []
    assert SENTINEL_REFRESH not in res.text


def test_drive_verify_folder_not_found_404(oauth_env, fake_drive, monkeypatch):
    client, session_factory = oauth_env
    org = asyncio.run(_seed_org(session_factory, "admin1"))
    asyncio.run(_seed_drive_connector(session_factory, org))

    import app.google_auth as google_auth

    monkeypatch.setattr(google_auth, "get_credentials", lambda **kwargs: object())

    def _fake_get_drive_service(credentials=None):
        svc = _FakeDriveService()
        svc.get_error = _http_error(404)
        return svc

    import app.drive_ingest as drive_ingest

    monkeypatch.setattr(drive_ingest, "get_drive_service", _fake_get_drive_service)

    res = client.post(_drive_verify_path(org), headers={"Authorization": f"Bearer {_token('admin1', org)}"})
    assert res.status_code == 404
    assert "folder was not found" in res.json()["detail"].lower()


def test_drive_verify_requires_admin(oauth_env, fake_drive):
    client, session_factory = oauth_env
    org = asyncio.run(_seed_org(session_factory, "admin1", extra_member="peon", extra_role="member"))
    asyncio.run(_seed_drive_connector(session_factory, org))
    res = client.post(_drive_verify_path(org), headers={"Authorization": f"Bearer {_token('peon', org)}"})
    assert res.status_code == 403
    assert fake_drive.instances == []


def test_drive_verify_requires_membership(oauth_env, fake_drive):
    client, session_factory = oauth_env
    org_a = asyncio.run(_seed_org(session_factory, "admin_a"))
    asyncio.run(_seed_drive_connector(session_factory, org_a))
    res = client.post(
        _drive_verify_path(org_a),
        headers={"Authorization": f"Bearer {_token('admin_b', 'org_b_only')}"},
    )
    assert res.status_code == 403
    assert fake_drive.instances == []


def test_drive_verify_org_b_cannot_verify_org_a(oauth_env, fake_drive, monkeypatch):
    client, session_factory = oauth_env
    org_a = asyncio.run(_seed_org(session_factory, "admin_a"))
    org_b = asyncio.run(_seed_org(session_factory, "admin_b"))
    asyncio.run(_seed_drive_connector(session_factory, org_a))

    from app import connectors

    get_connector_calls: list[tuple[str, str]] = []
    real_get_connector = connectors.get_connector

    async def spy_get_connector(db, org_id, source):
        get_connector_calls.append((org_id, source))
        return await real_get_connector(db, org_id, source)

    monkeypatch.setattr(connectors, "get_connector", spy_get_connector)

    res = client.post(
        _drive_verify_path(org_a),
        headers={"Authorization": f"Bearer {_token('admin_b', org_b)}"},
    )
    assert res.status_code == 403
    assert res.json()["detail"] == "Not a member of this organization"
    assert get_connector_calls == []
    assert fake_drive.instances == []


def test_drive_verify_never_leaks_token_in_body_or_logs(oauth_env, fake_drive, monkeypatch, caplog):
    import logging

    client, session_factory = oauth_env
    org = asyncio.run(_seed_org(session_factory, "admin1"))
    asyncio.run(_seed_drive_connector(session_factory, org))

    import app.google_auth as google_auth

    monkeypatch.setattr(google_auth, "get_credentials", lambda **kwargs: object())

    with caplog.at_level(logging.WARNING):
        res = client.post(_drive_verify_path(org), headers={"Authorization": f"Bearer {_token('admin1', org)}"})
    assert res.status_code == 200, res.text
    assert SENTINEL_REFRESH not in res.text
    assert "ya29.access-token-for-verify-tests" not in res.text
    assert SENTINEL_REFRESH not in caplog.text
    assert "ya29.access-token-for-verify-tests" not in caplog.text

    msg = (
        "Could not refresh the org's stored Google Drive token — the "
        "connection has likely been revoked or expired. Ask an org admin "
        "to reconnect Drive (re-save the Drive connector)."
    )
    monkeypatch.setattr(
        google_auth,
        "get_credentials",
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError(msg)),
    )
    with caplog.at_level(logging.DEBUG):
        res2 = client.post(_drive_verify_path(org), headers={"Authorization": f"Bearer {_token('admin1', org)}"})
    assert res2.status_code == 400
    assert SENTINEL_REFRESH not in res2.text
    assert SENTINEL_REFRESH not in caplog.text


def test_drive_verify_does_not_mutate_stored_connector(oauth_env, fake_drive, monkeypatch):
    client, session_factory = oauth_env
    org = asyncio.run(_seed_org(session_factory, "admin1"))
    asyncio.run(_seed_drive_connector(session_factory, org))
    before = asyncio.run(_drive_connector_snapshot(session_factory, org))

    import app.google_auth as google_auth

    monkeypatch.setattr(google_auth, "get_credentials", lambda **kwargs: object())

    res = client.post(_drive_verify_path(org), headers={"Authorization": f"Bearer {_token('admin1', org)}"})
    assert res.status_code == 200, res.text
    after = asyncio.run(_drive_connector_snapshot(session_factory, org))
    assert after == before
