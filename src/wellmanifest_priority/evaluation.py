"""Evaluation, ranking receipts, and attestation verification for wellmanifest/priority."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from wellmanifest_priority.primitives import (
    EVALUATION_ATTESTATION_SCHEMA,
    EVALUATION_PREDICATE_TYPE,
    Finding,
    NUMERIC_OPS,
    RANKING_SCHEMA,
    RANKING_SCHEMA_V2,
    TIERS,
    TIER_RANK,
    _fmt,
    _timestamp,
    canonical_digest,
    document_identity,
    parse_duration,
)
from wellmanifest_priority.validation import (
    EvaluationContext,
    Reading,
    ReadingsEnvelope,
    load_evaluation_context,
    load_readings,
    validate,
)

@dataclass
class Evaluated:
    id: str
    tier: str
    intent: str
    base: float
    effective: float
    satisfied: bool
    explanation: list[str] = field(default_factory=list)
    amended: list[str] = field(default_factory=list)
    retired: bool = False

    @property
    def rank_key(self) -> tuple[int, float]:
        """Tier first, weight second. Weight can never cross a tier boundary."""
        return (TIER_RANK.get(self.tier, len(TIERS)), -self.effective)

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "tier": self.tier,
            "intent": self.intent,
            "base": self.base,
            "effective": round(self.effective, 4),
            "satisfied": self.satisfied,
            "retired": self.retired,
            "explanation": self.explanation,
            "amended": self.amended,
        }


def ranking_receipt(
    document: Mapping[str, Any],
    evaluated: Sequence[Evaluated],
    readings: ReadingsEnvelope | None = None,
) -> dict[str, Any]:
    """Build a deterministic receipt that cannot authorize execution."""
    receipt: dict[str, Any] = {
        "schema": RANKING_SCHEMA,
        "document": document_identity(document),
        "readings": readings.receipt_ref() if readings is not None else None,
        "priorities": [item.as_dict() for item in evaluated],
        "executionAuthorized": False,
    }
    receipt["receiptDigest"] = canonical_digest(receipt)
    return receipt


def ranking_receipt_v2(
    document: Mapping[str, Any],
    context: EvaluationContext,
    readings: ReadingsEnvelope | None = None,
) -> dict[str, Any]:
    """Build a receipt that binds every input affecting deterministic rank."""
    bound_readings = load_readings(document, readings.payload) if readings is not None else None
    bound_context = load_evaluation_context(document, context.payload, bound_readings)
    evaluated = evaluate(
        document,
        bound_readings.readings if bound_readings is not None else None,
        ages=bound_context.ages,
        idle=bound_context.idle,
    )
    receipt: dict[str, Any] = {
        "schema": RANKING_SCHEMA_V2,
        "document": document_identity(document),
        "readings": bound_readings.receipt_ref() if bound_readings is not None else None,
        "context": bound_context.receipt_ref(),
        "priorities": [item.as_dict() for item in evaluated],
        "executionAuthorized": False,
    }
    receipt["receiptDigest"] = canonical_digest(receipt)
    return receipt


@dataclass(frozen=True)
class VerifiedEvaluation:
    """Exact, current evaluation accepted through an external trust boundary."""

    attestation_id: str
    issuer: str
    nonce: str
    audience: str
    payload_digest: str
    ranking_digest: str


def attestation_signing_bytes(attestation: Mapping[str, Any]) -> bytes:
    """Canonical bytes covered by an evaluation attestation signature."""
    if not isinstance(attestation, Mapping) or "signature" not in attestation:
        raise ValueError("invalid evaluation attestation")
    unsigned = {key: value for key, value in attestation.items() if key != "signature"}
    return json.dumps(
        unsigned, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def verify_evaluation_attestation(
    document: Mapping[str, Any],
    context: EvaluationContext,
    receipt: Mapping[str, Any],
    attestation: Mapping[str, Any],
    *,
    readings: ReadingsEnvelope | None = None,
    trusted_issuers: Mapping[str, Iterable[str]],
    expected_audience: str,
    at: datetime,
    consumed_nonces: Iterable[str],
    signature_verifier: Callable[[bytes, Mapping[str, Any]], bool],
) -> VerifiedEvaluation:
    """Verify exact bindings and delegate signature trust to a protected caller.

    This function does not own keys or issuer policy.  ``signature_verifier``
    must cross a separately controlled protected boundary; repository code
    returning ``True`` is not trust evidence.  Nonce consumption remains an
    atomic responsibility of the caller after this function succeeds.
    """
    top_fields = {
        "schema", "predicateType", "attestationId", "issuer", "subject",
        "validity", "antiReplay", "signature", "executionAuthorized",
    }
    if not isinstance(attestation, Mapping) or set(attestation) != top_fields:
        raise ValueError("invalid evaluation attestation")
    if attestation.get("schema") != EVALUATION_ATTESTATION_SCHEMA:
        raise ValueError("invalid evaluation attestation")
    if attestation.get("predicateType") != EVALUATION_PREDICATE_TYPE:
        raise ValueError("invalid evaluation attestation predicate")
    if attestation.get("executionAuthorized") is not False:
        raise ValueError("evaluation attestation cannot authorize execution")

    attestation_id = attestation.get("attestationId")
    if not isinstance(attestation_id, str) or not re.fullmatch(
        r"priority-attestation://[a-z0-9][a-z0-9._:/-]{2,200}", attestation_id
    ):
        raise ValueError("invalid evaluation attestation id")
    issuer = attestation.get("issuer")
    if not isinstance(issuer, Mapping) or set(issuer) != {"id", "implementationDigest"}:
        raise ValueError("invalid evaluation attestation issuer")
    issuer_id = issuer.get("id")
    implementation_digest = issuer.get("implementationDigest")
    if not isinstance(issuer_id, str) or not re.fullmatch(
        r"priority-evaluator://[a-z0-9][a-z0-9._/-]{2,200}", issuer_id
    ):
        raise ValueError("invalid evaluation attestation issuer")
    if not isinstance(implementation_digest, str) or not re.fullmatch(
        r"sha256:[a-f0-9]{64}", implementation_digest
    ):
        raise ValueError("invalid evaluation attestation issuer")
    trusted_digests = set(trusted_issuers.get(issuer_id, ()))
    if implementation_digest not in trusted_digests:
        raise ValueError("untrusted evaluation attestation issuer")

    bound_readings = load_readings(document, readings.payload) if readings is not None else None
    bound_context = load_evaluation_context(document, context.payload, bound_readings)
    expected_receipt = ranking_receipt_v2(document, bound_context, bound_readings)
    if dict(receipt) != expected_receipt:
        raise ValueError("evaluation attestation ranking mismatch")
    subject = attestation.get("subject")
    if not isinstance(subject, Mapping) or set(subject) != {
        "document", "readings", "context", "ranking"
    }:
        raise ValueError("invalid evaluation attestation subject")
    expected_subject = {
        "document": document_identity(document),
        "readings": bound_readings.receipt_ref() if bound_readings is not None else None,
        "context": bound_context.receipt_ref(),
        "ranking": {"schema": RANKING_SCHEMA_V2, "digest": receipt["receiptDigest"]},
    }
    if dict(subject) != expected_subject:
        raise ValueError("evaluation attestation subject mismatch")

    validity = attestation.get("validity")
    if not isinstance(validity, Mapping) or set(validity) != {"issuedAt", "expiresAt"}:
        raise ValueError("invalid evaluation attestation validity")
    issued_at = _timestamp(validity.get("issuedAt"))
    expires_at = _timestamp(validity.get("expiresAt"))
    current = at.astimezone(timezone.utc) if at.tzinfo is not None else None
    if (
        current is None
        or issued_at >= expires_at
        or issued_at < _timestamp(bound_context.observed_at)
        or (expires_at - issued_at).total_seconds() > 900
        or current < issued_at
        or current >= expires_at
    ):
        raise ValueError("evaluation attestation is not current")

    anti_replay = attestation.get("antiReplay")
    if not isinstance(anti_replay, Mapping) or set(anti_replay) != {
        "nonce", "audience", "singleUse"
    }:
        raise ValueError("invalid evaluation attestation replay protection")
    nonce = anti_replay.get("nonce")
    audience = anti_replay.get("audience")
    if (
        not isinstance(nonce, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{24,128}", nonce)
        or nonce in set(consumed_nonces)
        or not isinstance(audience, str)
        or not re.fullmatch(r"[a-z][a-z0-9+.-]*://[A-Za-z0-9][A-Za-z0-9._:/-]{1,238}", audience)
        or audience != expected_audience
        or anti_replay.get("singleUse") is not True
    ):
        raise ValueError("invalid evaluation attestation replay protection")

    signature = attestation.get("signature")
    if not isinstance(signature, Mapping) or set(signature) != {
        "scheme", "keyId", "value"
    }:
        raise ValueError("invalid evaluation attestation signature")
    if signature.get("scheme") not in {"ed25519", "sigstore"}:
        raise ValueError("invalid evaluation attestation signature")
    if not isinstance(signature.get("keyId"), str) or not 3 <= len(signature["keyId"]) <= 200:
        raise ValueError("invalid evaluation attestation signature")
    if not isinstance(signature.get("value"), str) or not re.fullmatch(
        r"[A-Za-z0-9_+=./:-]{16,4096}", signature["value"]
    ):
        raise ValueError("invalid evaluation attestation signature")
    signing_bytes = attestation_signing_bytes(attestation)
    if not signature_verifier(signing_bytes, signature):
        raise ValueError("evaluation attestation signature verification failed")
    return VerifiedEvaluation(
        attestation_id=attestation_id,
        issuer=issuer_id,
        nonce=nonce,
        audience=audience,
        payload_digest=canonical_digest(json.loads(signing_bytes)),
        ranking_digest=receipt["receiptDigest"],
    )


def _condition_holds(
    condition: Mapping[str, Any],
    signals: Mapping[str, Mapping[str, Any]],
    readings: Mapping[str, Reading],
) -> bool:
    """True when a condition fires against the current readings.

    A missing reading never fires unless the signal declares ``ABSENT zero``:
    absence of evidence must not raise a priority, or the ranking drifts towards
    whatever is least measured.
    """
    name = condition.get("signal")
    signal = signals.get(name)
    if signal is None:
        return False
    reading = readings.get(name)
    kind = signal.get("kind")

    if reading is not None and signal.get("window"):
        if reading.observed_age_seconds > parse_duration(str(signal["window"])):
            reading = None

    if reading is None or (kind == "metric" and reading.value is None):
        if signal.get("absent", "hold") != "zero":
            return False
        reading = Reading(value=0.0)

    if kind == "metric":
        op = NUMERIC_OPS.get(condition.get("op"))
        return bool(op and op(float(reading.value), float(condition.get("value", 0))))
    if kind == "event":
        if condition.get("op") == "changed":
            return reading.changed
        return reading.age_seconds >= float(condition.get("value", 0))
    return reading.age_seconds >= float(condition.get("value", 0))


def evaluate(
    document: Mapping[str, Any],
    readings: Mapping[str, Reading] | None = None,
    *,
    ages: Mapping[str, float] | None = None,
    idle: Mapping[str, float] | None = None,
) -> list[Evaluated]:
    """Rank the document's priorities against a set of readings.

    ``ages`` is how long each priority has been open, in seconds, and drives
    escalation and decay. ``idle`` is how long the surface a priority touches has
    gone untouched, and drives the starvation term — the term that keeps
    development even instead of letting a fleet optimize into its hot spots.
    """
    readings = dict(readings or {})
    ages = dict(ages or {})
    idle = dict(idle or {})
    signals = {signal["name"]: signal for signal in document.get("signals") or []}

    results: list[Evaluated] = []
    for item in document.get("priorities") or []:
        tier = item.get("tier", "standard")
        intent = item.get("intent", "")
        base = float(item.get("base", 1))
        weight = base
        explanation: list[str] = []
        amended: list[str] = []
        retired = False

        # Amendments run first: they can change the intent the weight applies to.
        for amend in item.get("amendments") or []:
            if not _condition_holds(amend, signals, readings):
                continue
            hold = amend.get("for")
            if hold:
                reading = readings.get(amend["signal"])
                if reading is None or reading.age_seconds < parse_duration(hold):
                    continue
            if amend.get("rewriteIntent"):
                intent = amend["rewriteIntent"]
            if amend.get("setTier"):
                tier = amend["setTier"]
            if amend.get("setBase") is not None:
                base = float(amend["setBase"])
                weight = base
            if amend.get("retire"):
                retired = True
            amended.append(amend.get("because") or f"amended on {amend['signal']}")

        for rule in item.get("rules") or []:
            if not _condition_holds(rule, signals, readings):
                continue
            factor = float(rule.get("factor", 1))
            weight *= factor
            explanation.append(
                f"{rule['action'].lower()} ×{_fmt(factor)} on "
                f"{rule['signal']} {rule['op']} {_fmt(float(rule['value']))}"
                + (f" — {rule['because']}" if rule.get("because") else "")
            )

        age = float(ages.get(item["id"], 0.0))
        escalate = item.get("escalate")
        if escalate and age > 0:
            periods = age / parse_duration(escalate["per"])
            multiplier = float(escalate["factor"]) ** periods
            weight *= multiplier
            explanation.append(f"escalated ×{multiplier:.2f} over {periods:.1f} period(s) unresolved")
        decay = item.get("decay")
        if decay and age > 0:
            periods = age / parse_duration(decay["per"])
            multiplier = float(decay["factor"]) ** periods
            weight *= multiplier
            explanation.append(f"decayed ×{multiplier:.2f} over {periods:.1f} period(s) untaken")

        starvation = item.get("starvation")
        if starvation:
            untouched = float(idle.get(item["id"], 0.0))
            periods = untouched / parse_duration(starvation["per"])
            points = float(starvation["points"]) * periods
            cap = starvation.get("cap")
            if cap is not None:
                points = min(points, float(cap))
            if points > 0:
                weight += points
                explanation.append(f"starvation +{points:.1f} after {periods:.1f} idle period(s)")

        satisfied = False
        condition = item.get("satisfiedWhen")
        if condition and _condition_holds(condition, signals, readings):
            satisfied = True

        results.append(
            Evaluated(
                id=item["id"],
                tier=tier,
                intent=intent,
                base=base,
                effective=weight,
                satisfied=satisfied,
                explanation=explanation,
                amended=amended,
                retired=retired,
            )
        )

    results.sort(key=lambda evaluated: evaluated.rank_key)
    return results


