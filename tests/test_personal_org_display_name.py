"""Personal org display names from verified token claims (Google / OIDC)."""
import asyncio

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.auth import AuthError
from app.orgs import (
    get_or_create_personal_org,
    get_organization,
    personal_org_id,
    personal_org_slug,
    resolve_auth_context,
)


@pytest_asyncio.fixture
async def org_db(monkeypatch, tmp_path):
    from app import database

    eng = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'personal_org.db'}")
    factory = async_sessionmaker(eng, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", eng)
    monkeypatch.setattr(database, "async_session", factory)

    async with eng.begin() as conn:
        await conn.run_sync(database.Base.metadata.create_all)

    try:
        yield factory
    finally:
        await eng.dispose()


async def _resolve(factory, user_id: str, display_name: str | None = None, org_candidate: str | None = None):
    async with factory() as db:
        ctx = await resolve_auth_context(db, user_id, org_candidate, display_name=display_name)
        await db.commit()
        org = await get_organization(db, ctx.org_id)
        return ctx, org


def test_new_user_with_given_name_gets_named_workspace(org_db):
    factory = org_db
    user = "111829191887255798055"

    ctx, org = asyncio.run(_resolve(factory, user, display_name="Ashaz"))

    assert org is not None
    assert org.name == "Ashaz's workspace"
    assert ctx.org_id == personal_org_id(user)
    assert org.slug == personal_org_slug(user)


def test_falls_back_to_name_claim(org_db):
    factory = org_db
    user = "google-sub-name-only"

    _, org = asyncio.run(_resolve(factory, user, display_name="Pat Example"))

    assert org.name == "Pat Example's workspace"


def test_falls_back_to_email_local_part_via_resolve(org_db):
    """display_name from deps uses email local part; org layer receives it."""
    factory = org_db
    user = "google-sub-email"

    _, org = asyncio.run(_resolve(factory, user, display_name="ashaz"))

    assert org.name == "ashaz's workspace"


def test_no_claims_gives_my_workspace_and_deterministic_id_slug(org_db):
    factory = org_db
    user = "numeric-only-sub"

    ctx, org = asyncio.run(_resolve(factory, user, display_name=None))

    assert org.name == "My workspace"
    assert ctx.org_id == personal_org_id(user)
    assert org.slug == personal_org_slug(user)


def test_heal_legacy_placeholder_name_on_next_resolve(org_db):
    factory = org_db
    user = "111829191887255798055"
    org_id = personal_org_id(user)

    async def _seed_placeholder():
        from app.database import Membership, Organization
        from app.orgs import ROLE_ADMIN

        async with factory() as db:
            db.add(
                Organization(
                    id=org_id,
                    name=f"{user}'s workspace",
                    slug=personal_org_slug(user),
                )
            )
            db.add(Membership(org_id=org_id, user_id=user, role=ROLE_ADMIN))
            await db.commit()

    asyncio.run(_seed_placeholder())

    _, org = asyncio.run(_resolve(factory, user, display_name="Ashaz"))
    assert org.name == "Ashaz's workspace"


def test_heal_legacy_placeholder_persists_in_fresh_session(org_db):
    """Rename on resolve must commit — not only update the in-memory instance."""
    factory = org_db
    user = "persist-heal-user"
    org_id = personal_org_id(user)

    async def _run():
        from app.database import Membership, Organization
        from app.orgs import ROLE_ADMIN

        async with factory() as db:
            db.add(
                Organization(
                    id=org_id,
                    name=f"{user}'s workspace",
                    slug=personal_org_slug(user),
                )
            )
            db.add(Membership(org_id=org_id, user_id=user, role=ROLE_ADMIN))
            await db.commit()

        async with factory() as db:
            await get_or_create_personal_org(db, user, display_name="Ashaz")

        async with factory() as db:
            org = await get_organization(db, org_id)
            assert org is not None
            assert org.name == "Ashaz's workspace"

    asyncio.run(_run())


def test_custom_org_name_not_renamed(org_db):
    factory = org_db
    user = "user-custom-name"
    org_id = personal_org_id(user)

    async def _seed_custom():
        from app.database import Membership, Organization
        from app.orgs import ROLE_ADMIN

        async with factory() as db:
            db.add(
                Organization(
                    id=org_id,
                    name="Custom Team",
                    slug=personal_org_slug(user),
                )
            )
            db.add(Membership(org_id=org_id, user_id=user, role=ROLE_ADMIN))
            await db.commit()

    asyncio.run(_seed_custom())

    _, org = asyncio.run(_resolve(factory, user, display_name="Ashaz"))
    assert org.name == "Custom Team"


def test_resolve_auth_context_with_org_candidate_still_requires_membership(org_db):
    factory = org_db

    async def _run():
        async with factory() as db:
            with pytest.raises(AuthError) as exc:
                await resolve_auth_context(db, "outsider", "org_not_theirs", display_name="Ashaz")
            assert exc.value.status_code == 403

    asyncio.run(_run())


def test_display_name_from_token_payload_in_deps():
    from app.deps import display_name_from_claims

    assert display_name_from_claims({"given_name": "Ashaz", "name": "Other"}) == "Ashaz"
    assert display_name_from_claims({"name": "Pat Example"}) == "Pat Example"
    assert display_name_from_claims({"email": "ashaz@example.com"}) == "ashaz"
    assert display_name_from_claims({"sub": "123"}) is None