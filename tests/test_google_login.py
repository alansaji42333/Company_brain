"""Google identity login: config hardening + ID token verification (tests first).

Hermetic — Google JWKS is faked by patching httpx.get; tokens are signed
locally with a throwaway RSA key.
"""
import sys
import time

import pytest
import pytest_asyncio
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jose import jwk, jwt

GOOGLE_CERTS_URL = "https://www.googleapis.com/oauth2/v3/certs"
LOGIN_CLIENT_ID = "company-brain-login-client-id"
# app.database passes pool_size on import; bootstrap with asyncpg, then swap to sqlite.
_DB_BOOTSTRAP_URL = "postgresql+asyncpg://u:p@127.0.0.1:5432/company_brain_test"


def _wire_sqlite_database(monkeypatch, tmp_path, filename: str):
    """Import app.database safely, then point it at an isolated sqlite file."""
    import app.config
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    if "app.database" not in sys.modules:
        monkeypatch.setattr(app.config, "DATABASE_URL", _DB_BOOTSTRAP_URL)

    from app import database

    eng = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / filename}")
    factory = async_sessionmaker(eng, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", eng)
    monkeypatch.setattr(database, "async_session", factory)
    return database, eng


def _patch_google_client_id(monkeypatch, value: str) -> None:
    """GOOGLE_CLIENT_ID is added in implementation; tests install it with raising=False."""
    import app.config
    from app import auth

    monkeypatch.setattr(app.config, "GOOGLE_CLIENT_ID", value, raising=False)
    monkeypatch.setattr(auth, "GOOGLE_CLIENT_ID", value, raising=False)


def _base_config_ready(monkeypatch):
    monkeypatch.setattr("app.config.OLLAMA_API_KEY", "test-key")
    monkeypatch.setattr("app.config.OLLAMA_BASE_URL", "http://localhost:1")
    monkeypatch.setattr("app.config.LLM_MODEL", "test-model")
    monkeypatch.setattr("app.config.DATABASE_URL", "postgresql+asyncpg://u:p@localhost:5432/db")


def _google_login_ready(
    monkeypatch,
    *,
    google_client_id: str = LOGIN_CLIENT_ID,
    cors: str = "http://localhost:5173",
    jwt_secret: str = "",
):
    _base_config_ready(monkeypatch)
    monkeypatch.setattr("app.config.AUTH0_ENABLED", False)
    monkeypatch.setattr("app.config.JWT_SECRET", jwt_secret)
    _patch_google_client_id(monkeypatch, google_client_id)
    monkeypatch.setattr("app.config.CORS_ORIGINS", cors)
    monkeypatch.setattr("app.config.GOOGLE_OAUTH_CLIENT_ID", "drive-oauth-client-id")
    monkeypatch.setattr("app.config.GOOGLE_OAUTH_CLIENT_SECRET", "drive-oauth-client-secret")
    monkeypatch.setattr("app.config.GOOGLE_OAUTH_REDIRECT_URI", "http://localhost:8000/api/v1/connectors/drive/oauth/callback")
    monkeypatch.setattr("app.config.FRONTEND_URL", "http://localhost:5173")


@pytest.fixture
def google_signing(monkeypatch):
    """RSA keypair + mocked Google certs endpoint + GOOGLE_CLIENT_ID wired in."""
    from app import auth

    private_key = rsa.generate_private_key(
        public_exponent=65537, key_size=2048, backend=default_backend()
    )
    public_key = private_key.public_key()
    jwk_dict = jwk.construct(public_key, algorithm="RS256").to_dict()
    jwk_dict["kid"] = "test-google-kid"
    jwk_dict["alg"] = "RS256"
    jwk_dict["use"] = "sig"

    pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )

    def _httpx_get(url, timeout=10.0):
        if url == GOOGLE_CERTS_URL:
            class _Resp:
                def raise_for_status(self):
                    return None

                def json(self):
                    return {"keys": [jwk_dict]}

            return _Resp()
        raise AssertionError(f"unexpected httpx.get URL: {url}")

    monkeypatch.setattr(auth.httpx, "get", _httpx_get)
    monkeypatch.setattr(auth, "_google_jwks_cache", {"fetched_at": 0.0, "keys": []})
    _patch_google_client_id(monkeypatch, LOGIN_CLIENT_ID)
    monkeypatch.setattr("app.config.JWT_SECRET", "")
    monkeypatch.setattr(auth, "JWT_SECRET", "")
    monkeypatch.setattr("app.config.AUTH0_ENABLED", False)
    monkeypatch.setattr(auth, "AUTH0_ENABLED", False)

    def _sign(**overrides) -> str:
        now = int(time.time())
        payload = {
            "iss": "https://accounts.google.com",
            "aud": LOGIN_CLIENT_ID,
            "sub": "google-sub-12345",
            "exp": now + 3600,
            "iat": now,
        }
        payload.update(overrides)
        return jwt.encode(
            payload,
            pem.decode("utf-8"),
            algorithm="RS256",
            headers={"kid": "test-google-kid"},
        )

    return _sign


