from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from hmac import compare_digest

from fastapi import FastAPI, HTTPException, Request, Response
from pydantic import AwareDatetime, BaseModel, Field

from .assurance import DecisionStatus
from .assurance_token import (
    MAX_TTL_MINUTES,
    AssuranceScope,
    AssuranceTokenError,
    issue_token,
    looks_like_token,
    usable_key,
    verify_token,
)
from .contracts import InferenceDeployment, RealityAnchor, TaskCapsule
from .decision import classify_decision
from .example_keys import example_password_warnings, refuse_example_keys
from .governance_api import _authorize_control
from .governance_api import router as governance_router
from .model_gateway import (
    ModelGatewayUnavailable,
    UnknownForgeModel,
    forward_chat_completion,
    model_catalogue,
)
from .models import (
    Availability,
    DecisionAction,
    DecisionClassification,
    DecisionRequest,
    ModelCandidate,
    QuotaObservation,
    RouteRequest,
    Sensitivity,
)
from .persistence import create_schema, make_engine, make_session_factory
from .placement import WaitingForCompute, observe, place
from .quota import classify_observation
from .repository import AssuranceRepository, CapsuleRevisionConflict, StaleLease


class ProjectCreate(BaseModel):
    project_id: str
    name: str


class AssuranceTokenRequest(BaseModel):
    # Optional once the task has a capsule: the capsule already names the project.
    project_id: str | None = Field(default=None, min_length=1, max_length=128)
    task_id: str = Field(min_length=1, max_length=128)
    subject_id: str = Field(min_length=1, max_length=128)
    ttl_minutes: int = Field(default=60, ge=1, le=MAX_TTL_MINUTES)
    # The Kanban run number. Claiming a newer number ends every older credential for the task.
    lease: int | None = Field(default=None, ge=1, le=2**31 - 1)


class AssuranceTokenResponse(BaseModel):
    token: str
    project_id: str
    expires_at: AwareDatetime


_log = logging.getLogger(__name__)


