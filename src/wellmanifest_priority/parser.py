"""wellmanifest/priority — parse, evaluate, and project priority documents.

Propose-only: this module ranks and explains. It never edits a repository.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from wellmanifest_priority.evaluation import (
    Evaluated,
    VerifiedEvaluation,
    attestation_signing_bytes,
    evaluate,
    ranking_receipt,
    ranking_receipt_v2,
    verify_evaluation_attestation,
    _condition_holds,
)
from wellmanifest_priority.primitives import (
    ABSENT_POLICIES,
    CONTEXT_SCHEMA,
    DURATION,
    EVALUATION_ATTESTATION_SCHEMA,
    EVALUATION_PREDICATE_TYPE,
    EVENT_OPS,
    Finding,
    IDENTIFIER,
    NUMERIC_OPS,
    RANKING_SCHEMA,
    RANKING_SCHEMA_V2,
    READINGS_COMPOSITION_SCHEMA,
    READINGS_SCHEMA,
    RELATION_KINDS,
    SCHEDULE_OPS,
    SCHEMA,
    SEMVER,
    SIGNAL_KINDS,
    TIERS,
    TIER_RANK,
    _DURATION_SECONDS,
    _QUOTED,
    _fmt,
    _number,
    _quote,
    _split_keeping_quotes,
    _timestamp,
    _unquote,
    canonical_digest,
    document_identity,
    parse_duration,
)
from wellmanifest_priority.projection import (
    MARKER_BEGIN,
    MARKER_END,
    _jaccard,
    antagonisms,
    complementarity,
    drift,
    project,
    project_markdown,
    project_markdown_block,
    select,
    splice,
)
from wellmanifest_priority.validation import (
    DOCUMENT_KEYS,
    EvaluationContext,
    PRIORITY_KEYS,
    Reading,
    ReadingsEnvelope,
    _condition_findings,
    _duration_map,
    compose_readings,
    load_evaluation_context,
    load_readings,
    validate,
)

_INDENT0_DOC_KEYS = {"SCHEMA": "schema", "ID": "id", "VERSION": "version", "EFFECT": "effect"}
_SIGNAL_KEYS = {"UNIT": ("unit", _unquote), "WINDOW": ("window", str), "ABSENT": ("absent", str)}


def _parse_on_rule(priority: dict[str, Any], rest: str) -> None:
    tokens = _split_keeping_quotes(rest)
    rule: dict[str, Any] = {
        "signal": tokens[0],
        "op": tokens[1],
        "value": _number(tokens[2]),
        "action": tokens[3],
        "factor": _number(tokens[4]),
    }
    if _QUOTED.search(rest) and "BECAUSE" in rest:
        rule["because"] = _unquote(rest.split("BECAUSE", 1)[1])
    priority["rules"].append(rule)


def _parse_rate_spec(rest: str) -> dict[str, Any]:
    factor, _, per = rest.partition(" PER ")
    return {"factor": _number(factor), "per": per.strip()}


def _parse_starvation(rest: str) -> dict[str, Any]:
    tokens = _split_keeping_quotes(rest)
    entry: dict[str, Any] = {"points": _number(tokens[0]), "per": tokens[2]}
    if "CAP" in tokens:
        entry["cap"] = _number(tokens[tokens.index("CAP") + 1])
    return entry


def _parse_satisfied_when(rest: str) -> dict[str, Any]:
    sig, op, value = _split_keeping_quotes(rest)[:3]
    return {"signal": sig, "op": op, "value": _number(value)}


_PRIORITY_INDENT2_HANDLERS: dict[str, Callable[[dict[str, Any], str], None]] = {
    "TIER": lambda p, r: p.__setitem__("tier", r),
    "INTENT": lambda p, r: p.__setitem__("intent", _unquote(r)),
    "BECAUSE": lambda p, r: p.__setitem__("because", _unquote(r)),
    "BASE": lambda p, r: p.__setitem__("base", _number(r)),
    "TOUCHES": lambda p, r: p["touches"].append(r),
    "SATISFIED_WHEN": lambda p, r: p.__setitem__("satisfiedWhen", _parse_satisfied_when(r)),
    "ON": _parse_on_rule,
    "ESCALATE": lambda p, r: p.__setitem__("escalate", _parse_rate_spec(r)),
    "DECAY": lambda p, r: p.__setitem__("decay", _parse_rate_spec(r)),
    "STARVATION": lambda p, r: p.__setitem__("starvation", _parse_starvation(r)),
}


def _apply_amend_indent4(amend: dict[str, Any], head: str, rest: str) -> None:
    if head == "REWRITE":
        what, _, value = rest.partition(" ")
        if what == "INTENT":
            amend["rewriteIntent"] = _unquote(value)
    elif head == "SET":
        what, _, value = rest.partition(" ")
        if what == "TIER":
            amend["setTier"] = value.strip()
        elif what == "BASE":
            amend["setBase"] = _number(value.strip())
    elif head == "RETIRE":
        amend["retire"] = True
    elif head == "BECAUSE":
        amend["because"] = _unquote(rest)


def parse(text: str) -> dict[str, Any]:
    """Parse the text projection into the canonical JSON AST."""
    document: dict[str, Any] = {"schema": SCHEMA, "signals": [], "priorities": [], "relations": []}
    priority: dict[str, Any] | None = None
    signal: dict[str, Any] | None = None
    amend: dict[str, Any] | None = None
    relation: dict[str, Any] | None = None

    for raw in text.splitlines():
        line = raw.split("#", 1)[0].rstrip() if not raw.strip().startswith("#") else ""
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        head, _, rest = line.strip().partition(" ")
        rest = rest.strip()

        if indent == 0:
            signal = amend = relation = None
            if head in _INDENT0_DOC_KEYS:
                document[_INDENT0_DOC_KEYS[head]] = rest
            elif head == "SIGNAL":
                name, kind, producer = (_split_keeping_quotes(rest) + ["", "", ""])[:3]
                signal = {"name": name, "kind": kind, "producer": _unquote(producer)}
                document["signals"].append(signal)
                priority = None
            elif head == "PRIORITY":
                priority = {"id": rest, "rules": [], "amendments": [], "touches": []}
                document["priorities"].append(priority)
            elif head == "RELATION":
                tokens = _split_keeping_quotes(rest)
                relation = {"a": tokens[0], "b": tokens[1], "kind": tokens[2]}
                if len(tokens) > 3:
                    relation["strength"] = _number(tokens[3])
                document["relations"].append(relation)
                priority = None
            continue

        if signal is not None and indent == 2:
            if head in _SIGNAL_KEYS:
                key, fn = _SIGNAL_KEYS[head]
                signal[key] = fn(rest)
            continue

        if relation is not None and indent == 2 and head == "BECAUSE":
            relation["because"] = _unquote(rest)
            continue

        if priority is None:
            continue

        if indent == 4 and amend is not None:
            _apply_amend_indent4(amend, head, rest)
            continue

        if indent == 2:
            amend = None
            handler = _PRIORITY_INDENT2_HANDLERS.get(head)
            if handler is not None:
                handler(priority, rest)
            elif head == "AMEND":
                tokens = _split_keeping_quotes(rest)
                amend = {"signal": tokens[1], "op": tokens[2], "value": _number(tokens[3])}
                if "FOR" in tokens:
                    amend["for"] = tokens[tokens.index("FOR") + 1]
                priority["amendments"].append(amend)
    return document

def render(document: Mapping[str, Any]) -> str:
    """Render the AST back to the text projection."""
    lines = ["DOCUMENT PRIORITY", f"SCHEMA {document.get('schema', SCHEMA)}"]
    if document.get("id"):
        lines.append(f"ID {document['id']}")
    if document.get("version"):
        lines.append(f"VERSION {document['version']}")
    lines.append(f"EFFECT {document.get('effect', 'propose-only')}")

    for signal in document.get("signals") or []:
        lines.append("")
        lines.append(f"SIGNAL {signal['name']} {signal['kind']} {_quote(signal.get('producer', ''))}")
        if signal.get("unit"):
            lines.append(f"  UNIT {_quote(signal['unit'])}")
        if signal.get("window"):
            lines.append(f"  WINDOW {signal['window']}")
        if signal.get("absent"):
            lines.append(f"  ABSENT {signal['absent']}")

    for item in document.get("priorities") or []:
        lines.append("")
        lines.append(f"PRIORITY {item['id']}")
        lines.append(f"  TIER {item.get('tier', 'standard')}")
        if item.get("intent"):
            lines.append(f"  INTENT {_quote(item['intent'])}")
        if item.get("because"):
            lines.append(f"  BECAUSE {_quote(item['because'])}")
        if item.get("base") is not None:
            lines.append(f"  BASE {_fmt(item['base'])}")
        for glob in item.get("touches") or []:
            lines.append(f"  TOUCHES {glob}")
        satisfied = item.get("satisfiedWhen")
        if satisfied:
            lines.append(
                f"  SATISFIED_WHEN {satisfied['signal']} {satisfied['op']} {_fmt(satisfied['value'])}"
            )
        for rule in item.get("rules") or []:
            because = f" BECAUSE {_quote(rule['because'])}" if rule.get("because") else ""
            lines.append(
                f"  ON {rule['signal']} {rule['op']} {_fmt(rule['value'])} "
                f"{rule['action']} {_fmt(rule['factor'])}{because}"
            )
        if item.get("escalate"):
            lines.append(f"  ESCALATE {_fmt(item['escalate']['factor'])} PER {item['escalate']['per']}")
        if item.get("decay"):
            lines.append(f"  DECAY {_fmt(item['decay']['factor'])} PER {item['decay']['per']}")
        starvation = item.get("starvation")
        if starvation:
            cap = f" CAP {_fmt(starvation['cap'])}" if starvation.get("cap") is not None else ""
            lines.append(
                f"  STARVATION {_fmt(starvation['points'])} PER {starvation['per']}{cap}"
            )
        for amend in item.get("amendments") or []:
            window = f" FOR {amend['for']}" if amend.get("for") else ""
            lines.append(
                f"  AMEND WHEN {amend['signal']} {amend['op']} {_fmt(amend['value'])}{window}"
            )
            if amend.get("rewriteIntent"):
                lines.append(f"    REWRITE INTENT {_quote(amend['rewriteIntent'])}")
            if amend.get("setTier"):
                lines.append(f"    SET TIER {amend['setTier']}")
            if amend.get("setBase") is not None:
                lines.append(f"    SET BASE {_fmt(amend['setBase'])}")
            if amend.get("retire"):
                lines.append("    RETIRE")
            if amend.get("because"):
                lines.append(f"    BECAUSE {_quote(amend['because'])}")

    for relation in document.get("relations") or []:
        lines.append("")
        strength = f" {_fmt(relation['strength'])}" if relation.get("strength") is not None else ""
        lines.append(f"RELATION {relation['a']} {relation['b']} {relation['kind']}{strength}")
        if relation.get("because"):
            lines.append(f"  BECAUSE {_quote(relation['because'])}")

    lines.append("")
    return "\n".join(lines)



def _load(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".json":
        return json.loads(text)
    return parse(text)


def _report(findings: Sequence[Finding], fmt: str) -> str:
    if fmt == "json":
        return json.dumps([finding.as_dict() for finding in findings], indent=2)
    return "\n".join(str(finding) for finding in findings) or "ok"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="priority", description=__doc__.splitlines()[0])
    parser.add_argument("--format", default="text", choices=["text", "json"])
    sub = parser.add_subparsers(dest="command", required=True)

    for name in ("validate", "render", "rank", "matrix", "select", "receipt", "project", "check"):
        child = sub.add_parser(name)
        child.add_argument("document", type=Path)
        child.add_argument("--root", type=Path, default=Path("."))
        child.add_argument(
            "--format", choices=("text", "json"), default=argparse.SUPPRESS
        )
        if name in {"rank", "select", "receipt", "project", "check"}:
            child.add_argument(
                "--readings",
                type=Path,
                help="wellmanifest.priority/readings/v1 JSON envelope",
            )
            child.add_argument(
                "--context",
                type=Path,
                help="wellmanifest.priority/evaluation-context/v1 JSON envelope",
            )
        if name == "select":
            child.add_argument("--capacity", type=int, default=3)

    args = parser.parse_args(argv)
    document = _load(args.document)

    findings = validate(document)
    if args.command == "validate":
        print(_report(findings, args.format))
        return 1 if findings else 0
    if findings:
        print(_report(findings, args.format), file=sys.stderr)
        return 1

    if args.command == "render":
        print(render(document))
        return 0

    readings: dict[str, Reading] = {}
    envelope: ReadingsEnvelope | None = None
    if getattr(args, "readings", None):
        raw = json.loads(args.readings.read_text())
        envelope = load_readings(document, raw)
        readings = dict(envelope.readings)

    context: EvaluationContext | None = None
    if getattr(args, "context", None):
        raw_context = json.loads(args.context.read_text())
        context = load_evaluation_context(document, raw_context, envelope)

    evaluated = evaluate(
        document,
        readings,
        ages=context.ages if context is not None else None,
        idle=context.idle if context is not None else None,
    )
    matrix = complementarity(document)

    if args.command == "rank":
        if args.format == "json":
            print(json.dumps([item.as_dict() for item in evaluated], indent=2))
        else:
            for item in evaluated:
                mark = "x" if item.satisfied else " "
                print(f"[{mark}] {item.tier:14s} {item.effective:8.1f}  {item.id} — {item.intent}")
                for reason in item.explanation + item.amended:
                    print(f"                              · {reason}")
        return 0

    if args.command == "matrix":
        payload = {
            "pairs": {f"{a}|{b}": entry for (a, b), entry in sorted(matrix.items())},
            "antagonisms": antagonisms(matrix),
        }
        if args.format == "json":
            print(json.dumps(payload, indent=2))
        else:
            for (a, b), entry in sorted(matrix.items()):
                print(f"{entry['score']:+.2f} [{entry['source']:8s}] {a} ~ {b}")
            for item in payload["antagonisms"]:
                print(f"ANTAGONISM {item['pair'][0]} ~ {item['pair'][1]} ({item['score']:+.2f})")
        return 0

    if args.command == "select":
        chosen = select(evaluated, matrix, capacity=args.capacity)
        if args.format == "json":
            print(json.dumps([item.as_dict() for item in chosen], indent=2))
        else:
            for item in chosen:
                print(f"{item.tier:14s} {item.effective:8.1f}  {item.id} — {item.intent}")
        return 0

    if args.command == "receipt":
        receipt = (
            ranking_receipt_v2(document, context, envelope)
            if context is not None
            else ranking_receipt(document, evaluated, envelope)
        )
        print(json.dumps(receipt, indent=2))
        return 0

    rendered = project(document, evaluated, readings=envelope, context=context)
    if args.command == "project":
        if args.format == "json":
            print(json.dumps(rendered, indent=2))
        else:
            for path, content in rendered.items():
                print(f"--- {path}")
                print(content)
        return 0

    problems = drift(args.root, rendered)
    print(_report(problems, args.format))
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
