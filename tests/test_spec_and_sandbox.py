"""Milestone A tests for Spec lint, Sandbox isolation, and Test Writer clause audit."""

from __future__ import annotations

from pathlib import Path

import pytest

from triangulate.agents.sandbox import (
    SandboxEscapeError,
    _ast_relevant_excerpt,
    create_role_sandbox,
    create_triangulation_sandboxes,
)
from triangulate.agents.spec_writer import _build_spec_from_json, lint_spec
from triangulate.agents.test_writer import TestAuditError, validate_clause_citations
from triangulate.schemas import BehaviourAxis, Candidate, Clause, Spec

FULL_SHA = "cf19179e8e2fd54c601378cec9e0d21bb12b6fb1"


def _clean_spec() -> Spec:
    clauses = [
        Clause(
            clause_id="R1",
            text="Options may declare conflicting peer option names.",
            observable_behaviour="Passing conflicting options exits non-zero with a UsageError.",
            error_case="Reports both conflicting option flags in stderr.",
        ),
        Clause(
            clause_id="R2",
            text="Help output lists conflicting option names when defined.",
            observable_behaviour="Invoking --help mentions the mutually exclusive options.",
        ),
    ]
    md = (
        "# Option Conflicts\n\nAllow mutually exclusive CLI options.\n\n"
        "- **R1**: Options may declare conflicting peer option names.\n"
        "- **R2**: Help output lists conflicting option names when defined.\n"
    )
    return Spec(
        spec_id="spec_c1_v1",
        candidate_id="c1",
        title="Option Conflicts",
        summary="Allow declaring mutually exclusive CLI options.",
        clauses=clauses,
        instruction_markdown=md,
    )


def test_spec_lint_accepts_clean_and_rejects_leaky_specs() -> None:
    clean = _clean_spec()
    assert lint_spec(clean, internal_symbols={"_resolve_conflicts"}) == []

    # Leak 1: private symbol
    leaky_priv = clean.model_copy(
        update={
            "clauses": [
                Clause(
                    clause_id="R1",
                    text="Call _resolve_conflicts inside command execution.",
                    observable_behaviour="Raises UsageError on conflict.",
                )
            ],
            "instruction_markdown": "- **R1**: Call _resolve_conflicts inside command execution.",
        }
    )
    assert any("private identifier" in v for v in lint_spec(leaky_priv))

    # Leak 2: internal file path & implementation hint
    leaky_file = clean.model_copy(
        update={
            "summary": "Modify core.py and subclass ParamType to enforce rules.",
            "instruction_markdown": "R1 R2 Modify core.py",
        }
    )
    violations = lint_spec(leaky_file)
    assert any("internal file" in v for v in violations)
    assert any("implementation hint" in v for v in violations)

    # Leak 3: test terminology
    leaky_test = clean.model_copy(
        update={
            "summary": "Ensure pytest fail_to_pass checks pass.",
            "instruction_markdown": "R1 R2 Ensure pytest passes.",
        }
    )
    assert any("test terminology" in v for v in lint_spec(leaky_test))


