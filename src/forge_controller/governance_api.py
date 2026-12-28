from __future__ import annotations

import os
import re
from hmac import compare_digest
from typing import Literal, Self

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .assurance import DECISION_ID_PATTERN, DecisionRecord, DecisionStatus
from .contracts import TrustEnvelope
from .decision import classify_decision
from .governance import (
    DecisionPrompt,
    DecisionTransition,
    DenialOutcome,
    DenialState,
    GovernanceError,
    apply_owner_action,
    build_decision_prompt,
)
from .governance_store import GovernanceDenialStore
from .models import DecisionAction, DecisionClassification, DecisionRequest, Sensitivity
from .repository import AssuranceRepository, DecisionConflict
from .trust_gateway import SourceDescriptor, TrustGateway, TrustGatewayError

# Held only by the service that authenticates the owner. See ADR-0014.
OWNER_ACTION_KEY = "FORGE_OWNER_ACTION_KEY"
_MIN_KEY_LENGTH = 32

router = APIRouter(prefix="/v1/governance", tags=["governance"])

_API_SOURCE_KINDS = {
    "browser",
    "email",
    "github",
    "github_connector",
    "mcp_external",
    "package_metadata",
    "subagent_output",
    "web",
    "webhook",
}


class TrustIngestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    project_id: str
    task_id: str | None = None
    content_ref: str
    content: str
    source: SourceDescriptor
    sensitivity: Sensitivity = Sensitivity.PUBLIC
    parent_envelope_ids: list[str] = Field(default_factory=list, max_length=64)


class DecisionCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    project_id: str
    task_id: str | None = None
    decision: DecisionRequest
    evidence_refs: list[str] = Field(default_factory=list, max_length=64)
    blocked_refs: list[str] = Field(default_factory=list, max_length=64)
    why_now: str
    yes_effect: str
    no_effect: str
    # An open decision of the same task about an older target. It is closed in the same step.
    supersedes: str | None = Field(default=None, max_length=128)
    capsule_revision: int | None = Field(default=None, ge=1)
    # What the owner reads on the phone. Only the control plane can state that it is safe there.
    mobile_summary: str | None = Field(default=None, max_length=600)

    @model_validator(mode="after")
    def check_names(self) -> Self:
        if not re.fullmatch(DECISION_ID_PATTERN, self.decision.id):
            raise ValueError("decision id may hold only letters, digits, '.', '_', ':' and '-'")
        if self.capsule_revision is not None and not self.task_id:
            raise ValueError("capsule_revision requires task_id")
        if self.mobile_summary is not None and not self.mobile_summary.strip():
            raise ValueError("mobile_summary must not be empty")
        return self


class DecisionCreateResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    record: DecisionRecord
    classification: DecisionClassification
    prompt: DecisionPrompt


class OwnerActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    action: DecisionAction
    actor: str = Field(min_length=1, max_length=128)
    channel: Literal["telegram"]
    answer_id: str = Field(min_length=1, max_length=255)
    answers_seen: int = Field(ge=0)
    evidence_refs: list[str] = Field(default_factory=list, max_length=64)


class DenialObserveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    project_id: str
    task_id: str
    signature: str = Field(min_length=1, max_length=255)
    reason: str = Field(min_length=1, max_length=4096)
    material: bool = False


class SafeAlternativeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    project_id: str
    task_id: str
    signature: str = Field(min_length=1, max_length=255)


def _repository(request: Request) -> AssuranceRepository:
    return request.app.state.repository


def _bearer(request: Request) -> str:
    authorization = request.headers.get("authorization", "")
    prefix = "Bearer "
    return authorization[len(prefix) :] if authorization.startswith(prefix) else ""


def _matches(supplied: str, expected: str | None) -> bool:
    return bool(supplied and expected) and compare_digest(supplied.encode(), expected.encode())


