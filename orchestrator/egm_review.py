"""EGM-style Goldfish review loop for agent-sandbox.

Maps Google's Elephant-Goldfish Model (EGM) workflow onto this repo:
  Elephant = the long-context caller (e.g. Muse) that holds the project
             context and drafts the specification. It is NOT in this file.
  Goldfish = one fresh subprocess per reviewer. Each reviewer gets ONLY
             the spec doc + referenced source file paths -- no conversation
             history, no prior decisions, no project context. That is what
             makes it a goldfish: it cannot "helpfully" fill gaps from
             memory, so unstated assumptions and blind spots surface.

NOTE ON PROVENANCE (2026-12-04): the verbatim EGM skill prompts
(skills/egm-review/SKILL.md, skills/egm-review-loop/SKILL.md and their
agent/standard files, google/elephant-goldfish-model, Apache-2.0) were
NOT imported into this repo. The upstream clone tripped an execution-risk
check, so copying its files in is blocked pending Ryan's explicit
go-ahead. This module is a compatible scaffold: it implements the same
documented workflow (fresh subprocess reviewers, doc + source only,
find unstated assumptions / unclear requirements / implementation risks)
with a short reviewer prompt written for this repo. Swap-in point: if the
upstream prompts are later approved for import, place them under
orchestrator/egm_prompts/ and point GOLDFISH_PROMPT_TEMPLATE at them --
no endpoint or ledger change is needed.

Goldfish isolation evidence: every reviewer is spawned via
orchestrator.executor_registry.run(), i.e. a brand-new OS subprocess
(`claude --print -p <prompt>`). The prompt string contains only the file
paths and the review instruction. Nothing else from the caller crosses
the process boundary. If the executor binary cannot be found, the review
fails loudly with executor_missing -- a missing goldfish is reported,
never faked.
"""

import os
import re
import shutil
import uuid
from pathlib import Path
from typing import Any, Sequence

from orchestrator import executor_registry
from orchestrator.ledger_bridge import (
    DEFAULT_LEDGER_DB,
    _normalize_paths,
    lock_baseline,
)

REPO_ROOT = Path(__file__).parent.parent.resolve()

# Candidate locations for the Claude Code CLI. `claude` is NOT on the
# default non-login PATH on this Mac, so resolve it explicitly instead
# of relying on shutil.which() alone.
_CLAUDE_CANDIDATES = [
    Path.home() / ".local" / "bin" / "claude",
    Path("/opt/homebrew/bin/claude"),
]

# 2026-12-04: Ryan is not using Claude right now.
# Goldfish executor is DISABLED, not deleted, so it can be re-enabled
# later with EGM_CLAUDE_ENABLED=1. While disabled, run_egm_review()
# returns status "disabled" and never spawns `claude`, so no
# `claude /login` is needed and no "Not logged in" failure is produced.
EGM_CLAUDE_ENABLED = os.environ.get("EGM_CLAUDE_ENABLED", "0") == "1"

GOLDFISH_PROMPT_TEMPLATE = """You are a fresh design reviewer with no prior context about this project. \
You have NOT seen any earlier conversation, decisions, or project history. \
Review ONLY the files listed below. Do not invent context you were not given.

Files to review:
{file_list}

Your job: find what is NOT clearly stated or does not line up.
- Unstated assumptions: things the document assumes but never says.
- Unclear requirements: wording a reasonable implementer could read two ways.
- Contradictions: places where the document and the source code disagree,
  or where the document disagrees with itself.
- Implementation risks: steps that cannot be built or tested as written.

Rules:
- Base every finding ONLY on the listed files. Do not use outside knowledge
  about the project.
- Write findings as a numbered list. Each finding on its own line(s), in
  this shape: `N. [file:line or section] severity: issue`.
  Severity is one of: critical, major, minor.
- Be adversarial and specific. Quote the exact wording that is unclear.
- If there is genuinely nothing wrong, write exactly: NO FINDINGS
- Do not write code, do not fix anything, do not ask questions.
"""

_FINDING_RE = re.compile(r"^\s*(?:\d+[.)]|[-*])\s+(.+)$")


def resolve_claude_binary() -> str | None:
    """Return an absolute path to a working `claude` CLI, or None."""
    found = shutil.which("claude")
    if found:
        return found
    for candidate in _CLAUDE_CANDIDATES:
        if candidate.is_file() and candidate.exists():
            return str(candidate)
    return None


def _ensure_goldfish_executor() -> str:
    """Register (or re-register) a goldfish executor with an absolute binary.

    Returns the executor name. Raises RuntimeError if no CLI is available.
    """
    binary = resolve_claude_binary()
    if not binary:
        raise RuntimeError(
            "executor_missing: no `claude` CLI found (checked PATH, "
            "~/.local/bin/claude, /opt/homebrew/bin/claude). "
            "Install or link the Claude Code CLI, then retry. "
            "No review was faked."
        )
    base = executor_registry.get("claude-code") or {}
    definition = dict(base)
    definition.update({"name": "egm-goldfish", "binary": binary})
    executor_registry.register(definition)
    return "egm-goldfish"


