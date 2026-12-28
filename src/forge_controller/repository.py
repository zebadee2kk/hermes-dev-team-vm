from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from uuid import uuid4

from sqlalchemy import func, select, true, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .assurance import (
    CapabilityScoreRecord,
    DecisionRecord,
    DecisionStatus,
    LearningCandidate,
    OwnerAnswer,
    SemanticEdge,
    SemanticNode,
)
from .assurance_token import AssuranceScope
from .contracts import InferenceDeployment, RealityAnchor, TaskCapsule, TrustEnvelope
from .governance import DecisionTransition
from .models import (
    AuthorityLevel,
    Availability,
    Capability,
    ModelCandidate,
    QuotaObservation,
    RouteRequest,
    Sensitivity,
)
from .persistence import (
    CapabilityScoreRow,
    DecisionRow,
    EventRow,
    InferenceDeploymentRow,
    LearningCandidateRow,
    ProjectRow,
    QuotaObservationRow,
    RealityAnchorRow,
    SemanticEdgeRow,
    SemanticNodeRow,
    TaskCapsuleRow,
    TaskLeaseRow,
    TrustEnvelopeRow,
    ensure_utc,
    utcnow,
)


class CapsuleRevisionConflict(RuntimeError):
    pass


class DecisionConflict(RuntimeError):
    """The decision is not in the state that this change needs."""


class StaleLease(RuntimeError):
    """The caller's lease number is not the newest one for the task."""