def _authorize_control(request: Request) -> None:
    expected = os.environ.get("FORGE_CONTROL_KEY")
    if not expected:
        raise HTTPException(status_code=503, detail="Forge control credential is not configured")
    if not _matches(_bearer(request), expected):
        raise HTTPException(status_code=401, detail="invalid Forge control credential")


def _separate_key(name: str) -> str | None:
    """The key, or None if it is absent, short, or also the value of another Forge key.

    A key that is a copy of the control key would give every holder of that key its rights.
    """
    value = os.environ.get(name, "")
    shared = any(
        other != name and other.startswith("FORGE_") and other.endswith("_KEY") and held == value
        for other, held in os.environ.items()
    )
    return None if shared or len(value) < _MIN_KEY_LENGTH else value


def _authorize_owner_action(request: Request) -> None:
    """Only the owner channel may record an answer. The control key is refused here."""
    expected = _separate_key(OWNER_ACTION_KEY)
    if expected is None:
        raise HTTPException(
            status_code=503, detail="Forge owner-action credential is not configured"
        )
    if not _matches(_bearer(request), expected):
        raise HTTPException(status_code=401, detail="invalid Forge owner-action credential")


def _authorize_decision_read(request: Request) -> None:
    """One decision: for the control plane, and for the owner channel that must show it."""
    if _matches(_bearer(request), _separate_key(OWNER_ACTION_KEY)):
        return
    _authorize_control(request)


@router.post("/trust/ingest", response_model=TrustEnvelope)
async def trust_ingest(payload: TrustIngestRequest, request: Request) -> TrustEnvelope:
    _authorize_control(request)
    if payload.source.kind not in _API_SOURCE_KINDS:
        raise HTTPException(
            status_code=403,
            detail="trusted owner/control-plane source classes are not accepted through generic ingestion",
        )
    repository = _repository(request)
    try:
        parents = await repository.trust_envelopes(payload.parent_envelope_ids)
        envelope = TrustGateway().ingest(
            project_id=payload.project_id,
            task_id=payload.task_id,
            content_ref=payload.content_ref,
            content=payload.content,
            source=payload.source,
            sensitivity=payload.sensitivity,
            parent_envelopes=parents,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, TrustGatewayError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await repository.record_trust_envelope(envelope)
    await repository.append_event(
        "trust.ingested",
        project_id=envelope.project_id,
        task_id=envelope.task_id,
        payload={
            "envelope_id": envelope.envelope_id,
            "trust": envelope.trust,
            "taint": envelope.taint,
            "source_kind": payload.source.kind,
        },
    )
    return envelope


@router.post("/decisions", response_model=DecisionCreateResponse)
async def decision_create(
    payload: DecisionCreateRequest,
    request: Request,
) -> DecisionCreateResponse:
    _authorize_control(request)
    classification = classify_decision(payload.decision)
    proposed = DecisionRecord(
        decision_id=payload.decision.id,
        project_id=payload.project_id,
        task_id=payload.task_id,
        question=payload.decision.question,
        recommendation=payload.decision.recommendation,
        authority=classification.authority,
        classification=classification,
        evidence_refs=list(dict.fromkeys(payload.evidence_refs)),
        blocked_refs=list(dict.fromkeys(payload.blocked_refs)),
        supersedes=payload.supersedes,
        capsule_revision=payload.capsule_revision,
        mobile_summary=payload.mobile_summary,
        opening_evidence_refs=list(dict.fromkeys(payload.evidence_refs)),
    )
    repository = _repository(request)
    try:
        created = await repository.create_decision(proposed)
    except DecisionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    record = proposed
    if not created:
        existing = await repository.get_decision(proposed.decision_id)
        assert existing is not None  # decisions are never deleted
        if existing.status is not DecisionStatus.OPEN:
            raise HTTPException(status_code=409, detail="decision id already resolved or superseded")
        if not _same_decision_intent(existing, proposed):
            raise HTTPException(status_code=409, detail="decision id already exists with different content")
        record = existing
    prompt = build_decision_prompt(
        record,
        classification,
        why_now=payload.why_now,
        yes_effect=payload.yes_effect,
        no_effect=payload.no_effect,
    )
    return DecisionCreateResponse(record=record, classification=classification, prompt=prompt)


@router.get("/decisions/{decision_id}", response_model=DecisionRecord)
async def decision_get(decision_id: str, request: Request) -> DecisionRecord:
    _authorize_decision_read(request)
    record = await _repository(request).get_decision(decision_id)
    if record is None:
        raise HTTPException(status_code=404, detail="decision not found")
    return record


@router.post("/decisions/{decision_id}/owner-action", response_model=DecisionTransition)
async def decision_owner_action(
    decision_id: str,
    payload: OwnerActionRequest,
    request: Request,
) -> DecisionTransition:
    _authorize_owner_action(request)

    def apply(record: DecisionRecord) -> DecisionTransition:
        if record.classification is None:
            raise GovernanceError("decision lacks persisted classification context")
        return apply_owner_action(
            record,
            record.classification,
            payload.action,
            answer_id=payload.answer_id,
            actor=payload.actor,
            channel=payload.channel,
            answers_seen=payload.answers_seen,
            evidence_refs=payload.evidence_refs,
        )

    try:
        return await _repository(request).answer_decision(decision_id, apply)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="decision not found") from exc
    except (GovernanceError, DecisionConflict) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/denials", response_model=DenialOutcome)
