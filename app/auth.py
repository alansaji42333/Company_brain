"""Authentication helpers.

Identity providers (see config): Auth0 RS256, Google ID tokens (RS256),
or shared-secret HS256 for local dev/tests. Each verifies the bearer token
and yields a `user_id` from the `sub` claim. Organization resolution
happens in app.orgs.resolve_auth_context, which verifies a real membership so
a JWT `org_id` claim (or X-Org-Id header) is never trusted on its own.
"""
import time
from dataclasses import dataclass
from typing import Callable

import httpx
from jose import JWTError, jwt

from app.config import (
    AUTH0_AUDIENCE,
    AUTH0_DOMAIN,
    AUTH0_ENABLED,
    AUTH0_JWKS_CACHE_TTL,
    GOOGLE_CLIENT_ID,
    JWT_ALGORITHM,
    JWT_SECRET,
)

_GOOGLE_CERTS_URL = "https://www.googleapis.com/oauth2/v3/certs"
_GOOGLE_ISSUERS = frozenset({"https://accounts.google.com", "accounts.google.com"})

_auth0_jwks_cache: dict = {"fetched_at": 0.0, "keys": []}
_google_jwks_cache: dict = {"fetched_at": 0.0, "keys": []}


@dataclass(frozen=True)
class AuthContext:
    """Resolved identity for a request: user + verified org membership + role."""
    user_id: str
    org_id: str
    role: str


class AuthError(Exception):
    def __init__(self, detail: str, status_code: int = 401):
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


def _auth0_jwks_url() -> str:
    return f"https://{AUTH0_DOMAIN}/.well-known/jwks.json"


def _fetch_jwks(url: str, cache: dict, *, provider: str) -> list[dict]:
    now = time.time()
    if cache["keys"] and (now - cache["fetched_at"]) < AUTH0_JWKS_CACHE_TTL:
        return cache["keys"]
    try:
        resp = httpx.get(url, timeout=10.0)
        resp.raise_for_status()
    except Exception as e:
        raise AuthError(f"Unable to fetch {provider} JWKS: {e}", 503)
    keys = resp.json().get("keys", [])
    cache["fetched_at"] = now
    cache["keys"] = keys
    return keys


def _verify_rs256_jwks_token(
    token: str,
    *,
    jwks_url: str,
    cache: dict,
    provider: str,
    audience: str | None,
    issuer: str | list[str],
) -> dict:
    try:
        unverified_header = jwt.get_unverified_header(token)
    except JWTError:
        raise AuthError("Malformed token header")

    kid = unverified_header.get("kid")
    if not kid:
        raise AuthError(f"Token missing 'kid' header — not a {provider} token")
    keys = _fetch_jwks(jwks_url, cache, provider=provider)
    signing_key = next((k for k in keys if k.get("kid") == kid), None)
    if signing_key is None:
        raise AuthError("Signing key not found in JWKS", 401)

    try:
        payload = jwt.decode(
            token,
            signing_key,
            algorithms=["RS256"],
            audience=audience if audience else None,
            issuer=issuer,
        )
    except JWTError as e:
        raise AuthError(f"Invalid {provider} token: {e}")

    if not payload.get("sub"):
        raise AuthError("Token missing 'sub' claim")
    return payload


def _verify_auth0_token(token: str) -> dict:
    return _verify_rs256_jwks_token(
        token,
        jwks_url=_auth0_jwks_url(),
        cache=_auth0_jwks_cache,
        provider="Auth0",
        audience=AUTH0_AUDIENCE if AUTH0_AUDIENCE else None,
        issuer=f"https://{AUTH0_DOMAIN}/",
    )


def _verify_google_token(token: str) -> dict:
    if not GOOGLE_CLIENT_ID:
        raise AuthError("Google Sign-In is not configured", 500)
    return _verify_rs256_jwks_token(
        token,
        jwks_url=_GOOGLE_CERTS_URL,
        cache=_google_jwks_cache,
        provider="Google",
        audience=GOOGLE_CLIENT_ID,
        issuer=list(_GOOGLE_ISSUERS),
    )


def _verify_shared_secret_token(token: str) -> dict:
    if not JWT_SECRET:
        raise AuthError("No JWT_SECRET configured for shared-secret mode", 500)
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
    except JWTError:
        raise AuthError("Invalid or expired token")
    if not payload.get("sub"):
        raise AuthError("Token missing 'sub' claim")
    return payload


def _route_verifier(token: str) -> Callable[[str], dict]:
    """Pick exactly one verifier from unverified header/claims (routing only)."""
    try:
        header = jwt.get_unverified_header(token)
        claims = jwt.get_unverified_claims(token)
    except JWTError:
        raise AuthError("Malformed token")

    alg = header.get("alg", "")
    iss = claims.get("iss", "")

    if AUTH0_ENABLED:
        return _verify_auth0_token
    if alg == JWT_ALGORITHM and JWT_SECRET:
        return _verify_shared_secret_token
    if GOOGLE_CLIENT_ID and iss in _GOOGLE_ISSUERS:
        return _verify_google_token
    raise AuthError("Invalid or unsupported token")


def _decode_payload(token: str) -> dict:
    """Verify a token and return its full claims payload (never trusts them)."""
    if not token:
        raise AuthError("Empty token")
    verifier = _route_verifier(token)
    return verifier(token)


def verify_token(token: str) -> str:
    """Verify a bearer token and return the user_id."""
    return str(_decode_payload(token).get("sub") or "")


def verify_token_payload(token: str) -> dict:
    """Verify a bearer token and return its decoded claims payload.

    The payload (e.g. an `org_id` claim) must never be trusted alone —
    callers must still verify an actual membership in the resolved org.
    """
    return _decode_payload(token)