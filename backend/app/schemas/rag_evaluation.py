"""API schemas for tenant-scoped, non-blocking RAG evaluation."""

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator


class RAGEvaluationCaseCreate(BaseModel):
    query: str = Field(..., min_length=1, max_length=5000)
    language: str = Field(default="fr", pattern=r"^(fr|ar|en)$")
    expected_document_ids: list[uuid.UUID] = Field(default_factory=list)
    expects_abstention: bool = False


class RAGEvaluationCaseResponse(RAGEvaluationCaseCreate):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    is_active: bool
    human_faithfulness: bool | None
    created_at: datetime
    updated_at: datetime


class RAGEvaluationRunResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    case_count: int
    metrics: dict
    triggered_by: uuid.UUID | None
    created_at: datetime

    @field_validator("metrics")
    @classmethod
    def distinguish_proxy_from_observed_behavior(cls, metrics: dict) -> dict:
        """Do not re-expose historical retrieval proxies as observed outcomes."""
        cleaned = dict(metrics)
        if cleaned.get("mode") == "monitoring_non_blocking":
            cleaned["abstention_accuracy"] = None
            cleaned["observed_abstention_cases"] = 0
            cleaned["answer_citation_accuracy"] = None
        return cleaned