async def denial_observe(payload: DenialObserveRequest, request: Request) -> DenialOutcome:
    _authorize_control(request)
    repository = _repository(request)
    outcome = await GovernanceDenialStore(repository.sessions).record_denial(
        project_id=payload.project_id,
        task_id=payload.task_id,
        signature=payload.signature,
        reason=payload.reason,
        material=payload.material,
    )
    await repository.append_event(
        "governance.policy_denied",
        project_id=payload.project_id,
        task_id=payload.task_id,
        payload={
            "signature": payload.signature,
            "directive": outcome.directive.value,
            "owner_interrupt_required": outcome.owner_interrupt_required,
            "consecutive": outcome.state.consecutive,
            "total": outcome.state.total,
            "material": payload.material,
        },
    )
    return outcome


@router.post("/denials/safe-alternative", response_model=DenialState)
async def denial_safe_alternative(
    payload: SafeAlternativeRequest,
    request: Request,
) -> DenialState:
    _authorize_control(request)
    repository = _repository(request)
    state = await GovernanceDenialStore(repository.sessions).record_safe_alternative(
        project_id=payload.project_id,
        task_id=payload.task_id,
        signature=payload.signature,
    )
    await repository.append_event(
        "governance.safe_alternative_succeeded",
        project_id=payload.project_id,
        task_id=payload.task_id,
        payload={
            "signature": payload.signature,
            "consecutive": state.consecutive,
            "total": state.total,
        },
    )
    return state


@router.get("/denials/state", response_model=DenialState)
async def denial_state(
    project_id: str,
    task_id: str,
    signature: str,
    request: Request,
) -> DenialState:
    _authorize_control(request)
    return await GovernanceDenialStore(_repository(request).sessions).get_state(
        project_id=project_id,
        task_id=task_id,
        signature=signature,
    )


def _same_decision_intent(first: DecisionRecord, second: DecisionRecord) -> bool:
    fields = (
        "decision_id",
        "project_id",
        "task_id",
        "question",
        "recommendation",
        "authority",
        "classification",
        "blocked_refs",
        "supersedes",
        "capsule_revision",
        "mobile_summary",
    )
    return _opening_evidence(first, second) == second.evidence_refs and all(
        getattr(first, field) == getattr(second, field) for field in fields
    )


def _opening_evidence(stored: DecisionRecord, proposed: DecisionRecord) -> list[str]:
    if stored.opening_evidence_refs is not None:
        return stored.opening_evidence_refs
    if stored.owner_action is None:
        return stored.evidence_refs
    # An older record that was answered: answers only add at the end.
    return stored.evidence_refs[: len(proposed.evidence_refs)]
