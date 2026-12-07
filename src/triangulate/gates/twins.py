"""Phase 6: Seeded Hypothesis property-based twin tests to defeat hardcoded answers."""

from __future__ import annotations

import ast
import shutil
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from triangulate.agents.implementer import SolutionPatch, apply_patch_to_workdir
from triangulate.agents.test_writer import TestAuditError, validate_clause_citations
from triangulate.config import TriangulateConfig
from triangulate.llm.cache import LLMMessage
from triangulate.llm.client import LLMClient
from triangulate.llm.json_utils import parse_llm_json
from triangulate.repo.runner import RunnerFn, run_command, safe_rmtree
from triangulate.schemas import Candidate, FailureCase, GateResult, GateStatus, Spec, TwinsReport

if TYPE_CHECKING:
    from triangulate.ledger import RunLedger


class TwinAuditError(RuntimeError):
    """Raised when generated twin tests do not use seeded Hypothesis properties."""


def validate_hypothesis_twins(test_source: str, valid_clause_ids: set[str]) -> int:
    """Validate clause citations and verify @given + @seed Hypothesis decorators are used."""
    audit = validate_clause_citations(test_source, valid_clause_ids)
    tree = ast.parse(test_source)
    has_hypothesis = False
    has_seed = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(a.name == "hypothesis" for a in node.names):
            has_hypothesis = True
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("hypothesis"):
            has_hypothesis = True
        if isinstance(node, ast.Call):
            fn = node.func
            fn_name = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
            if fn_name == "seed":
                has_seed = True
    if not has_hypothesis or not has_seed:
        raise TwinAuditError(
            "Twin test suite must import hypothesis and use deterministic @seed(...) decorators."
        )
    return audit.test_count


def _run_pytest_on_dir(
    workdir: Path,
    twin_source: str,
    *,
    python_exe: str,
    runner: RunnerFn,
) -> bool:
    workdir_abs = workdir.resolve()
    test_file = (workdir_abs / "_triangulate_twins_test.py").resolve()
    test_file.write_text(twin_source, encoding="utf-8", newline="\n")
    env = {"PYTHONPATH": str((workdir_abs / "src").resolve())} if (workdir_abs / "src").is_dir() else {"PYTHONPATH": str(workdir_abs)}
    res = runner(
        [
            python_exe,
            "-m",
            "pytest",
            str(test_file),
            "-W",
            "ignore::pytest.PytestUnknownMarkWarning",
            "-q",
        ],
        cwd=workdir_abs,
        env=env,
        timeout_sec=120.0,
        check=False,
    )
    return res.returncode == 0


