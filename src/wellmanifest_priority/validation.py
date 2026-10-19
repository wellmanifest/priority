"""Validation and readings/context loading for wellmanifest/priority."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from wellmanifest_priority.primitives import (
    ABSENT_POLICIES,
    CONTEXT_SCHEMA,
    DURATION,
    EVENT_OPS,
    Finding,
    IDENTIFIER,
    NUMERIC_OPS,
    READINGS_COMPOSITION_SCHEMA,
    READINGS_SCHEMA,
    RELATION_KINDS,
    SCHEDULE_OPS,
    SCHEMA,
    SEMVER,
    SIGNAL_KINDS,
    TIERS,
    _timestamp,
    canonical_digest,
    document_identity,
    parse_duration,
)

DOCUMENT_KEYS = {"schema", "id", "version", "effect", "signals", "priorities", "relations"}
PRIORITY_KEYS = {
    "id", "tier", "intent", "because", "base", "touches", "satisfiedWhen",
    "rules", "escalate", "decay", "starvation", "amendments",
}


def validate(document: Mapping[str, Any]) -> list[Finding]:
    findings: list[Finding] = []
    if document.get("schema") != SCHEMA:
        findings.append(Finding("PRIORITY-KIND-001", f"schema must be {SCHEMA}"))
    if document.get("effect", "propose-only") != "propose-only":
        findings.append(Finding("PRIORITY-EFFECT-001", "effect model must be propose-only", "$.effect"))
    if not IDENTIFIER.match(str(document.get("id", ""))):
        findings.append(Finding("PRIORITY-KIND-001", "id must be a stable identifier", "$.id"))
    if not SEMVER.match(str(document.get("version", ""))):
        findings.append(Finding("PRIORITY-KIND-001", "version must be SemVer", "$.version"))
    unknown = sorted(set(document) - DOCUMENT_KEYS)
    if unknown:
        findings.append(Finding("PRIORITY-KIND-001", f"unknown fields {unknown} (unknownPolicy=reject)"))

    signals: dict[str, Mapping[str, Any]] = {}
    for index, signal in enumerate(document.get("signals") or []):
        where = f"$.signals[{index}]"
        name = signal.get("name")
        if not IDENTIFIER.match(str(name or "")):
            findings.append(Finding("PRIORITY-SIGNAL-001", "signal name must be an identifier", where))
        if signal.get("kind") not in SIGNAL_KINDS:
            findings.append(Finding("PRIORITY-SIGNAL-001", f"unknown signal kind {signal.get('kind')!r}", where))
        if not str(signal.get("producer") or "").strip():
            findings.append(
                Finding(
                    "PRIORITY-SIGNAL-002",
                    "a signal must name its producer; an unsourced number cannot justify a rank",
                    where,
                )
            )
        if signal.get("absent") and signal["absent"] not in ABSENT_POLICIES:
            findings.append(Finding("PRIORITY-SIGNAL-001", "absent policy must be hold or zero", where))
        if signal.get("window"):
            try:
                parse_duration(signal["window"])
            except ValueError as error:
                findings.append(Finding("PRIORITY-SIGNAL-001", str(error), where))
        if name in signals:
            findings.append(Finding("PRIORITY-SIGNAL-001", f"duplicate signal {name!r}", where))
        signals[name] = signal

    ids: set[str] = set()
    for index, item in enumerate(document.get("priorities") or []):
        where = f"$.priorities[{index}]"
        item_id = item.get("id")
        if not IDENTIFIER.match(str(item_id or "")):
            findings.append(Finding("PRIORITY-KIND-001", "priority id must be an identifier", where))
        if item_id in ids:
            findings.append(Finding("PRIORITY-KIND-001", f"duplicate priority {item_id!r}", where))
        ids.add(item_id)
        unknown = sorted(set(item) - PRIORITY_KEYS)
        if unknown:
            findings.append(Finding("PRIORITY-KIND-001", f"unknown priority fields {unknown}", where))

        tier = item.get("tier")
        if tier not in TIERS:
            findings.append(Finding("PRIORITY-TIER-001", f"unknown tier {tier!r}", f"{where}.tier"))
        if not str(item.get("intent") or "").strip():
            findings.append(Finding("PRIORITY-INTENT-001", "intent is required", f"{where}.intent"))
        if not str(item.get("because") or "").strip():
            findings.append(
                Finding(
                    "PRIORITY-INTENT-002",
                    "because is required: a priority without stated evidence is a preference",
                    f"{where}.because",
                )
            )
        base = item.get("base")
        if not isinstance(base, (int, float)) or base <= 0:
            findings.append(Finding("PRIORITY-WEIGHT-001", "base must be a positive number", f"{where}.base"))

        if tier == "floor" and item.get("decay"):
            findings.append(
                Finding(
                    "PRIORITY-TIER-002",
                    "a floor priority must not decay: an unmet guarantee does not become acceptable with age",
                    f"{where}.decay",
                )
            )
        if tier == "opportunistic" and item.get("escalate"):
            findings.append(
                Finding("PRIORITY-TIER-002", "an opportunistic priority must not escalate", f"{where}.escalate")
            )

        satisfied = item.get("satisfiedWhen")
        if not satisfied:
            findings.append(
                Finding(
                    "PRIORITY-INTENT-003",
                    "satisfiedWhen is required: a priority with no completion test can never leave the list",
                    f"{where}.satisfiedWhen",
                )
            )
        else:
            findings.extend(_condition_findings(satisfied, signals, f"{where}.satisfiedWhen"))

        for rule_index, rule in enumerate(item.get("rules") or []):
            rule_where = f"{where}.rules[{rule_index}]"
            findings.extend(_condition_findings(rule, signals, rule_where))
            if rule.get("action") not in {"RAISE", "LOWER"}:
                findings.append(Finding("PRIORITY-RULE-001", "action must be RAISE or LOWER", rule_where))
            factor = rule.get("factor")
            if not isinstance(factor, (int, float)) or factor <= 0:
                findings.append(Finding("PRIORITY-RULE-001", "factor must be positive", rule_where))
            elif rule.get("action") == "RAISE" and factor < 1:
                findings.append(Finding("PRIORITY-RULE-002", "RAISE factor below 1 lowers the weight", rule_where))
            elif rule.get("action") == "LOWER" and factor > 1:
                findings.append(Finding("PRIORITY-RULE-002", "LOWER factor above 1 raises the weight", rule_where))
            if not str(rule.get("because") or "").strip():
                findings.append(
                    Finding("PRIORITY-RULE-003", "a weight rule must say why it fires", rule_where)
                )

        for amend_index, amend in enumerate(item.get("amendments") or []):
            amend_where = f"{where}.amendments[{amend_index}]"
            findings.extend(_condition_findings(amend, signals, amend_where))
            effects = [key for key in ("rewriteIntent", "setTier", "setBase", "retire") if amend.get(key)]
            if not effects:
                findings.append(Finding("PRIORITY-AMEND-001", "an amendment must change something", amend_where))
            if amend.get("setTier") and amend["setTier"] not in TIERS:
                findings.append(Finding("PRIORITY-AMEND-001", "unknown tier in amendment", amend_where))
            if not str(amend.get("because") or "").strip():
                findings.append(
                    Finding(
                        "PRIORITY-AMEND-002",
                        "an amendment rewrites the intent itself and must justify that",
                        amend_where,
                    )
                )
            if amend.get("for"):
                try:
                    parse_duration(amend["for"])
                except ValueError as error:
                    findings.append(Finding("PRIORITY-AMEND-001", str(error), amend_where))

    for index, relation in enumerate(document.get("relations") or []):
        where = f"$.relations[{index}]"
        if relation.get("kind") not in RELATION_KINDS:
            findings.append(Finding("PRIORITY-RELATION-001", f"unknown relation {relation.get('kind')!r}", where))
        for side in ("a", "b"):
            if relation.get(side) not in ids:
                findings.append(
                    Finding("PRIORITY-RELATION-001", f"relation names unknown priority {relation.get(side)!r}", where)
                )
        if relation.get("a") == relation.get("b"):
            findings.append(Finding("PRIORITY-RELATION-001", "a priority cannot relate to itself", where))
        strength = relation.get("strength")
        if strength is not None and not -1.0 <= float(strength) <= 1.0:
            findings.append(Finding("PRIORITY-RELATION-001", "strength must lie in [-1, 1]", where))

    return findings


def _condition_findings(
    condition: Mapping[str, Any], signals: Mapping[str, Mapping[str, Any]], where: str
) -> list[Finding]:
    name = condition.get("signal")
    if name not in signals:
        return [
            Finding(
                "PRIORITY-SIGNAL-003",
                f"condition uses undeclared signal {name!r}; declare it with its producer",
                where,
            )
        ]
    kind = signals[name].get("kind")
    op = condition.get("op")
    allowed = NUMERIC_OPS if kind == "metric" else (EVENT_OPS if kind == "event" else SCHEDULE_OPS)
    if op not in allowed:
        return [Finding("PRIORITY-RULE-001", f"operator {op!r} is not valid for a {kind} signal", where)]
    return []


# --------------------------------------------------------------------------
# evaluation
# --------------------------------------------------------------------------


@dataclass
class Reading:
    """One signal observation."""

    value: float | None = None
    # How long the observed condition/event/schedule has been active. This is
    # semantic input for FOR/stale/elapsed and is independent of evidence age.
    age_seconds: float = 0.0
    # How old the observation itself is. SIGNAL WINDOW applies only here.
    observed_age_seconds: float = 0.0
    changed: bool = False
    observed_at: str | None = None
    active_since: str | None = None
    producer_ref: str | None = None


@dataclass(frozen=True)
class ReadingsEnvelope:
    """Validated observations bound to one document and source revision."""

    observed_at: str
    revision: str
    readings: Mapping[str, Reading]
    payload: Mapping[str, Any]

    @property
    def digest(self) -> str:
        return canonical_digest(self.payload)

    def receipt_ref(self) -> dict[str, str]:
        return {
            "digest": self.digest,
            "observedAt": self.observed_at,
            "revision": self.revision,
        }


def load_readings(
    document: Mapping[str, Any], payload: Any
) -> ReadingsEnvelope:
    """Validate and normalize a revision-bound readings/v1 document.

    Producers run outside this library. The evaluator accepts their typed,
    digest-bound observations and rejects unknown signals, producer drift,
    future timestamps, non-finite numbers, and a mismatched document binding.
    """
    if not isinstance(payload, Mapping) or set(payload) != {
        "schema", "document", "observedAt", "revision", "readings"
    }:
        raise ValueError("invalid readings contract")
    if payload.get("schema") != READINGS_SCHEMA:
        raise ValueError("invalid readings contract")

    subject = payload.get("document")
    if not isinstance(subject, Mapping) or set(subject) != {"id", "version", "digest"}:
        raise ValueError("invalid readings contract")
    if dict(subject) != document_identity(document):
        raise ValueError("readings document binding mismatch")

    revision = payload.get("revision")
    if not isinstance(revision, str) or not revision or len(revision) > 240:
        raise ValueError("invalid readings contract")
    envelope_time = _timestamp(payload.get("observedAt"))
    signals = {item["name"]: item for item in document.get("signals") or []}
    raw_readings = payload.get("readings")
    if not isinstance(raw_readings, Mapping):
        raise ValueError("invalid readings contract")

    normalized_payload = {
        "schema": READINGS_SCHEMA,
        "document": dict(subject),
        "observedAt": payload["observedAt"],
        "revision": revision,
        "readings": {},
    }
    readings: dict[str, Reading] = {}
    for name, raw in sorted(raw_readings.items()):
        if name not in signals or not isinstance(raw, Mapping):
            raise ValueError("invalid readings contract")
        if not {"observedAt", "producerRef"} <= set(raw) <= {
            "observedAt", "activeSince", "producerRef", "value", "changed"
        }:
            raise ValueError("invalid readings contract")
        producer = raw.get("producerRef")
        if producer != signals[name].get("producer"):
            raise ValueError("readings producer binding mismatch")
        observed_time = _timestamp(raw.get("observedAt"))
        if observed_time > envelope_time:
            raise ValueError("invalid readings contract")
        active_since = raw.get("activeSince")
        active_time = _timestamp(active_since) if active_since is not None else None
        if active_time is not None and active_time > observed_time:
            raise ValueError("invalid readings contract")
        value = raw.get("value")
        if value is not None:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError("invalid readings contract")
            value = float(value)
            if not math.isfinite(value):
                raise ValueError("invalid readings contract")
        changed = raw.get("changed", False)
        if not isinstance(changed, bool):
            raise ValueError("invalid readings contract")
        age = max(0.0, (envelope_time - observed_time).total_seconds())
        normalized_item: dict[str, Any] = {
            "observedAt": raw["observedAt"],
            "producerRef": producer,
        }
        if active_since is not None:
            normalized_item["activeSince"] = active_since
        if "value" in raw:
            normalized_item["value"] = value
        if "changed" in raw:
            normalized_item["changed"] = changed
        normalized_payload["readings"][name] = normalized_item
        readings[name] = Reading(
            value=value,
            age_seconds=(
                max(0.0, (envelope_time - active_time).total_seconds())
                if active_time is not None
                else 0.0
            ),
            observed_age_seconds=age,
            changed=changed,
            observed_at=raw["observedAt"],
            active_since=active_since,
            producer_ref=producer,
        )

    return ReadingsEnvelope(
        observed_at=str(payload["observedAt"]),
        revision=revision,
        readings=readings,
        payload=normalized_payload,
    )


@dataclass(frozen=True)
class EvaluationContext:
    """Validated, reproducible time inputs for one evaluation run."""

    observed_at: str
    revision: str
    ages: Mapping[str, float]
    idle: Mapping[str, float]
    payload: Mapping[str, Any]

    @property
    def digest(self) -> str:
        return canonical_digest(self.payload)

    def receipt_ref(self) -> dict[str, str]:
        return {
            "digest": self.digest,
            "observedAt": self.observed_at,
            "revision": self.revision,
        }


def _duration_map(raw: Any, priority_ids: set[str]) -> dict[str, float]:
    if not isinstance(raw, Mapping):
        raise ValueError("invalid evaluation context")
    if not all(isinstance(identifier, str) for identifier in raw):
        raise ValueError("invalid evaluation context")
    normalized: dict[str, float] = {}
    for identifier in sorted(raw):
        value = raw[identifier]
        if identifier not in priority_ids:
            raise ValueError("evaluation context priority mismatch")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("invalid evaluation context")
        duration = float(value)
        if not math.isfinite(duration) or duration < 0:
            raise ValueError("invalid evaluation context")
        normalized[identifier] = duration
    return normalized


def load_evaluation_context(
    document: Mapping[str, Any],
    payload: Any,
    readings: ReadingsEnvelope | None = None,
) -> EvaluationContext:
    """Validate ages and idle durations bound to one document/readings run."""
    if not isinstance(payload, Mapping) or set(payload) != {
        "schema", "document", "readings", "observedAt", "revision", "ages", "idle"
    }:
        raise ValueError("invalid evaluation context")
    if payload.get("schema") != CONTEXT_SCHEMA:
        raise ValueError("invalid evaluation context")
    if payload.get("document") != document_identity(document):
        raise ValueError("evaluation context document binding mismatch")

    expected_readings = readings.receipt_ref() if readings is not None else None
    if payload.get("readings") != expected_readings:
        raise ValueError("evaluation context readings binding mismatch")
    observed_at = payload.get("observedAt")
    observed_time = _timestamp(observed_at)
    if readings is not None and observed_time < _timestamp(readings.observed_at):
        raise ValueError("invalid evaluation context")
    revision = payload.get("revision")
    if not isinstance(revision, str) or not revision or len(revision) > 240:
        raise ValueError("invalid evaluation context")

    priority_ids = {str(item["id"]) for item in document.get("priorities") or []}
    if not priority_ids:
        raise ValueError("invalid evaluation context")
    ages = _duration_map(payload.get("ages"), priority_ids)
    idle = _duration_map(payload.get("idle"), priority_ids)
    normalized_payload = {
        "schema": CONTEXT_SCHEMA,
        "document": document_identity(document),
        "readings": expected_readings,
        "observedAt": observed_at,
        "revision": revision,
        "ages": ages,
        "idle": idle,
    }
    return EvaluationContext(
        observed_at=str(observed_at),
        revision=revision,
        ages=ages,
        idle=idle,
        payload=normalized_payload,
    )


def compose_readings(
    document: Mapping[str, Any],
    sources: Mapping[str, ReadingsEnvelope],
    *,
    observed_at: str,
    revision: str,
) -> tuple[ReadingsEnvelope, dict[str, Any]]:
    """Compose disjoint producer envelopes and bind their provenance."""
    if not isinstance(sources, Mapping) or not sources:
        raise ValueError("invalid readings composition")
    if not isinstance(revision, str) or not revision or len(revision) > 240:
        raise ValueError("invalid readings composition")
    composition_time = _timestamp(observed_at)
    merged: dict[str, Any] = {}
    source_refs: list[dict[str, Any]] = []
    for source_id in sorted(sources):
        if not isinstance(source_id, str) or not IDENTIFIER.fullmatch(source_id):
            raise ValueError("invalid readings composition source")
        source = sources[source_id]
        if not isinstance(source, ReadingsEnvelope):
            raise ValueError("invalid readings composition source")
        bound = load_readings(document, source.payload)
        if _timestamp(bound.observed_at) > composition_time:
            raise ValueError("readings composition source is from the future")
        overlap = set(merged) & set(bound.payload["readings"])
        if overlap:
            raise ValueError("readings composition has duplicate signals")
        merged.update(bound.payload["readings"])
        source_refs.append({"id": source_id, **bound.receipt_ref()})

    output_payload = {
        "schema": READINGS_SCHEMA,
        "document": document_identity(document),
        "observedAt": observed_at,
        "revision": revision,
        "readings": merged,
    }
    output = load_readings(document, output_payload)
    receipt: dict[str, Any] = {
        "schema": READINGS_COMPOSITION_SCHEMA,
        "document": document_identity(document),
        "sources": source_refs,
        "output": output.receipt_ref(),
        "executionAuthorized": False,
    }
    receipt["receiptDigest"] = canonical_digest(receipt)
    return output, receipt
