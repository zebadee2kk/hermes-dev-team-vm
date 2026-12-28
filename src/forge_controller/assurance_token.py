"""Short-lived credentials that let one worker write for one task only.

The controller signs the token and is the only holder of the signing key. A worker can read
its token but cannot change the project, task, worker name or expiry in it.
"""

from __future__ import annotations

import hashlib
import hmac
from base64 import urlsafe_b64decode, urlsafe_b64encode
from binascii import Error as BinasciiError
from datetime import datetime, timedelta

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from .example_keys import is_example_value

_PREFIX = "forge-task-v1"
_MIN_KEY_BYTES = 32
MAX_TTL_MINUTES = 480


class AssuranceTokenError(ValueError):
    """The token is not a valid credential. The message never includes the token."""


class AssuranceScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    project_id: str = Field(min_length=1, max_length=128)
    task_id: str = Field(min_length=1, max_length=128)
    subject_id: str = Field(min_length=1, max_length=128)
    # The number of the Kanban run this credential belongs to. A newer run replaces it.
    lease: int | None = Field(default=None, ge=1)
    expires_at: AwareDatetime


def usable_key(key: str | None) -> bool:
    return (
        key is not None and len(key.encode()) >= _MIN_KEY_BYTES and not is_example_value(key)
    )


def looks_like_token(value: str) -> bool:
    return value.startswith(f"{_PREFIX}.")


def issue_token(
    key: str,
    *,
    project_id: str,
    task_id: str,
    subject_id: str,
    ttl_minutes: int,
    now: datetime,
    lease: int | None = None,
) -> tuple[str, AssuranceScope]:
    if not 1 <= ttl_minutes <= MAX_TTL_MINUTES:
        raise ValueError(f"ttl_minutes must be between 1 and {MAX_TTL_MINUTES}")
    scope = AssuranceScope(
        project_id=project_id,
        task_id=task_id,
        subject_id=subject_id,
        lease=lease,
        expires_at=now + timedelta(minutes=ttl_minutes),
    )
    body = urlsafe_b64encode(scope.model_dump_json().encode()).decode()
    return f"{_PREFIX}.{body}.{_sign(key, body)}", scope


def verify_token(key: str, token: str, *, now: datetime) -> AssuranceScope:
    try:
        prefix, body, signature = token.split(".")
    except ValueError as exc:
        raise AssuranceTokenError("malformed task credential") from exc
    # Check the signature before reading anything the caller supplied.
    if prefix != _PREFIX or not hmac.compare_digest(
        _sign(key, body).encode(), signature.encode()
    ):
        raise AssuranceTokenError("task credential failed authentication")
    scope = _read_scope(body)
    if now >= scope.expires_at:
        raise AssuranceTokenError("task credential has expired")
    return scope


def describe_token(token: str) -> AssuranceScope:
    """What a token says about itself, for display only. This does not check that it is genuine."""
    parts = token.split(".")
    if len(parts) != 3:
        raise AssuranceTokenError("malformed task credential")
    return _read_scope(parts[1])


def _read_scope(body: str) -> AssuranceScope:
    try:
        return AssuranceScope.model_validate_json(urlsafe_b64decode(body))
    except (BinasciiError, ValueError) as exc:
        raise AssuranceTokenError("malformed task credential") from exc


def _sign(key: str, body: str) -> str:
    if not usable_key(key):
        raise ValueError(f"the assurance signing key must be at least {_MIN_KEY_BYTES} random bytes")
    return hmac.new(key.encode(), f"{_PREFIX}.{body}".encode(), hashlib.sha256).hexdigest()
