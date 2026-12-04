"""Unit tests for orchestrator/egm_review.py (no subprocess, no network)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest

from orchestrator.egm_review import (
    _dedupe,
    _parse_findings,
    _resolve_inside_repo,
    run_egm_review,
)


def test_parse_findings_numbered_list():
    raw = "1. [spec.md:3] major: 'preferred language' is never defined.\n2. [greet.py:1] minor: hardcoded English.\n"
    out = _parse_findings(raw)
    assert len(out) == 2
    assert "preferred language" in out[0]


def test_parse_findings_no_findings():
    assert _parse_findings("NO FINDINGS") == []
    assert _parse_findings("") == []


def test_dedupe_merges_reviewers():
    merged = _dedupe([(1, "Same issue here."), (2, "same issue here.  "), (1, "Other issue.")])
    assert len(merged) == 2
    assert merged[0]["reviewers"] == [1, 2]


def test_resolve_rejects_outside_repo(tmp_path):
    repo = Path(__file__).parent.parent.resolve()
    with pytest.raises(ValueError):
        _resolve_inside_repo("/etc/passwd", repo_root=repo)


def test_reviewers_clamped():
    with pytest.raises(ValueError):
        run_egm_review("tests/egm_smoke_spec.md", [], reviewers=0)
    with pytest.raises(ValueError):
        run_egm_review("tests/egm_smoke_spec.md", [], reviewers=11)


def test_missing_spec_rejected():
    with pytest.raises(ValueError):
        run_egm_review("tests/does-not-exist.md", [], reviewers=1)

def test_review_disabled_when_claude_not_in_use():
    # 2026-12-04: user is not using Claude; goldfish must not spawn claude.
    result = run_egm_review("tests/egm_smoke_spec.md", ["tests/egm_smoke_greet.py"], reviewers=1)
    assert result["status"] == "disabled"
    assert result["reviewers_run"] == 0
    assert result["findings"] == []