# --- validate_config --------------------------------------------------------


def test_validate_config_requires_an_identity_provider(monkeypatch):
    from app.config import validate_config

    _base_config_ready(monkeypatch)
    monkeypatch.setattr("app.config.AUTH0_ENABLED", False)
    monkeypatch.setattr("app.config.JWT_SECRET", "")
    _patch_google_client_id(monkeypatch, "")
    with pytest.raises(RuntimeError, match="GOOGLE_CLIENT_ID|JWT_SECRET|identity"):
        validate_config()


def test_validate_config_google_refuses_wildcard_cors(monkeypatch):
    from app.config import validate_config

    _google_login_ready(monkeypatch, cors="*")
    with pytest.raises(RuntimeError, match="CORS_ORIGINS"):
        validate_config()


def test_validate_config_google_requires_drive_oauth_and_frontend(monkeypatch):
    from app.config import validate_config

    _google_login_ready(monkeypatch)
    for var in ("GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET", "GOOGLE_OAUTH_REDIRECT_URI"):
        with monkeypatch.context() as m:
            m.setattr("app.config." + var, "")
            with pytest.raises(RuntimeError, match=var):
                validate_config()

    monkeypatch.setattr("app.config.FRONTEND_URL", "")
    with pytest.raises(RuntimeError, match="FRONTEND_URL"):
        validate_config()


def test_validate_config_google_ready_passes(monkeypatch):
    from app.config import validate_config

    _google_login_ready(monkeypatch)
    validate_config()


# --- verification (no raw-token fallback) -----------------------------------


def test_arbitrary_bearer_rejected_without_jwt_secret(google_signing):
    from app.auth import AuthError, verify_token_payload

    with pytest.raises(AuthError) as exc:
        verify_token_payload("totally-not-a-real-token")
    assert exc.value.status_code == 401


def test_verify_google_id_token_returns_sub(google_signing):
    from app.auth import verify_token, verify_token_payload

    token = google_signing()
    payload = verify_token_payload(token)
    assert payload["sub"] == "google-sub-12345"
    assert verify_token(token) == "google-sub-12345"


def test_google_token_wrong_audience_rejected(google_signing):
    from app.auth import AuthError, verify_token_payload

    token = google_signing(aud="wrong-client-id.apps.googleusercontent.com")
    with pytest.raises(AuthError) as exc:
        verify_token_payload(token)
    assert exc.value.status_code == 401


def test_google_token_wrong_issuer_rejected(google_signing):
    from app.auth import AuthError, verify_token_payload

    token = google_signing(iss="https://evil.example/")
    with pytest.raises(AuthError) as exc:
        verify_token_payload(token)
    assert exc.value.status_code == 401


@pytest_asyncio.fixture
async def google_api(monkeypatch, tmp_path, google_signing):
    from fastapi.testclient import TestClient

    from app import auth

    _google_login_ready(monkeypatch)
    _patch_google_client_id(monkeypatch, LOGIN_CLIENT_ID)
    monkeypatch.setattr("app.config.JWT_SECRET", "")
    monkeypatch.setattr(auth, "JWT_SECRET", "")

    database, eng = _wire_sqlite_database(monkeypatch, tmp_path, "google_login.db")

    async with eng.begin() as conn:
        await conn.run_sync(database.Base.metadata.create_all)

    from app.server import app

    app.state.redis = None
    client = TestClient(app)
    try:
        yield client, google_signing
    finally:
        await eng.dispose()


def test_orgs_me_accepts_valid_google_id_token(google_api):
    client, sign = google_api
    token = sign(sub="brand-new-google-user")
    res = client.get("/api/v1/orgs/me", headers={"Authorization": f"Bearer {token}"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["user_id"] == "brand-new-google-user"