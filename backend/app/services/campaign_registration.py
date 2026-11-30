"""Stage one campaign recipient in the durable outbox without sending."""

import uuid

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.core.database import get_session_factory, set_tenant_search_path
from app.core.tenant import TenantContext
from app.core.tenant_lifecycle import lock_active_tenant
from app.models.audit import AuditLog
from app.models.campaign import Campaign, CampaignRecipient
from app.models.campaign_outbox import CampaignOutboxEvent
from app.models.contact import Contact
from app.models.enums import CampaignStatus, OptInStatus, RecipientStatus


class CampaignRegistrationConflictError(RuntimeError):
    """The recipient cannot safely be staged for this campaign."""


async def register_campaign_recipient(
    tenant: TenantContext, *, campaign_id: uuid.UUID, recipient_id: uuid.UUID
) -> uuid.UUID:
    """Stage an eligible recipient once; the sender must recheck before dispatch.

    Registration is not a replacement for an authorized launch transaction.
    This primitive is not connected to the production API or a worker.
    """
    async with get_session_factory()() as session:
        await lock_active_tenant(session, tenant)
        session.sync_session.info["tenant_schema"] = tenant.db_schema
        await set_tenant_search_path(session, tenant.db_schema)
        campaign = (
            await session.execute(
                select(Campaign).where(Campaign.id == campaign_id).with_for_update()
            )
        ).scalar_one_or_none()
        if campaign is None or campaign.status != CampaignStatus.sending:
            raise CampaignRegistrationConflictError("Campaign is not sending")
        recipient = (
            await session.execute(
                select(CampaignRecipient)
                .where(
                    CampaignRecipient.id == recipient_id,
                    CampaignRecipient.campaign_id == campaign_id,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if recipient is None or recipient.status != RecipientStatus.pending:
            raise CampaignRegistrationConflictError("Campaign recipient unavailable")
        contact = (
            await session.execute(
                select(Contact).where(Contact.id == recipient.contact_id).with_for_update()
            )
        ).scalar_one_or_none()
        if contact is None or contact.opt_in_status != OptInStatus.opted_in:
            raise CampaignRegistrationConflictError("Contact consent unavailable")
        event_id = await session.scalar(
            insert(CampaignOutboxEvent)
            .values(
                tenant_id=tenant.id,
                campaign_id=campaign_id,
                recipient_id=recipient_id,
                contact_id=recipient.contact_id,
            )
            .on_conflict_do_nothing()
            .returning(CampaignOutboxEvent.id)
        )
        if event_id is None:
            event = (
                await session.execute(
                    select(CampaignOutboxEvent)
                    .where(
                        CampaignOutboxEvent.tenant_id == tenant.id,
                        CampaignOutboxEvent.campaign_id == campaign_id,
                        CampaignOutboxEvent.recipient_id == recipient_id,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if event is None or event.contact_id != recipient.contact_id:
                raise CampaignRegistrationConflictError("Recipient identity changed")
            event_id = event.id
        else:
            session.add(
                AuditLog(
                    tenant_slug=tenant.slug,
                    user_type="system",
                    action="campaign_queued",
                    resource_type="campaign_request",
                    resource_id=str(event_id),
                )
            )
        await session.commit()
        return event_id
