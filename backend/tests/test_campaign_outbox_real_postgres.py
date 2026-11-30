"""Safety invariants against a disposable, migrated PostgreSQL database."""

import asyncio
import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.tenant import TenantContext
from app.models.campaign_outbox import CampaignOutboxEvent
from app.services.campaign_outbox import (
    CampaignClaim,
    CampaignLeaseLostError,
    claim_next_campaign_event,
    finish_campaign_event,
    quarantine_expired_campaign_events,
    reserve_campaign_dispatch,
)
from app.services.campaign_registration import (
    CampaignRegistrationConflictError,
    register_campaign_recipient,
)
from app.services.campaign_review import CampaignReviewConflictError, review_campaign_event

URL = os.getenv("TEST_CAMPAIGN_OUTBOX_DB_URL")
pytestmark = pytest.mark.skipif(
    not URL, reason="requires a disposable migrated PostgreSQL database"
)


@pytest_asyncio.fixture
async def database():
    url = make_url(URL)
    if not url.database or not url.database.startswith("ragtest_"):
        raise RuntimeError("Refusing non-fixture database")
    engine = create_async_engine(URL, pool_size=5)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    tenant = uuid.uuid4()
    slug = "campaign" + tenant.hex[:12]
    async with engine.begin() as conn:
        assert await conn.scalar(text("SELECT current_database()")) == url.database
        await conn.execute(
            text(
                "INSERT INTO public.tenants (id,name,slug,region,status) VALUES (:id,'Fixture',:slug,'Test','active')"
            ),
            {"id": tenant, "slug": slug},
        )
    try:
        yield sessions, tenant
    finally:
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM public.audit_logs WHERE tenant_slug=:slug"), {"slug": slug}
            )
            await conn.execute(
                text("DELETE FROM public.campaign_outbox_events WHERE tenant_id=:tenant"),
                {"tenant": tenant},
            )
            await conn.execute(
                text("DELETE FROM public.admins WHERE tenant_id=:tenant"), {"tenant": tenant}
            )
            await conn.execute(
                text("DELETE FROM public.tenants WHERE id=:tenant"), {"tenant": tenant}
            )
        await engine.dispose()


async def insert_event(sessions, tenant):
    event = CampaignOutboxEvent(
        tenant_id=tenant,
        campaign_id=uuid.uuid4(),
        recipient_id=uuid.uuid4(),
        contact_id=uuid.uuid4(),
    )
    async with sessions() as session, session.begin():
        session.add(event)
    return event


@pytest.mark.asyncio
async def test_concurrent_claims_never_take_the_same_event(database):
    sessions, tenant = database
    await insert_event(sessions, tenant)

    async def claim():
        async with sessions() as session, session.begin():
            return await claim_next_campaign_event(session)

    claims = await asyncio.gather(claim(), claim())
    assert sum(claim is not None for claim in claims) == 1


@pytest.mark.asyncio
async def test_expired_claim_is_uncertain_and_cannot_be_retried(database):
    sessions, tenant = database
    event = await insert_event(sessions, tenant)
    async with sessions() as session, session.begin():
        claim = await claim_next_campaign_event(session)
    async with sessions() as session, session.begin():
        await session.execute(
            text(
                "UPDATE public.campaign_outbox_events SET lease_until=clock_timestamp()-interval '1 second' WHERE id=:id"
            ),
            {"id": event.id},
        )
    async with sessions() as session, session.begin():
        assert await quarantine_expired_campaign_events(session) == 1
    async with sessions() as session, session.begin():
        assert await claim_next_campaign_event(session) is None
        stored = await session.get(CampaignOutboxEvent, event.id)
        assert (stored.state, stored.attempts, stored.outcome_code) == (
            "uncertain",
            1,
            "lease_expired",
        )
        with pytest.raises(CampaignLeaseLostError):
            await finish_campaign_event(session, claim, provider_message_id="fixture-id")


@pytest.mark.asyncio
async def test_one_contact_per_campaign_is_enforced(database):
    sessions, tenant = database
    event = await insert_event(sessions, tenant)
    async with sessions() as session:
        session.add(
            CampaignOutboxEvent(
                tenant_id=tenant,
                campaign_id=event.campaign_id,
                recipient_id=uuid.uuid4(),
                contact_id=event.contact_id,
            )
        )
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()


@pytest.mark.asyncio
async def test_acceptance_is_tenant_bound_and_rolls_back_with_audit(database):
    sessions, tenant = database
    event = await insert_event(sessions, tenant)
    async with sessions() as session, session.begin():
        claim = await claim_next_campaign_event(session)
    async with sessions() as session, session.begin():
        await reserve_campaign_dispatch(session, claim)
    async with sessions() as session, session.begin():
        with pytest.raises(CampaignLeaseLostError):
            await reserve_campaign_dispatch(session, claim)
    forged = CampaignClaim(claim.id, uuid.uuid4(), claim.token)
    async with sessions() as session, session.begin():
        with pytest.raises(CampaignLeaseLostError):
            await finish_campaign_event(session, forged, provider_message_id="fixture-id")
    async with sessions() as session:
        await finish_campaign_event(session, claim, provider_message_id="fixture-id")
        await session.rollback()
    async with sessions() as session, session.begin():
        stored = await session.get(CampaignOutboxEvent, event.id)
        assert stored.state == "processing"
        await finish_campaign_event(session, claim, provider_message_id="fixture-id")
    async with sessions() as session:
        stored = await session.get(CampaignOutboxEvent, event.id)
        assert stored.state == "accepted"
        assert stored.provider_message_id == "fixture-id"


