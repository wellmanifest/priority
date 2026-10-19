"""wellmanifest/priority — parse, evaluate, and project priority documents.

Propose-only: this module ranks and explains. It never edits a repository.

The document is deliberately two things at once. A priority states a standing
intent with a weight, and it also states, in advance, how that intent revises
itself when the environment moves. Ranking is then a pure function of the
document plus a set of signal readings, which is what makes a rank explainable:
every number can be traced back to a measurement that was named before it was
taken.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA = "wellmanifest.priority/v1"
READINGS_SCHEMA = "wellmanifest.priority/readings/v1"
CONTEXT_SCHEMA = "wellmanifest.priority/evaluation-context/v1"
RANKING_SCHEMA = "wellmanifest.priority/ranking/v1"
RANKING_SCHEMA_V2 = "wellmanifest.priority/ranking/v2"
EVALUATION_ATTESTATION_SCHEMA = "wellmanifest.priority/evaluation-attestation/v1"
EVALUATION_PREDICATE_TYPE = "https://wellmanifest.com/attestations/priority-evaluation/v1"
READINGS_COMPOSITION_SCHEMA = "wellmanifest.priority/readings-composition/v1"

TIERS = ("floor", "standard", "opportunistic")
#: Lexicographic bands. A lower index always outranks a higher one, whatever the
#: weights are; this is what makes "always highest" structural rather than a
#: large number that erodes as lesser work accumulates.
TIER_RANK = {name: index for index, name in enumerate(TIERS)}

SIGNAL_KINDS = ("metric", "event", "schedule")
NUMERIC_OPS = {
    ">": lambda a, b: a > b,
    ">=": lambda a, b: a >= b,
    "<": lambda a, b: a < b,
    "<=": lambda a, b: a <= b,
    "==": lambda a, b: a == b,
    "!=": lambda a, b: a != b,
}
EVENT_OPS = ("changed", "stale")
SCHEDULE_OPS = ("elapsed",)
RELATION_KINDS = ("complementary", "antagonistic", "neutral")
ABSENT_POLICIES = ("hold", "zero")

IDENTIFIER = re.compile(r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$")
SEMVER = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-[0-9A-Za-z.-]+)?$")
DURATION = re.compile(r"^([0-9]+)([smhdw])$")
_DURATION_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def parse_duration(text: str) -> int:
    """Duration in seconds. Raises ValueError so a bad literal is a parse error."""
    match = DURATION.match(text or "")
    if not match:
        raise ValueError(f"malformed duration: {text!r}")
    return int(match.group(1)) * _DURATION_SECONDS[match.group(2)]


def canonical_digest(value: Any) -> str:
    """Return the contract digest of a JSON-compatible value."""
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def document_identity(document: Mapping[str, Any]) -> dict[str, str]:
    """Bind a derived artifact to the exact canonical priority document."""
    return {
        "id": str(document.get("id", "")),
        "version": str(document.get("version", "")),
        "digest": canonical_digest(document),
    }


def _timestamp(value: Any) -> datetime:
    if not isinstance(value, str) or not value or len(value) > 40:
        raise ValueError("invalid readings contract")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("invalid readings contract") from exc
    if parsed.tzinfo is None:
        raise ValueError("invalid readings contract")
    return parsed.astimezone(timezone.utc)


@dataclass
class Finding:
    code: str
    message: str
    path: str = "$"

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message, "path": self.path}

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"{self.code} {self.path}: {self.message}"


# --------------------------------------------------------------------------
# parsing
# --------------------------------------------------------------------------

_QUOTED = re.compile(r'"((?:[^"\\]|\\.)*)"')


def _unquote(value: str) -> str:
    value = value.strip()
    if value.startswith('"') and value.endswith('"') and len(value) >= 2:
        value = value[1:-1]
    return value.replace('\\"', '"').replace("\\\\", "\\")


def _quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _split_keeping_quotes(rest: str) -> list[str]:
    """Split on whitespace, treating a quoted run as one token."""
    tokens: list[str] = []
    buffer = ""
    in_quotes = False
    escape = False
    for char in rest:
        if escape:
            buffer += char
            escape = False
            continue
        if char == "\\":
            buffer += char
            escape = True
            continue
        if char == '"':
            in_quotes = not in_quotes
            buffer += char
            continue
        if char.isspace() and not in_quotes:
            if buffer:
                tokens.append(buffer)
                buffer = ""
            continue
        buffer += char
    if buffer:
        tokens.append(buffer)
    return tokens


def _number(token: str) -> float:
    return float(token)




def _fmt(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else str(value)
