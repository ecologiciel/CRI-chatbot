"""SQLAlchemy models package.

Import all models here so Alembic can detect them for autogenerate.
As new model files are added, import them here.
"""

from app.core.database import Base
from app.models.admin import Admin
from app.models.agent_reply_outbox import AgentReplyOutboxEvent
from app.models.audit import AuditLog
from app.models.base import TimestampMixin, UUIDMixin
from app.models.campaign import Campaign, CampaignRecipient
from app.models.campaign_outbox import CampaignOutboxEvent
from app.models.contact import Contact
from app.models.conversation import Conversation, Message
from app.models.dossier import Dossier, DossierHistory
from app.models.dossier_import_request import DossierImportRequest
from app.models.enums import (
    AdminRole,
    AgentType,
    CampaignStatus,
    ContactSource,
    ConversationStatus,
    DossierStatut,
    EscalationPriority,
    EscalationStatus,
    EscalationTrigger,
    FeedbackRating,
    KBDocumentStatus,
    Language,
    MessageDirection,
    MessageType,
    OptInStatus,
    RecipientStatus,
    SyncProviderType,
    SyncSourceType,
    SyncStatus,
    TenantStatus,
    UnansweredStatus,
)
from app.models.escalation import Escalation
from app.models.feedback import Feedback, UnansweredQuestion
from app.models.incitation import IncentiveCategory, IncentiveItem
from app.models.kb import KBChunk, KBDocument
from app.models.notification_outbox import NotificationOutboxEvent
from app.models.notification_transition import NotificationTransition
from app.models.rag_evaluation import RAGEvaluationCase, RAGEvaluationRun
from app.models.sync import SyncConfig, SyncLog
from app.models.tenant import Tenant
from app.models.tenant_key import TenantKey
from app.models.whatsapp_inbox import WhatsAppInboxEvent
from app.models.whatsapp_status_inbox import WhatsAppStatusEvent
from app.models.whitelist import InternalWhitelist

__all__ = [
    # Base & mixins
    "Base",
    "UUIDMixin",
    "TimestampMixin",
    # Models
    "Admin",
    "AgentReplyOutboxEvent",
    "AuditLog",
    "Campaign",
    "CampaignRecipient",
    "CampaignOutboxEvent",
    "Contact",
    "Conversation",
    "Dossier",
    "DossierHistory",
    "DossierImportRequest",
    "Escalation",
    "Feedback",
    "IncentiveCategory",
    "IncentiveItem",
    "InternalWhitelist",
    "KBChunk",
    "KBDocument",
    "RAGEvaluationCase",
    "RAGEvaluationRun",
    "Message",
    "NotificationOutboxEvent",
    "NotificationTransition",
    "SyncConfig",
    "SyncLog",
    "Tenant",
    "TenantKey",
    "UnansweredQuestion",
    "WhatsAppInboxEvent",
    "WhatsAppStatusEvent",
    # Enums
    "AdminRole",
    "AgentType",
    "CampaignStatus",
    "ContactSource",
    "ConversationStatus",
    "DossierStatut",
    "EscalationPriority",
    "EscalationStatus",
    "EscalationTrigger",
    "FeedbackRating",
    "KBDocumentStatus",
    "Language",
    "MessageDirection",
    "MessageType",
    "OptInStatus",
    "RecipientStatus",
    "SyncProviderType",
    "SyncSourceType",
    "SyncStatus",
    "TenantStatus",
    "UnansweredStatus",
]
