"""Phase 5: Blind triangulation gate across N implementers and hidden oracle."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from triangulate.agents.implementer import (
    ImplementationError,
    SolutionPatch,
    apply_patch_to_workdir,
    generate_implementation,
)
from triangulate.agents.sandbox import RoleSandbox
from triangulate.agents.spec_writer import SpecLintError, amend_spec
from triangulate.agents.test_writer import TestAuditError, repair_tests
from triangulate.config import TriangulateConfig
from triangulate.llm.cache import LLMMessage
from triangulate.llm.client import LLMClient, LLMProviderError
from triangulate.llm.json_utils import parse_llm_json
from triangulate.logging_utils import get_logger
from triangulate.repo.pin import parse_pytest_json_report
from triangulate.repo.runner import RunnerFn, run_command, safe_rmtree
from triangulate.schemas import (
    AgreementMatrix,
    Candidate,
    FailureCase,
    GateResult,
    GateStatus,
    SolutionRunOutcome,
    Spec,
)

if TYPE_CHECKING:
    from triangulate.ledger import RunLedger

logger = get_logger(__name__)


class TriangulationError(RuntimeError):
    """Raised when blind triangulation cannot establish agreement."""


def _evaluate_solution(
    role: str,
    patch: SolutionPatch,
    base_repo_dir: Path,
    test_file_path: Path,
    exec_root: Path,
    *,
    python_exe: str,
    run_pass_to_pass: bool,
    runner: RunnerFn,
) -> SolutionRunOutcome:
    workdir = (exec_root / role).resolve()
    try:
        workdir = apply_patch_to_workdir(base_repo_dir, workdir, patch.patch_diff, runner=runner)
    except Exception as exc:
        return SolutionRunOutcome(
            role=role,
            patch_applied=False,
            fail_to_pass_passed=0,
            fail_to_pass_total=0,
            pass_to_pass_passed=False,
            passed_all=False,
            failing_tests=["patch_apply"],
            stdout_excerpt=str(exc)[:400],
        )

    staged_test = (workdir / "_triangulate_fail_to_pass_test.py").resolve()
    staged_test.write_text(test_file_path.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
    report_file = (exec_root / f"{role}_f2p_report.json").resolve()

    env = {"PYTHONPATH": str((workdir / "src").resolve())} if (workdir / "src").is_dir() else {"PYTHONPATH": str(workdir.resolve())}
    f2p_res = runner(
        [
            python_exe,
            "-m",
            "pytest",
            str(staged_test),
            "-W",
            "ignore::pytest.PytestUnknownMarkWarning",
            "--json-report",
            f"--json-report-file={report_file}",
            "-q",
        ],
        cwd=workdir,
        env=env,
        timeout_sec=120.0,
        check=False,
    )
    parsed = parse_pytest_json_report(report_file)
    f2p_total = parsed.passed + parsed.failed + parsed.errors

    failing_names: list[str] = []
    if parsed.failed > 0 or parsed.errors > 0:
        failing_names.append(f"f2p_failed={parsed.failed},errors={parsed.errors}")

    p2p_ok = True
    if run_pass_to_pass and parsed.failed == 0 and parsed.errors == 0:
        p2p_report = (exec_root / f"{role}_p2p_report.json").resolve()
        runner(
            [
                python_exe,
                "-m",
                "pytest",
                "tests",
                "--json-report",
                f"--json-report-file={p2p_report}",
                "-q",
            ],
            cwd=workdir,
            env=env,
            timeout_sec=240.0,
            check=False,
        )
        p2p_parsed = parse_pytest_json_report(p2p_report)
        p2p_ok = p2p_parsed.failed == 0 and p2p_parsed.errors == 0 and p2p_parsed.exitcode == 0
        if not p2p_ok:
            failing_names.append(f"p2p_failed={p2p_parsed.failed},errors={p2p_parsed.errors}")

    passed_all = (
        parsed.failed == 0
        and parsed.errors == 0
        and parsed.passed > 0
        and parsed.exitcode == 0
        and p2p_ok
    )
    return SolutionRunOutcome(
        role=role,
        patch_applied=True,
        fail_to_pass_passed=parsed.passed,
        fail_to_pass_total=f2p_total,
        pass_to_pass_passed=p2p_ok,
        passed_all=passed_all,
        failing_tests=failing_names,
        stdout_excerpt=(f2p_res.stdout + "\n" + f2p_res.stderr).strip()[:600],
    )


def _classify_disagreement(
    llm: LLMClient,
    spec: Spec,
    outcomes: list[SolutionRunOutcome],
) -> tuple[Literal["spec_ambiguous", "test_over_strict", "solution_wrong"], str]:
    system_msg = LLMMessage(
        role="system",
        content=(
            "You classify disagreements in blind triangulation.\n"
            "Categories:\n"
            "- spec_ambiguous: multiple valid interpretations exist due to underspecified instruction.md\n"
            "- test_over_strict: tests assert behaviour beyond what instruction.md requires\n"
            "- solution_wrong: one or more implementations clearly violated explicit clauses\n"
            'Return JSON ONLY: {"classification": "spec_ambiguous"|"test_over_strict"|"solution_wrong", "reason": str}.'
        ),
    )
    summary_lines = [
        f"- {o.role}: passed_all={o.passed_all}, f2p={o.fail_to_pass_passed}/{o.fail_to_pass_total}, "
        f"p2p={o.pass_to_pass_passed}, excerpt={o.stdout_excerpt[:250]}"
        for o in outcomes
    ]
    user_msg = LLMMessage(
        role="user",
        content=(
            f"Spec:\n{spec.instruction_markdown}\n\n"
            "Execution outcomes:\n" + "\n".join(summary_lines)
        ),
    )
    resp = llm.complete("classifier", [system_msg, user_msg], response_format="json")
    payload: Any = parse_llm_json(resp.content)
    cls_val = str(payload.get("classification", "spec_ambiguous")) if isinstance(payload, dict) else "spec_ambiguous"
    if cls_val not in ("spec_ambiguous", "test_over_strict", "solution_wrong"):
        cls_val = "spec_ambiguous"
    reason = str(payload.get("reason", "")) if isinstance(payload, dict) else ""
    return cls_val, reason  # type: ignore[return-value]


def run_triangulation(
    candidate: Candidate,
    spec: Spec,
    test_file_path: Path,
    oracle_patch: SolutionPatch,
    impl_patches: list[SolutionPatch],
    sandboxes: dict[str, RoleSandbox],
    base_repo_dir: Path,
    config: TriangulateConfig,
    llm: LLMClient,
    *,
    python_exe: str | None = None,
    run_pass_to_pass: bool = True,
    run_id: str | None = None,
    ledger: RunLedger | None = None,
    internal_symbols: set[str] | None = None,
    runner: RunnerFn = run_command,
) -> tuple[GateResult, AgreementMatrix, Spec, Path, SolutionPatch, list[SolutionPatch]]:
    """Run all tests against oracle + N implementers, amending up to max_spec_amend_rounds."""
    py_bin = python_exe or sys.executable
    max_rounds = config.thresholds.max_spec_amend_rounds
    evidence_dir = config.paths.evidence_dir / candidate.candidate_id
    evidence_dir.mkdir(parents=True, exist_ok=True)

    current_spec = spec
    current_test_path = test_file_path
    current_oracle = oracle_patch
    current_impls = list(impl_patches)

    abort_reason: str | None = None
    last_matrix: AgreementMatrix | None = None
    for round_num in range(1, max_rounds + 2):
        exec_root = config.paths.workspace_dir / "triangulate_exec" / candidate.candidate_id / f"r{round_num}"
        safe_rmtree(exec_root)
        exec_root.mkdir(parents=True, exist_ok=True)

        all_pairs: list[tuple[str, SolutionPatch]] = [
            ("oracle", current_oracle),
            *[(p.role, p) for p in current_impls],
        ]
        outcomes = [
            _evaluate_solution(
                role,
                patch,
                base_repo_dir,
                current_test_path,
                exec_root,
                python_exe=py_bin,
                run_pass_to_pass=run_pass_to_pass,
                runner=runner,
            )
            for role, patch in all_pairs
        ]

        impl_outcomes = [o for o in outcomes if o.role != "oracle"]
        impl_pass_count = sum(1 for o in impl_outcomes if o.passed_all)
        agree_str = f"{impl_pass_count}/{len(impl_outcomes)}"
        full_agree = all(o.passed_all for o in outcomes)

        if full_agree:
            matrix = AgreementMatrix(
                candidate_id=candidate.candidate_id,
                round_num=round_num,
                solutions=outcomes,
                full_agreement=True,
                implementers_agree=agree_str,
                classification="agreed",
                classification_reason="All solutions and oracle agree.",
            )
            (evidence_dir / "agreement_matrix.json").write_text(
                matrix.model_dump_json(indent=2), encoding="utf-8"
            )
            gate_res = GateResult(
                gate_name="triangulate",
                candidate_id=candidate.candidate_id,
                status=GateStatus.PASS,
                score=1.0,
                reason=f"Triangulation passed on round {round_num} ({agree_str} implementers + oracle).",
                details={"round": round_num, "agree": agree_str},
            )
            if ledger is not None and run_id is not None:
                ledger.record_gate_result(run_id, gate_res)
                ledger.upsert_candidate(run_id, candidate, status="triangulated")
            return gate_res, matrix, current_spec, current_test_path, current_oracle, current_impls

        try:
            classification, cls_reason = _classify_disagreement(llm, current_spec, outcomes)
        except (LLMProviderError, ValueError) as exc:
            logger.warning(
                "triangulation_classifier_error",
                candidate_id=candidate.candidate_id,
                round_num=round_num,
                error=str(exc),
            )
            classification = "spec_ambiguous"
            cls_reason = f"Classifier fallback due to error: {exc}"
        matrix = AgreementMatrix(
            candidate_id=candidate.candidate_id,
            round_num=round_num,
            solutions=outcomes,
            full_agreement=False,
            implementers_agree=agree_str,
            classification=classification,
            classification_reason=cls_reason,
        )
        last_matrix = matrix
        (evidence_dir / f"agreement_matrix_r{round_num}.json").write_text(
            matrix.model_dump_json(indent=2), encoding="utf-8"
        )

        if round_num > max_rounds:
            break

        feedback = f"Classification: {classification}. {cls_reason}\n" + "\n".join(
            f"{o.role}: {o.failing_tests} | {o.stdout_excerpt[:200]}"
            for o in outcomes
            if not o.passed_all
        )
        try:
            if classification == "spec_ambiguous":
                current_spec = amend_spec(
                    llm, current_spec, candidate, feedback, internal_symbols=internal_symbols
                )
                for sbox in sandboxes.values():
                    if sbox.role != "cheater":
                        sbox.write_text("instruction.md", current_spec.instruction_markdown)
                current_test_path, _ = repair_tests(
                    llm, current_spec, sandboxes["test_writer"], feedback
                )
                current_oracle = generate_implementation(
                    llm,
                    "oracle",
                    current_spec,
                    sandboxes["oracle"],
                    feedback=feedback,
                    runner=runner,
                )
                current_impls = [
                    generate_implementation(
                        llm,
                        p.role,
                        current_spec,
                        sandboxes[p.role],
                        feedback=feedback,
                        runner=runner,
                    )
                    for p in current_impls
                ]
            elif classification == "test_over_strict":
                current_test_path, _ = repair_tests(
                    llm, current_spec, sandboxes["test_writer"], feedback
                )
            else:
                # solution_wrong: regenerate failing solutions only
                failing_roles = {o.role for o in outcomes if not o.passed_all}
                if "oracle" in failing_roles:
                    current_oracle = generate_implementation(
                        llm,
                        "oracle",
                        current_spec,
                        sandboxes["oracle"],
                        feedback=feedback,
                        runner=runner,
                    )
                current_impls = [
                    generate_implementation(
                        llm,
                        p.role,
                        current_spec,
                        sandboxes[p.role],
                        feedback=feedback,
                        runner=runner,
                    )
                    if p.role in failing_roles
                    else p
                    for p in current_impls
                ]
        except (
            SpecLintError,
            TestAuditError,
            ImplementationError,
            LLMProviderError,
            ValueError,
        ) as exc:
            logger.warning(
                "triangulation_amendment_failed",
                candidate_id=candidate.candidate_id,
                round_num=round_num,
                error=str(exc),
            )
            abort_reason = f"Triangulation aborted during round {round_num} amendment: {exc}"
            break

    assert last_matrix is not None
    (evidence_dir / "agreement_matrix.json").write_text(
        last_matrix.model_dump_json(indent=2), encoding="utf-8"
    )
    reason = abort_reason or (
        f"Triangulation failed after {max_rounds} amendment round(s): "
        f"{last_matrix.classification} ({last_matrix.classification_reason})"
    )
    fail_res = GateResult(
        gate_name="triangulate",
        candidate_id=candidate.candidate_id,
        status=GateStatus.FAIL,
        score=0.0,
        reason=reason,
        details={"agree": last_matrix.implementers_agree},
    )
    if ledger is not None and run_id is not None:
        ledger.record_gate_result(run_id, fail_res)
        ledger.upsert_candidate(run_id, candidate, status="dropped_triangulate")
        ledger.record_failure_case(
            run_id,
            FailureCase(
                candidate_id=candidate.candidate_id,
                stage="triangulate",
                reason=fail_res.reason,
                details=fail_res.details,
            ),
        )
    return fail_res, last_matrix, current_spec, current_test_path, current_oracle, current_impls