def create_app(
    *,
    database_url: str | None = None,
    auto_create_schema: bool | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        refuse_example_keys(os.environ)
        for warning in example_password_warnings(os.environ):
            _log.warning(warning)
        url = database_url or os.environ.get("DATABASE_URL")
        if not url:
            raise RuntimeError("DATABASE_URL is required")
        engine = make_engine(url)
        should_create = auto_create_schema
        if should_create is None:
            should_create = os.environ.get("FORGE_AUTO_CREATE_SCHEMA", "false").lower() == "true"
        if should_create:
            await create_schema(engine)
        app.state.engine = engine
        app.state.repository = AssuranceRepository(make_session_factory(engine))
        try:
            yield
        finally:
            await engine.dispose()

    app = FastAPI(title="Hermes Forge Controller", version="0.5.0", lifespan=lifespan)
    app.include_router(governance_router)

    def repository(request: Request) -> AssuranceRepository:
        return request.app.state.repository

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/v1/models")
    async def models(request: Request) -> dict[str, object]:
        _authorize_model_gateway(request)
        return model_catalogue()

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request) -> Response:
        _authorize_model_gateway(request)
        try:
            payload = await request.json()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="invalid JSON request") from exc
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="request body must be a JSON object")

        raw_sensitivity = request.headers.get("x-forge-sensitivity", Sensitivity.PUBLIC.value)
        try:
            sensitivity = Sensitivity(raw_sensitivity.upper())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="invalid X-Forge-Sensitivity") from exc

        litellm_base_url = os.environ.get("LITELLM_BASE_URL")
        litellm_master_key = os.environ.get("LITELLM_MASTER_KEY")
        if not litellm_base_url or not litellm_master_key:
            raise HTTPException(status_code=503, detail="LiteLLM execution gateway is not configured")

        try:
            result = await forward_chat_completion(
                repository(request),
                payload,
                litellm_base_url=litellm_base_url,
                litellm_master_key=litellm_master_key,
                sensitivity=sensitivity,
            )
        except UnknownForgeModel as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except WaitingForCompute as exc:
            raise HTTPException(
                status_code=503,
                detail={
                    "reason": str(exc),
                    "state": "WAITING_COMPUTE",
                    "retry_at": exc.retry_at.isoformat() if exc.retry_at else None,
                },
            ) from exc
        except ModelGatewayUnavailable as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        content_type = result.headers.get("content-type", "application/json").split(";", 1)[0]
        return Response(
            content=result.content,
            status_code=result.status_code,
            media_type=content_type,
            headers={"X-Forge-Deployment-ID": result.deployment_id},
        )

    @app.post("/v1/projects", response_model=ProjectCreate)
    async def project_create(payload: ProjectCreate, request: Request) -> ProjectCreate:
        _authorize_control(request)
        await repository(request).create_project(payload.project_id, payload.name)
        return payload

    @app.post("/v1/assurance/tokens", response_model=AssuranceTokenResponse)
    async def assurance_token(
        payload: AssuranceTokenRequest, request: Request, response: Response
    ) -> AssuranceTokenResponse:
        """Issue a credential for one worker on one task.

        Only the control plane or the trusted program that starts workers may ask.
        """
        _authorize_token_issue(request)
        key = os.environ.get("FORGE_ASSURANCE_SIGNING_KEY")
        if key is None or not usable_key(key):
            raise HTTPException(status_code=503, detail="Forge assurance signing is not configured")
        capsule = await repository(request).latest_capsule(payload.task_id)
        project_id = payload.project_id or (capsule.project_id if capsule else None)
        if project_id is None:
            raise HTTPException(
                status_code=422, detail="project_id is required until the task has a capsule"
            )
        if capsule is not None and capsule.project_id != project_id:
            raise HTTPException(status_code=409, detail="the task belongs to another project")
        try:
            await repository(request).claim_lease(
                project_id=project_id,
                task_id=payload.task_id,
                subject_id=payload.subject_id,
                lease=payload.lease,
            )
        except StaleLease as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        token, scope = issue_token(
            key,
            project_id=project_id,
            task_id=payload.task_id,
            subject_id=payload.subject_id,
            ttl_minutes=payload.ttl_minutes,
            lease=payload.lease,
            now=datetime.now(UTC),
        )
        response.headers["Cache-Control"] = "no-store"
        return AssuranceTokenResponse(
            token=token, project_id=project_id, expires_at=scope.expires_at
        )

    @app.post("/v1/capsules", response_model=TaskCapsule)
    async def capsule_checkpoint(capsule: TaskCapsule, request: Request) -> TaskCapsule:
        scope = _authorize_assurance_write(request, capsule.project_id, capsule.task_id)
        try:
            await repository(request).save_capsule(capsule, holder=scope)
        except (CapsuleRevisionConflict, StaleLease) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return capsule

    @app.get("/v1/capsules/{task_id}", response_model=TaskCapsule)
    async def capsule_latest(task_id: str, request: Request) -> TaskCapsule:
        """The latest capsule. A task credential reads any task in its own project, for handoffs."""
        scope = _authorize_assurance(request)
        capsule = await repository(request).latest_capsule(task_id)
        # Another project's capsule looks the same as a missing one.
        if capsule is None or (scope is not None and scope.project_id != capsule.project_id):
            raise HTTPException(status_code=404, detail="Task Capsule not found")
        return capsule

    @app.get("/v1/capsules/{task_id}/history", response_model=list[TaskCapsule])
    async def capsule_history(task_id: str, request: Request) -> list[TaskCapsule]:
        """Every checkpointed revision of a task's capsule, oldest first (read-only).

        Earlier revisions carry previous worker results, so this needs the control credential.
        """
        _authorize_control(request)
        return await repository(request).capsule_history(task_id)

    @app.get("/v1/anchors", response_model=list[RealityAnchor])
    async def anchor_list(task_id: str, request: Request) -> list[RealityAnchor]:
        """A task's Reality Anchors in observation order (read-only evidence trail).

        Anchor payloads can hold reports, paths and reproduce commands, so this needs the
        control credential.
        """
        _authorize_control(request)
        return await repository(request).list_anchors(task_id)

    @app.post("/v1/anchors", response_model=RealityAnchor)
    async def anchor_record(anchor: RealityAnchor, request: Request) -> RealityAnchor:
        scope = _authorize_assurance_write(request, anchor.project_id, anchor.task_id)
        if scope is not None:
            # The credential names the worker, so a worker cannot sign evidence as another one.
            if anchor.executor not in (None, scope.subject_id):
                raise HTTPException(
                    status_code=403, detail="executor does not match the task credential"
                )
            anchor = anchor.model_copy(update={"executor": scope.subject_id})
        if anchor.type.strip().upper() == "OWNER_DECISION":
            _authorize_control(request)
            await _require_recorded_answer(repository(request), anchor)
        try:
            await repository(request).record_anchor(anchor, holder=scope)
        except StaleLease as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return anchor

    @app.put("/v1/deployments", response_model=InferenceDeployment)
    async def deployment_upsert(
        deployment: InferenceDeployment, request: Request
    ) -> InferenceDeployment:
        _authorize_control(request)
        await repository(request).upsert_deployment(deployment)
        return deployment

    @app.get("/v1/candidates", response_model=list[ModelCandidate])
    async def candidates(request: Request) -> list[ModelCandidate]:
        return await repository(request).list_candidates()

    @app.post("/v1/route", response_model=ModelCandidate)
    async def route(route_request: RouteRequest, request: Request) -> ModelCandidate:
        try:
            return await place(repository(request), route_request)
        except WaitingForCompute as exc:
            raise HTTPException(
                status_code=503,
                detail={
                    "reason": str(exc),
                    "state": "WAITING_COMPUTE",
                    "retry_at": exc.retry_at.isoformat() if exc.retry_at else None,
                },
            ) from exc

    @app.post("/v1/deployments/{deployment_id:path}/observations", response_model=Availability)
    async def availability_observe(
        deployment_id: str,
        observation: QuotaObservation,
        request: Request,
    ) -> Availability:
        _authorize_control(request)
        availability = classify_observation(observation)
        try:
            await observe(repository(request), deployment_id, observation)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return availability

    @app.post("/v1/quota/classify", response_model=Availability)
    async def quota_classify(observation: QuotaObservation) -> Availability:
        return classify_observation(observation)

    @app.post("/v1/decisions/classify", response_model=DecisionClassification)
    async def decision_classify(decision_request: DecisionRequest) -> DecisionClassification:
        return classify_decision(decision_request)

    return app