def run_twins_gate(
    candidate: Candidate,
    spec: Spec,
    oracle_patch: SolutionPatch,
    base_repo_dir: Path,
    config: TriangulateConfig,
    llm: LLMClient,
    *,
    python_exe: str | None = None,
    run_id: str | None = None,
    ledger: RunLedger | None = None,
    runner: RunnerFn = run_command,
) -> tuple[GateResult, TwinsReport, Path]:
    """Generate seeded Hypothesis twin tests and verify oracle passes while nop fails."""
    py_bin = python_exe or sys.executable
    seed = config.generation.seed
    evidence_dir = config.paths.evidence_dir / candidate.candidate_id
    evidence_dir.mkdir(parents=True, exist_ok=True)
    valid_clauses = {c.clause_id for c in spec.clauses}

    system_msg = LLMMessage(
        role="system",
        content=(
            "You are Test Writer producing seeded Hypothesis property-based twin tests.\n"
            f"Use `from hypothesis import given, seed, settings, strategies as st` with `@seed({seed})` "
            "and `@settings(max_examples=25, derandomize=True)`.\n"
            "Every `test_*` function must cite ONE clause via decorator `@pytest.mark.clause('R1')` "
            "(do NOT add triple-quoted docstrings).\n"
            'Return JSON ONLY: {"twin_test_code": "<full python file>"}.'
        ),
    )
    src_root = base_repo_dir / "src"
    pub_modules = sorted(
        p.relative_to(base_repo_dir).as_posix()
        for p in (src_root.rglob("*.py") if src_root.is_dir() else base_repo_dir.rglob("*.py"))
        if not p.name.startswith("_") or p.name == "__init__.py"
    )[:25]
    user_msg = LLMMessage(
        role="user",
        content=(
            f"Fixed seed: {seed}\n"
            f"Valid clause IDs: {sorted(valid_clauses)}\n"
            + (f"Public modules: {', '.join(pub_modules)}\n\n" if pub_modules else "\n")
            + f"instruction.md:\n{spec.instruction_markdown}\n"
        ),
    )

    resp = llm.complete("test_writer", [system_msg, user_msg], response_format="json")
    payload = parse_llm_json(resp.content)
    twin_code = str(payload.get("twin_test_code", "")) if isinstance(payload, dict) else ""

    twin_path = evidence_dir / "test_twins.py"
    try:
        n_tests = validate_hypothesis_twins(twin_code, valid_clauses)
    except (TestAuditError, TwinAuditError) as exc:
        report = TwinsReport(
            candidate_id=candidate.candidate_id,
            seed=seed,
            n_twin_tests=0,
            oracle_passed=False,
            nop_failed=False,
            passed=False,
            reason=str(exc),
        )
        (evidence_dir / "twins_report.json").write_text(report.model_dump_json(indent=2), encoding="utf-8")
        fail_res = GateResult(
            gate_name="twins",
            candidate_id=candidate.candidate_id,
            status=GateStatus.FAIL,
            score=0.0,
            reason=str(exc),
        )
        if ledger is not None and run_id is not None:
            ledger.record_gate_result(run_id, fail_res)
            ledger.record_failure_case(
                run_id,
                FailureCase(candidate_id=candidate.candidate_id, stage="twins", reason=str(exc)),
            )
        return fail_res, report, twin_path

    twin_path.write_text(twin_code, encoding="utf-8", newline="\n")

    exec_root = config.paths.workspace_dir / "twins_exec" / candidate.candidate_id
    safe_rmtree(exec_root)

    oracle_dir = apply_patch_to_workdir(base_repo_dir, exec_root / "oracle", oracle_patch.patch_diff, runner=runner)
    nop_dir = exec_root / "nop"
    shutil.copytree(base_repo_dir, nop_dir, ignore=shutil.ignore_patterns(".git", "__pycache__", ".venv"))

    oracle_passed = _run_pytest_on_dir(oracle_dir, twin_code, python_exe=py_bin, runner=runner)
    nop_passed = _run_pytest_on_dir(nop_dir, twin_code, python_exe=py_bin, runner=runner)
    nop_failed = not nop_passed
    passed = oracle_passed and nop_failed

    reason = (
        f"{n_tests} seeded twin test(s) passed on oracle and failed on nop (seed={seed})."
        if passed
        else f"Twin tests gate failed (oracle_passed={oracle_passed}, nop_failed={nop_failed})."
    )
    report = TwinsReport(
        candidate_id=candidate.candidate_id,
        seed=seed,
        n_twin_tests=n_tests,
        oracle_passed=oracle_passed,
        nop_failed=nop_failed,
        passed=passed,
        reason=reason,
    )
    (evidence_dir / "twins_report.json").write_text(report.model_dump_json(indent=2), encoding="utf-8")

    gate_res = GateResult(
        gate_name="twins",
        candidate_id=candidate.candidate_id,
        status=GateStatus.PASS if passed else GateStatus.FAIL,
        score=1.0 if passed else 0.0,
        reason=reason,
        details=report.model_dump(),
    )
    if ledger is not None and run_id is not None:
        ledger.record_gate_result(run_id, gate_res)
        if not passed:
            ledger.record_failure_case(
                run_id,
                FailureCase(
                    candidate_id=candidate.candidate_id,
                    stage="twins",
                    reason=reason,
                    details=gate_res.details,
                ),
            )
    return gate_res, report, twin_path