def _resolve_inside_repo(path_str: str, *, repo_root: Path) -> Path:
    path = Path(path_str)
    if not path.is_absolute():
        path = repo_root / path
    resolved = path.resolve()
    try:
        resolved.relative_to(repo_root)
    except ValueError:
        raise ValueError(f"path must be inside the repo: {path_str}")
    if not resolved.is_file():
        raise ValueError(f"file not found: {path_str}")
    return resolved


def _parse_findings(raw: str) -> list[str]:
    """Split a goldfish report into individual findings (deduped later)."""
    text = (raw or "").strip()
    if not text or text.upper().startswith("NO FINDINGS"):
        return []
    findings: list[str] = []
    current: list[str] = []
    for line in text.splitlines():
        match = _FINDING_RE.match(line)
        if match:
            if current:
                findings.append(" ".join(current).strip())
            current = [match.group(1).strip()]
        elif line.strip() and current:
            current.append(line.strip())
    if current:
        findings.append(" ".join(current).strip())
    if not findings:
        # Unstructured report: keep the whole output as one finding block.
        findings = [text]
    return findings


def _dedupe(findings_with_source: list[tuple[int, str]]) -> list[dict[str, Any]]:
    """Merge identical findings across reviewers, keeping reviewer numbers."""
    merged: dict[str, dict[str, Any]] = {}
    for reviewer_idx, finding in findings_with_source:
        key = re.sub(r"\s+", " ", finding).strip().lower()
        if key in merged:
            if reviewer_idx not in merged[key]["reviewers"]:
                merged[key]["reviewers"].append(reviewer_idx)
        else:
            merged[key] = {"text": finding, "reviewers": [reviewer_idx]}
    return list(merged.values())


def run_egm_review(
    spec_path: str,
    source_paths: Sequence[str],
    *,
    reviewers: int = 3,
    cwd: str | Path | None = None,
    db_path: Path = DEFAULT_LEDGER_DB,
    timeout: int = 300,
) -> dict[str, Any]:
    """Run N fresh-subprocess goldfish reviewers over one spec + its sources.

    Returns:
      {
        "status": "review_complete",
        "lock_id": "egm-<hex>",
        "reviewers_run": int,
        "reviewers_failed": [{"reviewer": int, "error": str}],
        "findings": [{"text": str, "reviewers": [int]}],
        "verdict": {"result": "needs_revision" | "clear", "finding_count": int},
        "history": [{"reviewer": int, "report_path": str, "findings": [str]}],
      }
    """
    if reviewers < 1 or reviewers > 10:
        raise ValueError("reviewers must be between 1 and 10")
    repo_root = Path(cwd).resolve() if cwd else REPO_ROOT
    try:
        repo_root.relative_to(REPO_ROOT)
    except ValueError:
        raise ValueError("cwd must be inside the agent-sandbox repo")

    spec = _resolve_inside_repo(spec_path, repo_root=repo_root)
    sources = [_resolve_inside_repo(p, repo_root=repo_root) for p in source_paths]
    all_paths = [spec, *sources]

    lock_id = f"egm-{uuid.uuid4().hex[:12]}"
    if not EGM_CLAUDE_ENABLED:
        return {
            "status": "disabled",
            "reason": "claude_disabled: user is not using Claude (2026-12-04); goldfish executor disabled, no claude /login needed",
            "lock_id": lock_id,
            "reviewers_run": 0,
            "reviewers_failed": [],
            "findings": [],
            "verdict": {"result": "disabled", "finding_count": 0},
            "history": [],
        }
    normalized = _normalize_paths([str(p) for p in all_paths], base_dir=repo_root)
    lock_baseline(
        lock_id,
        normalized,
        {"reviewers": reviewers, "spec": str(spec.relative_to(repo_root))},
        db_path=db_path,
        base_dir=repo_root,
    )

    executor_name = _ensure_goldfish_executor()

    file_list = "\n".join(f"- {p}" for p in all_paths)
    prompt = GOLDFISH_PROMPT_TEMPLATE.format(file_list=file_list)

    report_dir = repo_root / ".egm" / "reviews" / lock_id
    report_dir.mkdir(parents=True, exist_ok=True)

    history: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    pooled: list[tuple[int, str]] = []

    for idx in range(1, reviewers + 1):
        report_path = report_dir / f"goldfish-{idx}.md"
        try:
            # Fresh OS subprocess per reviewer. The prompt carries ONLY
            # the file list + instruction -- no history crosses over.
            raw = executor_registry.run(executor_name, prompt, timeout=timeout)
        except Exception as exc:  # noqa: BLE001 - record, don't fake
            failed.append({"reviewer": idx, "error": str(exc)})
            report_path.write_text(f"GOLDFISH {idx} FAILED: {exc}\n", encoding="utf-8")
            history.append({"reviewer": idx, "report_path": str(report_path), "findings": []})
            continue
        report_path.write_text(raw or "", encoding="utf-8")
        findings = _parse_findings(raw or "")
        pooled.extend((idx, f) for f in findings)
        history.append({"reviewer": idx, "report_path": str(report_path), "findings": findings})

    merged = _dedupe(pooled)
    return {
        "status": "review_complete",
        "lock_id": lock_id,
        "reviewers_run": reviewers - len(failed),
        "reviewers_failed": failed,
        "findings": merged,
        "verdict": {
            "result": "needs_revision" if merged else "clear",
            "finding_count": len(merged),
        },
        "history": history,
    }