class AssuranceRepository:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions

    async def create_project(self, project_id: str, name: str) -> None:
        async with self.sessions.begin() as session:
            if await session.get(ProjectRow, project_id) is None:
                session.add(ProjectRow(project_id=project_id, name=name))

    async def claim_lease(
        self, *, project_id: str, task_id: str, subject_id: str, lease: int | None
    ) -> None:
        """Make ``lease`` the task's newest number, or refuse if a newer one is recorded.

        The number comes from Hermes Kanban. This only remembers the highest one, so it is not a
        second task list. The same worker may ask again with the same number.
        """
        try:
            async with self.sessions.begin() as session:
                row = await session.get(TaskLeaseRow, task_id, with_for_update=True)
                if lease is None:
                    if row is not None:
                        raise StaleLease(f"task {task_id} uses leases, so a number is required")
                    return
                if row is None:
                    row = TaskLeaseRow(
                        task_id=task_id, project_id=project_id, subject_id=subject_id, lease=lease
                    )
                    session.add(row)
                elif lease == row.lease and subject_id == row.subject_id:
                    return
                elif lease <= row.lease:
                    raise StaleLease(f"lease {lease} for task {task_id} is not newer than {row.lease}")
                else:
                    row.lease, row.subject_id, row.updated_at = lease, subject_id, utcnow()
                session.add(
                    self._event(
                        "lease.claimed",
                        project_id=project_id,
                        task_id=task_id,
                        payload={"lease": lease, "subject_id": subject_id},
                    )
                )
        except IntegrityError as exc:
            raise StaleLease(f"another worker claimed task {task_id} at the same time") from exc

    @staticmethod
    async def _require_current_lease(session, holder: AssuranceScope | None) -> None:
        """Refuse a superseded worker, in the same transaction as its write.

        The row stays locked until the write commits, so a newer lease cannot start in between.
        ``holder`` is None for the control plane, which is not a worker and holds no lease.
        """
        if holder is None:
            return
        row = await session.get(TaskLeaseRow, holder.task_id, with_for_update=True)
        newest = row.lease if row is not None else None
        if holder.lease != newest:
            raise StaleLease(
                f"lease {holder.lease} for task {holder.task_id} has been replaced by {newest}"
            )

    async def save_capsule(
        self, capsule: TaskCapsule, *, holder: AssuranceScope | None = None
    ) -> None:
        payload = capsule.model_dump(mode="json")
        try:
            async with self.sessions.begin() as session:
                await self._require_current_lease(session, holder)
                latest = await self._latest_row(session, capsule.task_id)
                # Any already-recorded revision: an exact replay (e.g. a retry after a timeout,
                # even of an older revision) is idempotent; anything else rewrites history.
                recorded = await self._recorded_revision(session, capsule.task_id, capsule.revision)
                if recorded is not None:
                    if recorded.capsule_id == capsule.capsule_id and recorded.payload == payload:
                        return
                    raise CapsuleRevisionConflict(
                        f"revision {capsule.revision} already exists for task {capsule.task_id}"
                    )
                if latest is None and capsule.revision != 1:
                    raise CapsuleRevisionConflict("first Task Capsule revision must be 1")
                if latest is not None:
                    if capsule.revision != latest.revision + 1:
                        raise CapsuleRevisionConflict(
                            f"expected revision {latest.revision + 1}, got {capsule.revision}"
                        )
                    if capsule.project_id != latest.project_id:
                        raise CapsuleRevisionConflict(
                            f"project for task {capsule.task_id} cannot change"
                        )
                    # A task's capsule keeps one identity for its whole life.
                    if capsule.capsule_id != latest.capsule_id:
                        raise CapsuleRevisionConflict(
                            f"capsule identity for task {capsule.task_id} cannot change "
                            f"({latest.capsule_id} -> {capsule.capsule_id})"
                        )
                session.add(
                    TaskCapsuleRow(
                        capsule_id=capsule.capsule_id,
                        project_id=capsule.project_id,
                        task_id=capsule.task_id,
                        kanban_task_id=(
                            str(capsule.kanban_task_id)
                            if capsule.kanban_task_id is not None
                            else None
                        ),
                        revision=capsule.revision,
                        payload=payload,
                    )
                )
                session.add(
                    self._event(
                        "capsule.checkpointed",
                        project_id=capsule.project_id,
                        task_id=capsule.task_id,
                        payload={
                            "capsule_id": capsule.capsule_id,
                            "revision": capsule.revision,
                            "lease": holder.lease if holder else None,
                        },
                    )
                )
        except IntegrityError as exc:
            # A concurrent writer won the insert. An identical checkpoint is an idempotent retry;
            # anything else is a genuine conflict.
            async with self.sessions() as session:
                winner = await self._recorded_revision(session, capsule.task_id, capsule.revision)
            if (
                winner is not None
                and winner.capsule_id == capsule.capsule_id
                and winner.payload == payload
            ):
                return
            raise CapsuleRevisionConflict(
                f"concurrent Task Capsule revision conflict for task {capsule.task_id}"
            ) from exc

    @staticmethod
    async def _latest_row(session, task_id: str) -> TaskCapsuleRow | None:
        stmt = (
            select(TaskCapsuleRow)
            .where(TaskCapsuleRow.task_id == task_id)
            .order_by(TaskCapsuleRow.revision.desc())
            .limit(1)
        )
        return (await session.execute(stmt)).scalar_one_or_none()

    @staticmethod
    async def _recorded_revision(session, task_id: str, revision: int) -> TaskCapsuleRow | None:
        stmt = select(TaskCapsuleRow).where(
            TaskCapsuleRow.task_id == task_id, TaskCapsuleRow.revision == revision
        )
        return (await session.execute(stmt)).scalar_one_or_none()

    async def latest_capsule(self, task_id: str) -> TaskCapsule | None:
        async with self.sessions() as session:
            stmt = (
                select(TaskCapsuleRow)
                .where(TaskCapsuleRow.task_id == task_id)
                .order_by(TaskCapsuleRow.revision.desc())
                .limit(1)
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            return TaskCapsule.model_validate(row.payload) if row else None

    async def upsert_semantic_node(self, node: SemanticNode) -> None:
        async with self.sessions.begin() as session:
            row = await session.get(SemanticNodeRow, node.node_id)
            values = {
                "project_id": node.project_id,
                "kind": node.kind.value,
                "external_ref": node.external_ref,
                "label": node.label,
                "data": node.data,
                "stale": node.stale,
                "updated_at": utcnow(),
            }
            if row is None:
                session.add(SemanticNodeRow(node_id=node.node_id, **values))
            else:
                for key, value in values.items():
                    setattr(row, key, value)

    async def add_semantic_edge(self, edge: SemanticEdge) -> None:
        async with self.sessions.begin() as session:
            if await session.get(SemanticEdgeRow, edge.edge_id) is None:
                session.add(
                    SemanticEdgeRow(
                        edge_id=edge.edge_id,
                        project_id=edge.project_id,
                        source_id=edge.source_id,
                        relationship=edge.relationship,
                        target_id=edge.target_id,
                        metadata_json=edge.metadata,
                    )
                )

    async def list_anchors(self, task_id: str) -> list[RealityAnchor]:
        async with self.sessions() as session:
            stmt = (
                select(RealityAnchorRow)
                .where(RealityAnchorRow.task_id == task_id)
                .order_by(RealityAnchorRow.observed_at, RealityAnchorRow.anchor_id)
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [RealityAnchor.model_validate(row.payload) for row in rows]

    async def capsule_history(self, task_id: str) -> list[TaskCapsule]:
        async with self.sessions() as session:
            stmt = (
                select(TaskCapsuleRow)
                .where(TaskCapsuleRow.task_id == task_id)
                .order_by(TaskCapsuleRow.revision)
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [TaskCapsule.model_validate(row.payload) for row in rows]

    async def record_anchor(
        self, anchor: RealityAnchor, *, holder: AssuranceScope | None = None
    ) -> None:
        async with self.sessions.begin() as session:
            await self._require_current_lease(session, holder)
            session.add(
                RealityAnchorRow(
                    anchor_id=anchor.anchor_id,
                    project_id=anchor.project_id,
                    task_id=anchor.task_id,
                    anchor_type=anchor.type,
                    claim_ref=anchor.claim_ref,
                    payload=anchor.model_dump(mode="json"),
                    observed_at=anchor.observed_at,
                    stale=anchor.stale,
                )
            )
            session.add(
                self._event(
                    "anchor.recorded",
                    project_id=anchor.project_id,
                    task_id=anchor.task_id,
                    payload={
                        "anchor_id": anchor.anchor_id,
                        "type": anchor.type,
                        "lease": holder.lease if holder else None,
                    },
                )
            )

    async def record_trust_envelope(self, envelope: TrustEnvelope) -> None:
        async with self.sessions.begin() as session:
            session.add(
                TrustEnvelopeRow(
                    envelope_id=envelope.envelope_id,
                    project_id=envelope.project_id,
                    task_id=envelope.task_id,
                    content_ref=envelope.content_ref,
                    trust=envelope.trust,
                    payload=envelope.model_dump(mode="json"),
                    acquired_at=envelope.acquired_at,
                )
            )

    async def trust_envelopes(self, envelope_ids: list[str]) -> list[TrustEnvelope]:
        if not envelope_ids:
            return []
        if len(envelope_ids) != len(set(envelope_ids)):
            raise ValueError("duplicate parent Trust Envelope id")
        async with self.sessions() as session:
            rows = (
                await session.execute(
                    select(TrustEnvelopeRow).where(TrustEnvelopeRow.envelope_id.in_(envelope_ids))
                )
            ).scalars().all()
        by_id = {row.envelope_id: TrustEnvelope.model_validate(row.payload) for row in rows}
        missing = [envelope_id for envelope_id in envelope_ids if envelope_id not in by_id]
        if missing:
            raise KeyError("unknown Trust Envelope: " + ", ".join(missing))
        return [by_id[envelope_id] for envelope_id in envelope_ids]

    async def create_decision(self, decision: DecisionRecord) -> bool:
        """Store a new decision. False if the id exists; that record is then left as it is.

        The audit event is part of the same transaction. If the decision supersedes another one,
        that one is closed in it too, so there is no moment in which an answer to the old target
        is still accepted.
        """
        try:
            async with self.sessions.begin() as session:
                if await session.get(DecisionRow, decision.decision_id) is not None:
                    return False
                if decision.supersedes is not None:
                    await self._supersede(session, decision)
                session.add(
                    DecisionRow(decision_id=decision.decision_id, **self._decision_values(decision))
                )
                classification = decision.classification
                session.add(
                    self._event(
                        "decision.opened",
                        project_id=decision.project_id,
                        task_id=decision.task_id,
                        payload={
                            "decision_id": decision.decision_id,
                            "authority": decision.authority.value,
                            "defer_allowed": bool(classification and classification.defer_allowed),
                        },
                        idempotency_key=f"decision.opened:{decision.decision_id}",
                    )
                )
        except (IntegrityError, DecisionConflict) as exc:
            # The same request may have been faster: then it created this id and closed the old
            # decision. Otherwise the old decision was closed or answered by something else.
            if await self.get_decision(decision.decision_id) is not None:
                return False
            if isinstance(exc, DecisionConflict):
                raise
            raise DecisionConflict("the superseded decision has just changed") from None
        return True

    async def list_open_owner_decisions(
        self, *, limit: int, after: str | None = None
    ) -> tuple[list[DecisionRecord], int]:
        """Open decisions that need the owner, oldest first, and how many there are in all.

        ``after`` is the id of the last decision of the previous page. It may be closed by now.
        """
        waiting = (
            DecisionRow.status == DecisionStatus.OPEN.value,
            DecisionRow.authority.in_([AuthorityLevel.L2.value, AuthorityLevel.L3.value]),
        )
        async with self.sessions() as session:
            query = select(DecisionRow).where(*waiting)
            if after is not None:
                last = await session.get(DecisionRow, after)
                if last is None:
                    raise KeyError("decision not found")
                query = query.where(
                    tuple_(DecisionRow.created_at, DecisionRow.decision_id)
                    > tuple_(last.created_at, last.decision_id)
                )
            page = (
                query.order_by(DecisionRow.created_at, DecisionRow.decision_id)
                .limit(limit)
                .subquery()
            )
            total = select(func.count().label("total")).select_from(DecisionRow).where(*waiting)
            counted = total.subquery()
            # One statement, so the page and the total describe the same moment. The outer join
            # keeps the total when the page is empty.
            rows = (
                await session.execute(
                    select(counted.c.total, page.c.decision_id, page.c.payload)
                    .select_from(counted.outerjoin(page, true()))
                    .order_by(page.c.created_at, page.c.decision_id)
                )
            ).all()
            records = [
                await self._load_decision(session, row.payload)
                for row in rows
                if row.decision_id is not None
            ]
            return records, rows[0].total

    async def _supersede(self, session: AsyncSession, decision: DecisionRecord) -> None:
        row = await session.get(DecisionRow, decision.supersedes, with_for_update=True)
        if row is None or row.project_id != decision.project_id:
            raise DecisionConflict("the superseded decision does not exist in this project")
        old = await self._load_decision(session, row.payload)
        if not old.task_id or old.task_id != decision.task_id:
            raise DecisionConflict("a decision can only be superseded by one of the same task")
        if old.status is not DecisionStatus.OPEN:
            raise DecisionConflict("only an open decision can be superseded")
        if decision.authority.value < old.authority.value:
            # Otherwise a question for the owner could be replaced by one that needs no owner.
            raise DecisionConflict("a decision cannot be superseded by one of lower authority")
        session.add(
            self._event(
                "decision.superseded",
                project_id=old.project_id,
                task_id=old.task_id,
                payload={"decision_id": old.decision_id, "superseded_by": decision.decision_id},
                idempotency_key=self._transition_key(old),
            )
        )
        closed = old.model_copy(
            update={"status": DecisionStatus.SUPERSEDED, "superseded_by": decision.decision_id}
        )
        self._write_decision(row, closed)

    async def answer_decision(
        self, decision_id: str, apply: Callable[[DecisionRecord], DecisionTransition]
    ) -> DecisionTransition:
        """Check and record one owner answer, with its audit event, in one transaction.

        ``apply`` sees the current record and raises if the answer is not acceptable. The row
        lock makes concurrent answers wait on PostgreSQL. The unique event key is the second
        guard: only one change can follow a given state, also where row locks do not exist.
        """
        try:
            async with self.sessions.begin() as session:
                row = await session.get(DecisionRow, decision_id, with_for_update=True)
                if row is None:
                    raise KeyError("decision not found")
                record = await self._load_decision(session, row.payload)
                transition = apply(record)
                answer = transition.record.answers[-1]
                session.add(
                    self._event(
                        "decision.owner_action",
                        project_id=record.project_id,
                        task_id=record.task_id,
                        payload={
                            "decision_id": decision_id,
                            **answer.model_dump(mode="json"),
                            "disposition": transition.disposition.value,
                            "resume_task": transition.resume_task,
                            "keep_blocked": transition.keep_blocked,
                        },
                        idempotency_key=self._transition_key(record),
                    )
                )
                self._write_decision(row, transition.record)
        except IntegrityError:
            raise DecisionConflict("the decision has just changed") from None
        return transition

    @staticmethod
    def _transition_key(record: DecisionRecord) -> str:
        return f"decision.transition:{record.decision_id}:{len(record.answers)}"

    @staticmethod
    def _decision_values(decision: DecisionRecord) -> dict[str, object]:
        return {
            "project_id": decision.project_id,
            "task_id": decision.task_id,
            "authority": decision.authority.value,
            "status": decision.status.value,
            "payload": decision.model_dump(mode="json"),
            "created_at": decision.created_at,
            "resolved_at": decision.resolved_at,
        }

    def _write_decision(self, row: DecisionRow, decision: DecisionRecord) -> None:
        # Fields of a newer version stay, so that going back one version loses nothing.
        unknown = {
            key: value for key, value in row.payload.items() if key not in type(decision).model_fields
        }
        values = self._decision_values(decision)
        values["payload"] = unknown | decision.model_dump(mode="json")
        for key, value in values.items():
            setattr(row, key, value)

    async def _load_decision(
        self, session: AsyncSession, payload: dict[str, object]
    ) -> DecisionRecord:
        """The record, with its answers even if an older controller has dropped them.

        Versions before ADR-0014 write a record without ``answers``. The audit events still hold
        them, under one key for each state of the record.
        """
        record = DecisionRecord.model_validate(payload)
        if "answers" in payload:
            return record
        while True:
            event = await session.scalar(
                select(EventRow).where(EventRow.idempotency_key == self._transition_key(record))
            )
            if event is None or event.event_type != "decision.owner_action":
                return record
            answer = OwnerAnswer.model_validate(event.payload)
            record = record.model_copy(update={"answers": [*record.answers, answer]})

    async def get_decision(self, decision_id: str) -> DecisionRecord | None:
        async with self.sessions() as session:
            row = await session.get(DecisionRow, decision_id)
            return await self._load_decision(session, row.payload) if row else None

    async def record_capability_score(self, score: CapabilityScoreRecord) -> None:
        async with self.sessions.begin() as session:
            session.add(
                CapabilityScoreRow(
                    score_id=score.score_id,
                    deployment_id=score.deployment_id,
                    capability=score.capability.value,
                    score=score.score,
                    sample_count=score.sample_count,
                    uncertainty=score.uncertainty,
                    source=score.source,
                    observed_at=score.observed_at,
                    payload=score.model_dump(mode="json"),
                )
            )

    async def save_learning_candidate(self, candidate: LearningCandidate) -> None:
        async with self.sessions.begin() as session:
            row = await session.get(LearningCandidateRow, candidate.candidate_id)
            values = {
                "project_id": candidate.project_id,
                "lesson_type": candidate.lesson_type,
                "status": candidate.status.value,
                "payload": candidate.model_dump(mode="json"),
                "created_at": candidate.created_at,
                "updated_at": candidate.updated_at,
            }
            if row is None:
                session.add(LearningCandidateRow(candidate_id=candidate.candidate_id, **values))
            else:
                for key, value in values.items():
                    setattr(row, key, value)

    async def upsert_deployment(self, deployment: InferenceDeployment) -> None:
        async with self.sessions.begin() as session:
            row = await session.get(InferenceDeploymentRow, deployment.deployment_id)
            values = self._deployment_values(deployment)
            if row is None:
                session.add(InferenceDeploymentRow(deployment_id=deployment.deployment_id, **values))
            else:
                for key, value in values.items():
                    setattr(row, key, value)

    async def list_candidates(self) -> list[ModelCandidate]:
        async with self.sessions() as session:
            rows = (await session.execute(select(InferenceDeploymentRow))).scalars().all()
        return [self._candidate(row) for row in rows]

    async def record_availability(
        self,
        deployment_id: str,
        observation: QuotaObservation,
        availability: Availability,
    ) -> None:
        async with self.sessions.begin() as session:
            row = await session.get(InferenceDeploymentRow, deployment_id)
            if row is None:
                raise KeyError(f"unknown inference deployment: {deployment_id}")
            row.state = availability.state.value
            row.retry_at = availability.retry_at
            row.updated_at = utcnow()
            session.add(
                QuotaObservationRow(
                    deployment_id=deployment_id,
                    observed_at=observation.observed_at,
                    state=availability.state.value,
                    retry_at=availability.retry_at,
                    reason=availability.reason,
                    confidence=availability.confidence,
                    raw=observation.model_dump(mode="json"),
                )
            )
            session.add(
                self._event(
                    "compute.availability_observed",
                    payload={
                        "deployment_id": deployment_id,
                        "state": availability.state.value,
                        "retry_at": (
                            availability.retry_at.isoformat() if availability.retry_at else None
                        ),
                        "confidence": availability.confidence,
                    },
                )
            )

    async def next_retry_at(self, request: RouteRequest, now: datetime) -> datetime | None:
        candidates = await self.list_candidates()
        retry_times: list[datetime] = []
        for candidate in candidates:
            if not candidate.enabled:
                continue
            if request.sensitivity not in candidate.accepted_sensitivity:
                continue
            if candidate.cost_class.value == "paid" and not request.allow_paid:
                continue
            if candidate.capability_scores.get(request.capability, 0) <= 0:
                continue
            retry_at = ensure_utc(candidate.retry_at)
            if retry_at and retry_at > now:
                retry_times.append(retry_at)
        return min(retry_times) if retry_times else None

    async def append_event(
        self,
        event_type: str,
        *,
        project_id: str | None = None,
        task_id: str | None = None,
        payload: dict[str, object] | None = None,
        idempotency_key: str | None = None,
    ) -> str:
        async with self.sessions.begin() as session:
            if idempotency_key:
                stmt = select(EventRow).where(EventRow.idempotency_key == idempotency_key)
                existing = (await session.execute(stmt)).scalar_one_or_none()
                if existing:
                    return existing.event_id
            event = self._event(
                event_type,
                project_id=project_id,
                task_id=task_id,
                payload=payload,
                idempotency_key=idempotency_key,
            )
            session.add(event)
            return event.event_id

    async def list_events(self) -> list[dict[str, object]]:
        async with self.sessions() as session:
            rows = (await session.execute(select(EventRow).order_by(EventRow.created_at))).scalars().all()
            return [
                {
                    "event_id": row.event_id,
                    "event_type": row.event_type,
                    "project_id": row.project_id,
                    "task_id": row.task_id,
                    "payload": row.payload,
                }
                for row in rows
            ]

    @staticmethod
    def _event(
        event_type: str,
        *,
        project_id: str | None = None,
        task_id: str | None = None,
        payload: dict[str, object] | None = None,
        idempotency_key: str | None = None,
    ) -> EventRow:
        return EventRow(
            event_id=str(uuid4()),
            event_type=event_type,
            project_id=project_id,
            task_id=task_id,
            payload=payload or {},
            idempotency_key=idempotency_key,
        )

    @staticmethod
    def _deployment_values(deployment: InferenceDeployment) -> dict[str, object]:
        return {
            "provider": deployment.provider,
            "model": deployment.model,
            "account_ref": deployment.account_ref,
            "tier": deployment.tier,
            "endpoint": deployment.endpoint,
            "credential_binding": deployment.credential_binding,
            "enabled": deployment.enabled,
            "state": deployment.state.value,
            "retry_at": deployment.retry_at,
            "cost_class": deployment.cost_class.value,
            "accepted_sensitivity": [item.value for item in deployment.accepted_sensitivity],
            "capability_scores": {
                key.value: value for key, value in deployment.capability_scores.items()
            },
            "reliability": deployment.reliability,
            "latency_score": deployment.latency_score,
            "development_only": deployment.development_only,
            "terms_evidence_ref": deployment.terms_evidence_ref,
            "metadata_json": deployment.metadata,
            "updated_at": utcnow(),
        }

    @staticmethod
    def _candidate(row: InferenceDeploymentRow) -> ModelCandidate:
        return ModelCandidate(
            id=row.deployment_id,
            provider=row.provider,
            model=row.model,
            enabled=row.enabled,
            state=row.state,
            retry_at=ensure_utc(row.retry_at),
            cost_class=row.cost_class,
            accepted_sensitivity={Sensitivity(item) for item in row.accepted_sensitivity},
            capability_scores={Capability(key): value for key, value in row.capability_scores.items()},
            reliability=row.reliability,
            latency_score=row.latency_score,
        )
