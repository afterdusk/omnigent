"""Restricted delivery receipts and watcher checkpoint contracts."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal

from omnigent.factory.beta.kinds import fields_with_extensions
from omnigent.factory.connectors.types import (
    COVERAGE_GAP_REASONS,
    RETRY_REASONS,
    CheckpointState,
    SourceOccurrence,
)

if TYPE_CHECKING:
    from omnigent.factory.beta.connection_rules import ConnectionRule

RULE_BACKLOG_LIMIT = 1_000
PROJECT_BACKLOG_LIMIT = 5_000
OVERLAP_SECONDS = 300
DeliveryState = Literal["pending", "held", "invalidated", "delivered"]
DeliveryTarget = Literal["held", "invalidated", "delivered"]
OPEN_DELIVERY_STATES = frozenset({"pending", "held"})
ALLOWED_DELIVERY_TRANSITIONS = frozenset(
    {
        ("pending", "held"),
        ("pending", "invalidated"),
        ("pending", "delivered"),
        ("held", "invalidated"),
        ("held", "delivered"),
    }
)


AUTHORITY_FIELDS = frozenset(
    {
        "project_id",
        "provider",
        "provider_instance",
        "source_scope",
        "scope_key",
        "account_ref",
        "events",
        "filters",
        "destination",
        "destination_project_id",
    }
)


def rule_authority_digest(rule: ConnectionRule) -> str:
    """Bind a receipt to source authority and destination, excluding watcher lifecycle."""
    payload = {name: value for name, value in asdict(rule).items() if name in AUTHORITY_FIELDS}
    payload["events"] = sorted(set(rule.events))
    return (
        "v1:"
        + hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    )


class DeliveryReason(str, Enum):
    ACCESS_UNAVAILABLE = "access_unavailable"
    SOURCE_ITEM_UNAVAILABLE = "source_item_unavailable"
    RULE_CHANGED = "rule_changed"
    DESTINATION_UNAVAILABLE = "destination_unavailable"


@dataclass(frozen=True, repr=False)
class PendingDelivery:
    # This is the complete pre-disclosure allowlist; source identifiers stay restricted.
    dedup_key: str
    rule_id: str
    rule_revision: int
    authority_digest: str = field(repr=False)
    principal_user_id: str
    connection_ref: str
    destination_kind: str
    stage_id: str | None
    destination_project_id: str
    provider: str
    provider_instance: str
    item_id: str
    event: str
    occurrence_id: str
    occurred_at: float | None
    state: DeliveryState
    created_at: int
    reason: DeliveryReason | None = None
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.state not in {"pending", "held", "invalidated", "delivered"} or (
            (self.state in {"pending", "delivered"}) != (self.reason is None)
        ):
            raise ValueError("Invalid delivery state or reason")
        if self.reason is not None and not isinstance(self.reason, DeliveryReason):
            raise ValueError("Invalid delivery reason")

    def to_payload(self) -> dict[str, Any]:
        payload = _stored_payload(self)
        if self.reason is None:
            payload.pop("reason")
        else:
            payload["reason"] = self.reason.value
        return payload

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> PendingDelivery:
        try:
            values = fields_with_extensions(cls, payload, version=1)
            values.setdefault("authority_digest", "")
            if "reason" in values:
                values["reason"] = DeliveryReason(values["reason"])
            return cls(**values)
        except (KeyError, TypeError, ValueError):
            raise ValueError("Invalid delivery record") from None


def _stored_payload(record: Any) -> dict[str, Any]:
    """*record* as a version 1 payload, with the fields its reader didn't know put back."""
    payload = asdict(record)
    extra = payload.pop("extra")
    return {**extra, **payload, "v": 1}


def _finite_or_none(value: Any) -> bool:
    return value is None or (type(value) in {int, float} and math.isfinite(value))


