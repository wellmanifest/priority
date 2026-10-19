"""Complementarity matrix, portfolio selection, and markdown projection for wellmanifest/priority."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from wellmanifest_priority.evaluation import (
    Evaluated,
    ranking_receipt,
    ranking_receipt_v2,
)
from wellmanifest_priority.primitives import (
    Finding,
    TIERS,
    TIER_RANK,
    _fmt,
)
from wellmanifest_priority.validation import (
    EvaluationContext,
    ReadingsEnvelope,
)

def _jaccard(a: Iterable[str], b: Iterable[str]) -> float:
    left, right = set(a), set(b)
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def complementarity(
    document: Mapping[str, Any],
    *,
    comovement: Mapping[tuple[str, str], float] | None = None,
    weights: tuple[float, float, float] = (0.4, 0.2, 0.4),
) -> dict[tuple[str, str], dict[str, float]]:
    """Pairwise complementarity in [-1, 1].

    Three observables, deliberately kept separate so a score can be argued with:

    * ``paths``   — Jaccard overlap of the surfaces two priorities touch. Shared
      surface is where both the savings and the collisions live.
    * ``signals`` — overlap of the measurements that drive them.
    * ``observed``— did satisfying one actually move the other's signal, and in
      which direction. This is the only outcome-grounded term, and the one that
      catches a pairing that looks complementary and is not.

    A declared ``RELATION`` overrides the computation: a human who has looked at
    two priorities outranks a similarity score.
    """
    comovement = dict(comovement or {})
    declared: dict[tuple[str, str], Mapping[str, Any]] = {}
    for relation in document.get("relations") or []:
        declared[tuple(sorted((relation["a"], relation["b"])))] = relation

    items = list(document.get("priorities") or [])
    signals_of = {
        item["id"]: {rule["signal"] for rule in item.get("rules") or []}
        | ({item["satisfiedWhen"]["signal"]} if item.get("satisfiedWhen") else set())
        for item in items
    }
    touches_of = {item["id"]: set(item.get("touches") or []) for item in items}

    matrix: dict[tuple[str, str], dict[str, float]] = {}
    for left_index, left in enumerate(items):
        for right in items[left_index + 1 :]:
            key = tuple(sorted((left["id"], right["id"])))
            paths = _jaccard(touches_of[left["id"]], touches_of[right["id"]])
            shared = _jaccard(signals_of[left["id"]], signals_of[right["id"]])
            observed = float(comovement.get(key, comovement.get(key[::-1], 0.0)))
            score = weights[0] * paths + weights[1] * shared + weights[2] * observed
            entry = {
                "paths": round(paths, 4),
                "signals": round(shared, 4),
                "observed": round(observed, 4),
                "score": round(max(-1.0, min(1.0, score)), 4),
                "source": "measured",
            }
            relation = declared.get(key)
            if relation is not None:
                strength = relation.get("strength")
                if strength is None:
                    strength = {"complementary": 1.0, "antagonistic": -1.0, "neutral": 0.0}[relation["kind"]]
                entry["score"] = round(float(strength), 4)
                entry["source"] = "declared"
                entry["kind"] = relation["kind"]
            matrix[key] = entry
    return matrix


def antagonisms(matrix: Mapping[tuple[str, str], Mapping[str, float]], threshold: float = -0.2) -> list[dict[str, Any]]:
    """Pairs that work against each other.

    Reported rather than silently down-weighted: a standing negative score means
    two intents disagree, which is a question for a human and not an
    optimization to solve.
    """
    return [
        {"pair": list(pair), **dict(entry)}
        for pair, entry in sorted(matrix.items())
        if float(entry.get("score", 0)) <= threshold
    ]


def select(
    evaluated: Sequence[Evaluated],
    matrix: Mapping[tuple[str, str], Mapping[str, float]],
    *,
    capacity: int = 3,
    lam: float = 0.5,
) -> list[Evaluated]:
    """Greedy set selection: weight plus complementarity, floor items mandatory.

    Ranking one item at a time produces batches that fight each other, so the
    unit of selection is the set.
    """
    open_items = [item for item in evaluated if not item.satisfied and not item.retired]
    chosen = [item for item in open_items if item.tier == "floor"]
    remaining = [item for item in open_items if item.tier != "floor"]

    def pair_bonus(candidate: Evaluated, picked: Sequence[Evaluated]) -> float:
        total = 0.0
        for other in picked:
            key = tuple(sorted((candidate.id, other.id)))
            total += float(matrix.get(key, {}).get("score", 0.0))
        return total

    while remaining and len(chosen) < max(capacity, len(chosen)):
        best = max(remaining, key=lambda item: item.effective + lam * pair_bonus(item, chosen))
        chosen.append(best)
        remaining.remove(best)
    return sorted(chosen, key=lambda item: item.rank_key)


# --------------------------------------------------------------------------
# projection to agent-facing files
# --------------------------------------------------------------------------

#: Where each agent reads its standing instructions. Vendors will not converge on
#: one format, so the document is the authority and each of these is generated.
PROJECTION_TARGETS = {
    "agents": "AGENTS.md",          # Codex / ChatGPT, and the ecosystem's own contract
    "claude": "CLAUDE.md",          # Claude Code
    "gemini": "GEMINI.md",          # Gemini CLI
    "cursor": ".cursor/rules/priority.mdc",
    "json": ".priority/ranking.json",  # for CI, hooks, and non-agent consumers
}

MARKER_BEGIN = "<!-- BEGIN wellmanifest.priority -->"
MARKER_END = "<!-- END wellmanifest.priority -->"


def project_markdown(evaluated: Sequence[Evaluated], *, title: str = "Priorities") -> str:
    """The shared body every markdown projection embeds.

    Ordering is explicit and the reason for each rank travels with it: an agent
    that can see why something ranks where it does can tell when the reason has
    stopped applying, which is the whole point of publishing the explanation.
    """
    lines = [
        MARKER_BEGIN,
        f"## {title}",
        "",
        "Generated from the priority document. Do not edit this block by hand:",
        "it is regenerated, and a hand edit is reported as drift.",
        "",
        "Work the tiers in order. A `floor` item outranks every `standard` item",
        "regardless of weight — that is the point of the tier, not a tie-break.",
        "",
    ]
    for tier in TIERS:
        band = [item for item in evaluated if item.tier == tier and not item.retired]
        if not band:
            continue
        lines.append(f"### {tier}")
        lines.append("")
        for item in band:
            state = " *(satisfied)*" if item.satisfied else ""
            lines.append(f"- **{item.id}** — {item.intent}{state}")
            lines.append(f"  - weight {item.effective:.1f} (base {item.base:.0f})")
            for reason in item.explanation:
                lines.append(f"  - {reason}")
            for reason in item.amended:
                lines.append(f"  - amended: {reason}")
        lines.append("")
    lines.append(MARKER_END)
    return "\n".join(lines)


def splice(existing: str, block: str) -> str:
    """Replace the managed block in *existing*, or append it.

    Everything outside the markers is left alone: these files carry
    hand-written instructions too, and a projection that overwrote them would
    make itself unwelcome.
    """
    if MARKER_BEGIN in existing and MARKER_END in existing:
        head = existing.split(MARKER_BEGIN, 1)[0]
        tail = existing.split(MARKER_END, 1)[1]
        return head + block + tail
    separator = "" if not existing or existing.endswith("\n\n") else ("\n" if existing.endswith("\n") else "\n\n")
    return existing + separator + block + "\n"


def project(
    document: Mapping[str, Any],
    evaluated: Sequence[Evaluated],
    targets: Mapping[str, str] | None = None,
    readings: ReadingsEnvelope | None = None,
    context: EvaluationContext | None = None,
) -> dict[str, str]:
    """Render every agent-facing projection. Returns {path: content}."""
    targets = dict(targets or PROJECTION_TARGETS)
    block = project_markdown(evaluated)
    out: dict[str, str] = {}
    for name, path in targets.items():
        if name == "json":
            receipt = (
                ranking_receipt_v2(document, context, readings)
                if context is not None
                else ranking_receipt(document, evaluated, readings)
            )
            out[path] = json.dumps(
                receipt, indent=2
            ) + "\n"
        else:
            out[path] = block + "\n"
    return out


def drift(root: Path, rendered: Mapping[str, str]) -> list[Finding]:
    """Report projections that no longer match the document."""
    findings: list[Finding] = []
    for path, content in rendered.items():
        target = root / path
        if not target.exists():
            findings.append(Finding("PRIORITY-PROJECTION-001", f"projection missing: {path}", path))
            continue
        current = target.read_text(encoding="utf-8")
        if path.endswith(".json"):
            if current.strip() != content.strip():
                findings.append(Finding("PRIORITY-PROJECTION-001", f"projection is stale: {path}", path))
            continue
        if MARKER_BEGIN not in current:
            findings.append(Finding("PRIORITY-PROJECTION-001", f"managed block missing from {path}", path))
        elif splice(current, project_markdown_block(content)) != current:
            findings.append(Finding("PRIORITY-PROJECTION-001", f"projection is stale: {path}", path))
    return findings


def project_markdown_block(content: str) -> str:
    """Extract the managed block from a rendered projection."""
    if MARKER_BEGIN in content and MARKER_END in content:
        return MARKER_BEGIN + content.split(MARKER_BEGIN, 1)[1].split(MARKER_END, 1)[0] + MARKER_END
    return content.strip()