def _bearer(request: Request) -> str:
    authorization = request.headers.get("authorization", "")
    prefix = "Bearer "
    return authorization[len(prefix) :] if authorization.startswith(prefix) else ""


def _authorize_model_gateway(request: Request) -> None:
    # Fail closed: an unset gateway key must never open the inference gateway.
    expected = os.environ.get("FORGE_GATEWAY_KEY")
    if not expected:
        raise HTTPException(status_code=503, detail="Forge gateway credential is not configured")
    supplied = _bearer(request)
    if not supplied or not compare_digest(supplied, expected):
        raise HTTPException(status_code=401, detail="invalid Forge gateway credential")


def _authorize_token_issue(request: Request) -> None:
    """Accept the control key, or the narrower key that can only issue task credentials."""
    issue = os.environ.get("FORGE_ASSURANCE_ISSUE_KEY")
    if issue and compare_digest(_bearer(request).encode(), issue.encode()):
        return
    _authorize_control(request)


async def _require_recorded_answer(repository: AssuranceRepository, anchor: RealityAnchor) -> None:
    """Evidence of an owner decision must match a final answer that Forge itself has recorded.

    It counts only for the task, the commit and the capsule revision that the owner was asked about.
    """
    prefix = "forge-decision:"
    record = None
    if anchor.claim_ref.startswith(prefix):
        record = await repository.get_decision(anchor.claim_ref[len(prefix) :])
    if record is None or (record.project_id, record.task_id) != (anchor.project_id, anchor.task_id):
        raise HTTPException(status_code=409, detail="no owner decision for this project and task")
    # The last answer too: an older controller could change owner_action without the owner key.
    if (
        record.status is not DecisionStatus.RESOLVED
        or record.owner_action not in (DecisionAction.YES, DecisionAction.NO)
        or not record.answers
        or record.answers[-1].action is not record.owner_action
    ):
        raise HTTPException(status_code=409, detail="the owner has not given a final answer")
    if anchor.result.get("passed") is not (record.owner_action is DecisionAction.YES):
        raise HTTPException(status_code=409, detail="the evidence differs from the owner's answer")
    revision = anchor.workspace_revision
    if not revision or not any(ref.endswith(f"@{revision}") for ref in record.blocked_refs):
        raise HTTPException(status_code=409, detail="the owner's answer is for another revision")
    stated = anchor.result.get("capsule_revision")
    capsule = await repository.latest_capsule(anchor.task_id)
    if (
        record.capsule_revision is None
        or type(stated) is not int
        or stated != record.capsule_revision
        or capsule is None
        or (capsule.project_id, capsule.revision) != (record.project_id, record.capsule_revision)
    ):
        raise HTTPException(status_code=409, detail="the task changed, or the answer names no revision")


def _authorize_assurance_write(
    request: Request, project_id: str, task_id: str
) -> AssuranceScope | None:
    """Authorise a Task Capsule or Reality Anchor write for one task."""
    scope = _authorize_assurance(request)
    if scope is not None and (scope.project_id, scope.task_id) != (project_id, task_id):
        raise HTTPException(
            status_code=403, detail="task credential does not cover this project and task"
        )
    return scope


def _authorize_assurance(request: Request) -> AssuranceScope | None:
    """Identify the caller of a capsule or anchor endpoint.

    Workers present a task credential, which is valid for one project, task and worker; its
    scope is returned. The control credential covers every task and returns None.

    The shared FORGE_ASSURANCE_WRITE_KEY also covers every task, so it is accepted only
    while FORGE_ALLOW_SHARED_ASSURANCE_KEY is "true". Fails closed when nothing is configured;
    the gateway credential is never accepted here.
    """
    control = os.environ.get("FORGE_CONTROL_KEY")
    signing = os.environ.get("FORGE_ASSURANCE_SIGNING_KEY")
    shared = None
    if os.environ.get("FORGE_ALLOW_SHARED_ASSURANCE_KEY", "false").lower() == "true":
        shared = os.environ.get("FORGE_ASSURANCE_WRITE_KEY")
    if not (control or signing or shared):
        raise HTTPException(status_code=503, detail="Forge control credential is not configured")

    supplied = _bearer(request)
    if looks_like_token(supplied):
        if signing is None or not usable_key(signing):
            raise HTTPException(status_code=503, detail="Forge assurance signing is not configured")
        try:
            scope = verify_token(signing, supplied, now=datetime.now(UTC))
        except AssuranceTokenError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        return scope

    # Compare against every configured key so timing does not reveal which one matched.
    matched = [compare_digest(supplied.encode(), key.encode()) for key in (control, shared) if key]
    if not supplied or not any(matched):
        raise HTTPException(status_code=401, detail="invalid Forge assurance credential")
    return None


app = create_app()
