"""wellmanifest/priority — parse, evaluate, and project priority documents.

Propose-only: this module ranks and explains. It never edits a repository.
Thin facade over wellmanifest_priority (REUSE-011).
"""

from __future__ import annotations

import sys
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from wellmanifest_priority import *  # noqa: F401,F403
from wellmanifest_priority.evaluation import _condition_holds  # noqa: F401
from wellmanifest_priority.parser import _load, _report, main  # noqa: F401
from wellmanifest_priority.primitives import (  # noqa: F401
    _DURATION_SECONDS,
    _QUOTED,
    _fmt,
    _number,
    _quote,
    _split_keeping_quotes,
    _timestamp,
    _unquote,
)
from wellmanifest_priority.projection import MARKER_BEGIN, MARKER_END, PROJECTION_TARGETS, _jaccard, project_markdown, project_markdown_block  # noqa: F401
from wellmanifest_priority.validation import DOCUMENT_KEYS, PRIORITY_KEYS, _condition_findings, _duration_map  # noqa: F401


if __name__ == "__main__":
    raise SystemExit(main())