@pytest.mark.asyncio
async def test_uncertain_review_does_not_requeue(database, monkeypatch):
    sessions, tenant = database
    event = await insert_event(sessions, tenant)
    reviewer = uuid.uuid4()
    async with sessions() as session, session.begin():
        slug = await session.scalar(
            text("SELECT slug FROM public.tenants WHERE id=:id"), {"id": tenant}
        )
        await session.execute(
            text(
                "INSERT INTO public.admins (id,email,password_hash,full_name,role,tenant_id,is_active) VALUES (:id,:email,'fixture','Fixture','admin_tenant',:tenant,true)"
            ),
            {"id": reviewer, "email": f"{reviewer.hex}@fixture.test", "tenant": tenant},
        )
        claim = await claim_next_campaign_event(session)
    async with sessions() as session, session.begin():
        await finish_campaign_event(session, claim)
    monkeypatch.setattr("app.services.campaign_review.get_session_factory", lambda: sessions)
    context = TenantContext(
        id=tenant, slug=slug, name="Fixture", status="active", whatsapp_config=None
    )
    with pytest.raises(CampaignReviewConflictError):
        await review_campaign_event(
            context, event.id, uuid.uuid4(), action="resolve", decision="confirmed_not_sent"
        )
    assert (
        await review_campaign_event(
            context, event.id, reviewer, action="resolve", decision="confirmed_not_sent"
        )
        == "resolved"
    )
    async with sessions() as session, session.begin():
        assert await claim_next_campaign_event(session) is None
        stored = await session.get(CampaignOutboxEvent, event.id)
        assert (stored.state, stored.attempts, stored.review_decision) == (
            "resolved",
            1,
            "confirmed_not_sent",
        )


@pytest.mark.asyncio
async def test_registration_is_idempotent_and_checks_consent(database, monkeypatch):
    sessions, tenant = database
    admin, campaign, recipient, contact = (uuid.uuid4() for _ in range(4))
    async with sessions() as session, session.begin():
        slug = await session.scalar(
            text("SELECT slug FROM public.tenants WHERE id=:id"), {"id": tenant}
        )
        schema = "tenant_" + slug
        await session.execute(text(f'CREATE SCHEMA "{schema}"'))
        for table in ("campaigns", "campaign_recipients", "contacts"):
            await session.execute(
                text(
                    f'CREATE TABLE "{schema}"."{table}" (LIKE tenant_template."{table}" INCLUDING DEFAULTS INCLUDING CONSTRAINTS)'
                )
            )
        await session.execute(
            text(
                "INSERT INTO public.admins (id,email,password_hash,full_name,role,tenant_id,is_active) VALUES (:id,:email,'fixture','Fixture','admin_tenant',:tenant,true)"
            ),
            {"id": admin, "email": f"{admin.hex}@fixture.test", "tenant": tenant},
        )
        await session.execute(
            text(
                f"INSERT INTO \"{schema}\".contacts (id,phone,opt_in_status) VALUES (:id,'+212600000001','opted_in')"
            ),
            {"id": contact},
        )
        await session.execute(
            text(
                f"INSERT INTO \"{schema}\".campaigns (id,name,template_id,template_name,status,created_by) VALUES (:id,'Fixture','fixture','fixture','sending',:actor)"
            ),
            {"id": campaign, "actor": admin},
        )
        await session.execute(
            text(
                f"INSERT INTO \"{schema}\".campaign_recipients (id,campaign_id,contact_id,status) VALUES (:id,:campaign,:contact,'pending')"
            ),
            {"id": recipient, "campaign": campaign, "contact": contact},
        )
    try:
        monkeypatch.setattr(
            "app.services.campaign_registration.get_session_factory", lambda: sessions
        )
        context = TenantContext(
            id=tenant, slug=slug, name="Fixture", status="active", whatsapp_config=None
        )
        first = await register_campaign_recipient(
            context, campaign_id=campaign, recipient_id=recipient
        )
        assert (
            await register_campaign_recipient(context, campaign_id=campaign, recipient_id=recipient)
            == first
        )
        async with sessions() as session, session.begin():
            count = await session.scalar(
                text(
                    "SELECT count(*) FROM public.audit_logs WHERE tenant_slug=:slug AND action='campaign_queued' AND resource_id=:id"
                ),
                {"slug": slug, "id": str(first)},
            )
            assert count == 1
            await session.execute(
                text(f"UPDATE \"{schema}\".contacts SET opt_in_status='opted_out' WHERE id=:id"),
                {"id": contact},
            )
        with pytest.raises(CampaignRegistrationConflictError):
            await register_campaign_recipient(context, campaign_id=campaign, recipient_id=recipient)
    finally:
        async with sessions() as session, session.begin():
            await session.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
