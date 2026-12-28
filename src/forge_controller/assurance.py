from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field

from .models import AuthorityLevel, Capability, DecisionAction, DecisionClassification


class SemanticKind(StrEnum):
    IDEA = "idea"
    REQUIREMENT = "requirement"
    DECISION = "decision"
    COMPONENT = "component"
    INTERFACE = "interface"
    FILE = "file"
    TEST = "test"
    RISK = "risk"
    DOCUMENT = "document"
    SOURCE = "source"
    WIKI_PAGE = "wiki_page"
    KNOWLEDGE_PROPOSAL = "knowledge_proposal"
    TECHNOLOGY_CANDIDATE = "technology_candidate"
    CLAIM = "claim"


class SemanticNode(BaseModel):
    node_id: str = Field(default_factory=lambda: str(uuid4()))
    project_id: str
    kind: SemanticKind
    external_ref: str | None = None
    label: str
    data: dict[str, object] = Field(default_factory=dict)
    stale: bool = False


class SemanticEdge(BaseModel):
    edge_id: str = Field(default_factory=lambda: str(uuid4()))
    project_id: str
    source_id: str
    relationship: str
    target_id: str
    metadata: dict[str, object] = Field(default_factory=dict)


Realm = Literal["home", "business", "shared"]

# A decision id is part of an address and of what the owner is asked, so it is a plain name.
DECISION_ID_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}"


class DecisionStatus(StrEnum):
    OPEN = "OPEN"
    RESOLVED = "RESOLVED"
    SUPERSEDED = "SUPERSEDED"


class OwnerAnswer(BaseModel):
    """One answer of the owner, as recorded by Forge. Never changed afterwards."""

    # Unique for one press of a button, so that a repeated delivery is recognised.
    answer_id: str
    action: DecisionAction
    # Whom the channel authenticated, for example "telegram-user:123".
    actor: str
    channel: str
    answered_at: datetime


class DecisionRecord(BaseModel):
    decision_id: str
    project_id: str
    task_id: str | None = None
    question: str
    recommendation: str
    authority: AuthorityLevel
    classification: DecisionClassification | None = None
    status: DecisionStatus = DecisionStatus.OPEN
    owner_action: DecisionAction | None = None
    evidence_refs: list[str] = Field(default_factory=list)
    blocked_refs: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    resolved_at: datetime | None = None
    supersedes: str | None = None
    # The decision that replaced this one. The owner is told in the channel that asked.
    superseded_by: str | None = None
    # The capsule revision that the question is about. Without it, the answer is no evidence.
    capsule_revision: int | None = None
    # The only text that may leave Forge for the owner's phone. None keeps the question here.
    mobile_summary: str | None = None
    # Empty in records from before the owner credential, also when they have an owner_action.
    answers: list[OwnerAnswer] = Field(default_factory=list)
    # What the owner is told. None in records from before these fields.
    why_now: str | None = None
    yes_effect: str | None = None
    no_effect: str | None = None
    # As stated by the program that created the decision. Not verified.
    asked_by: str | None = None
    # Which side of the estate the question belongs to. None means unknown.
    realm: Realm | None = None
    # The evidence at creation. Answers can add to evidence_refs, so a repeated creation request
    # is compared with this. None in records that an older controller has written.
    opening_evidence_refs: list[str] | None = None


class CapabilityScoreRecord(BaseModel):
    score_id: str = Field(default_factory=lambda: str(uuid4()))
    deployment_id: str
    capability: Capability
    score: float = Field(ge=0, le=1)
    sample_count: int = Field(default=1, ge=1)
    uncertainty: float = Field(default=1.0, ge=0, le=1)
    source: str = "observed"
    observed_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    metadata: dict[str, object] = Field(default_factory=dict)


class LearningStatus(StrEnum):
    QUARANTINED = "QUARANTINED"
    EVALUATING = "EVALUATING"
    PROMOTED = "PROMOTED"
    REJECTED = "REJECTED"


class LearningCandidate(BaseModel):
    candidate_id: str = Field(default_factory=lambda: str(uuid4()))
    project_id: str
    lesson_type: str
    content: dict[str, object]
    provenance_refs: list[str] = Field(default_factory=list)
    status: LearningStatus = LearningStatus.QUARANTINED
    evaluation: dict[str, object] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