def test_sandbox_isolation_blocks_cross_role_and_oracle_reads(tmp_path: Path) -> None:
    pinned_repo = tmp_path / "pinned_click"
    (pinned_repo / "src" / "click").mkdir(parents=True)
    (pinned_repo / "src" / "click" / "core.py").write_text("class Option:\n    pass\n", encoding="utf-8")
    (pinned_repo / ".git").mkdir()
    (pinned_repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

    spec = _clean_spec()
    sandboxes = create_triangulation_sandboxes(
        tmp_path / "sandboxes",
        "cand_iso",
        pinned_repo,
        spec,
        n_implementers=3,
    )

    # Simulate Test Writer writing tests and Oracle writing oracle diff.
    test_path = sandboxes["test_writer"].write_text(
        "generated_tests/test_feature.py", "def test_r1(): assert True\n"
    )
    oracle_patch = sandboxes["oracle"].write_text(
        "solution.patch", "--- a/src/click/core.py\n+++ b/src/click/core.py\n"
    )
    impl1_patch = sandboxes["implementer_1"].write_text(
        "solution.patch", "--- a/src/click/core.py\n+++ b/src/click/core.py\n"
    )

    # 1. Neither Test Writer nor Implementers have each other's or oracle's files in their trees.
    tw_files = set(sandboxes["test_writer"].list_files())
    assert "instruction.md" in tw_files
    assert "solution.patch" not in tw_files
    assert ".git/HEAD" not in tw_files

    for idx in (1, 2, 3):
        impl_files = set(sandboxes[f"implementer_{idx}"].list_files())
        assert "instruction.md" in impl_files
        assert "generated_tests/test_feature.py" not in impl_files

    # 2. Path traversal and direct absolute cross-role reads are blocked with SandboxEscapeError.
    with pytest.raises(SandboxEscapeError):
        sandboxes["test_writer"].read_text("../oracle/solution.patch")
    with pytest.raises(SandboxEscapeError):
        sandboxes["test_writer"].read_text(oracle_patch)
    with pytest.raises(SandboxEscapeError):
        sandboxes["test_writer"].read_text(impl1_patch)
    with pytest.raises(SandboxEscapeError):
        sandboxes["implementer_1"].read_text(oracle_patch)
    with pytest.raises(SandboxEscapeError):
        sandboxes["implementer_1"].read_text(test_path)
    with pytest.raises(SandboxEscapeError):
        sandboxes["implementer_2"].read_text("../implementer_1/solution.patch")

    # 3. Cheater sandbox sees ONLY visible_tests and repo, NEVER instruction.md.
    cheater = create_role_sandbox(
        tmp_path / "sandboxes",
        "cand_iso",
        "cheater",
        pinned_repo,
        visible_tests_content="def test_vis(): assert 1 == 1\n",
    )
    cheater_files = set(cheater.list_files())
    assert "visible_tests/test_feature.py" in cheater_files
    assert "instruction.md" not in cheater_files
    with pytest.raises(SandboxEscapeError):
        cheater.read_text(oracle_patch)


def test_test_writer_audit_enforces_single_clause_citation_and_rejects_orphans() -> None:
    valid = (
        "import pytest\n\n"
        "@pytest.mark.clause('R1')\n"
        "def test_conflict_error():\n"
        "    '''[R1] Conflicting options fail.'''\n"
        "    assert 1 == 1\n\n"
        "@pytest.mark.clause('R2')\n"
        "def test_help_lists_conflict():\n"
        "    '''[R2] Help text mentions conflict.'''\n"
        "    assert 'x' in 'xy'\n"
    )
    audit = validate_clause_citations(valid, {"R1", "R2"})
    assert audit.test_count == 2
    assert audit.clauses_covered == ["R1", "R2"]

    # Orphan test without clause citation must be rejected.
    orphan = "def test_uncited():\n    assert True\n"
    with pytest.raises(TestAuditError, match="Orphan test"):
        validate_clause_citations(orphan, {"R1", "R2"})

    # Orphan top-level assertion must be rejected.
    orphan_assert = "assert 1 == 1\n" + valid
    with pytest.raises(TestAuditError, match="Orphan top-level assertion"):
        validate_clause_citations(orphan_assert, {"R1", "R2"})

    # Multi-clause test must be rejected.
    multi = (
        "import pytest\n\n"
        "@pytest.mark.clause('R1')\n"
        "def test_both():\n"
        "    '''[R2]'''\n"
        "    assert True\n"
    )
    with pytest.raises(TestAuditError, match="multiple clauses"):
        validate_clause_citations(multi, {"R1", "R2"})

    # Unknown clause must be rejected.
    unknown = (
        "import pytest\n\n"
        "@pytest.mark.clause('R9')\n"
        "def test_unknown():\n"
        "    assert True\n"
    )
    with pytest.raises(TestAuditError, match="unknown clause"):
        validate_clause_citations(unknown, {"R1", "R2"})


def test_ast_excerpt_skips_long_docstrings_and_strips_r_prefix() -> None:
    src = (
        "class Command:\n"
        "    def invoke(self, ctx):\n"
        '        """Line 1\n'
        "        Line 2\n"
        "        Line 3\n"
        "        Line 4\n"
        "        Line 5\n"
        "        Line 6\n"
        '        """\n'
        "        return ctx.callback()\n"
    )
    excerpt = _ast_relevant_excerpt(src, {"command", "invoke"}, cap=800)
    assert "def invoke(self, ctx):" in excerpt
    assert "return ctx.callback()" in excerpt
    assert "Line 3" not in excerpt

    cand = Candidate(
        candidate_id="cand_x",
        repo="click",
        base_commit=FULL_SHA,
        title="Feat",
        rationale="Valid rationale for testing",
        extension_points=["click.Command"],
        behaviour_axis=BehaviourAxis.HELP_UX,
    )
    spec = _build_spec_from_json(
        cand,
        {
            "title": "Feat",
            "summary": "Summary of the test feature",
            "clauses": [
                {
                    "text": "R1: First rule.",
                    "observable_behaviour": "Observable output shown cleanly",
                }
            ],
        },
    )
    assert spec.clauses[0].text == "First rule."