@dataclass(frozen=True)
class DeliveryBacklog:
    """A destination's open receipt counts, and where each rule that feeds it stands."""

    open: int = 0
    by_rule: dict[str, int] = field(default_factory=dict)
    # Each feeding rule's low water: occurrences before it, less the overlap, are dropped.
    low_water_by_rule: dict[str, float | None] = field(default_factory=dict)
    rule_project_by_rule: dict[str, str] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_payload(cls, payload: dict[str, Any], *, repair: bool = False) -> DeliveryBacklog:
        """Read a stored backlog; a repair accepts counts that no longer add up."""
        backlog = cls(**fields_with_extensions(cls, payload, version=1))
        if not (
            type(backlog.open) is int
            and backlog.open >= 0
            and isinstance(backlog.by_rule, dict)
            and all(type(count) is int and count >= 0 for count in backlog.by_rule.values())
            and (repair or sum(backlog.by_rule.values()) == backlog.open)
            and isinstance(backlog.low_water_by_rule, dict)
            and all(_finite_or_none(value) for value in backlog.low_water_by_rule.values())
            and isinstance(backlog.rule_project_by_rule, dict)
            and all(isinstance(value, str) for value in backlog.rule_project_by_rule.values())
        ):
            raise ValueError("Unreadable delivery backlog")
        return backlog

    def to_payload(self) -> dict[str, Any]:
        return _stored_payload(self)


@dataclass(frozen=True)
class WatcherCheckpoint:
    """How far one rule's watcher has durably accepted its source."""

    cursor: str | None = field(default=None, repr=False)
    complete: bool = False
    low_water: float | None = None
    high_water: float | None = None
    accepted: int = 0
    duplicate: int = 0
    dropped: int = 0
    coverage_gap: str | None = None
    retry_reason: str | None = None
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> WatcherCheckpoint:
        values = fields_with_extensions(cls, payload, version=1)
        # A checkpoint written before high water was kept starts it at its low water.
        values.setdefault("high_water", values.get("low_water"))
        checkpoint = cls(**values)
        if not (
            (checkpoint.cursor is None or isinstance(checkpoint.cursor, str))
            and _finite_or_none(checkpoint.low_water)
            and _finite_or_none(checkpoint.high_water)
        ):
            raise ValueError("Unreadable watcher checkpoint")
        return checkpoint

    @property
    def previous_cursor(self) -> str | CheckpointState | None:
        return CheckpointState.COMPLETE if self.complete else self.cursor

    def to_payload(self) -> dict[str, Any]:
        return _stored_payload(self)


def delivery_key(rule: ConnectionRule, occurrence: SourceOccurrence) -> str:
    values = (
        rule.destination_project_id,
        occurrence.identity,
        rule.destination.kind,
        rule.destination.stage_id,
    )
    return hashlib.sha256(
        json.dumps(values, ensure_ascii=True, separators=(",", ":")).encode()
    ).hexdigest()


@dataclass(frozen=True)
class AcceptPageResult:
    accepted: int = 0
    duplicate: int = 0
    dropped: int = 0
    stale: bool = False
    backlog_full: bool = False
    gated: bool = False
    new_cursor: str | CheckpointState | None = field(default=None, repr=False)
    coverage_gap: str | None = None
    retry_reason: str | None = None


@dataclass(frozen=True)
class TransitionDeliveryResult:
    changed: bool = False
    mismatch: bool = False
    invalid_transition: bool = False
    backlog_full: bool = False
    gated: bool = False


@dataclass(frozen=True)
class RecountDeliveryBacklogResult:
    recounted: bool = False
    incomplete: bool = False
    open_count: int = 0
    gated: bool = False


@dataclass(frozen=True)
class DisconnectRuleDeliveriesResult:
    disconnected: bool = False
    incomplete: bool = False
    invalidated: int = 0
    deleted: int = 0
    gated: bool = False


def checkpoint_reason(value: str | None, *, gap: bool = False) -> str | None:
    if value is None:
        return None
    allowed = COVERAGE_GAP_REASONS if gap else RETRY_REASONS
    return value if value in allowed else ("coverage_gap" if gap else "retry_required")
