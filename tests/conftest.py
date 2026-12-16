"""Shared test fixtures.

Sets a clean environment for hermetic tests. Tests that need specific config
overrides apply them via monkeypatch on the imported modules.
"""
import pytest


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://localhost:1")
    monkeypatch.setenv("OLLAMA_API_KEY", "test-key")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    monkeypatch.setenv("JWT_SECRET", "test-secret")
    monkeypatch.setenv("JWT_ALGORITHM", "HS256")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "")
    monkeypatch.setenv("CORS_ORIGINS", "*")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/15")
    monkeypatch.setenv("AUTH0_ENABLED", "false")
    monkeypatch.setenv("SCHEDULE_ENABLED", "false")

    import app.config as app_config

    monkeypatch.setattr(app_config, "JWT_SECRET", "test-secret", raising=False)
    monkeypatch.setattr(app_config, "GOOGLE_CLIENT_ID", "", raising=False)
    monkeypatch.setattr(app_config, "AUTH0_ENABLED", False, raising=False)

    try:
        from app import auth as app_auth

        monkeypatch.setattr(app_auth, "JWT_SECRET", "test-secret", raising=False)
        monkeypatch.setattr(app_auth, "GOOGLE_CLIENT_ID", "", raising=False)
        monkeypatch.setattr(app_auth, "AUTH0_ENABLED", False, raising=False)
    except ImportError:
        pass

    yield