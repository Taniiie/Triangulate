"""Phase 6: Custom AST mutation gate restricted to the oracle diff."""

from __future__ import annotations

import ast
import contextlib
import copy
import random
import re
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel

from triangulate.agents.implementer import SolutionPatch, apply_patch_to_workdir
from triangulate.agents.sandbox import RoleSandbox
from triangulate.agents.test_writer import TestAuditError, repair_tests
from triangulate.config import TriangulateConfig
from triangulate.llm.client import LLMClient, LLMProviderError
from triangulate.logging_utils import get_logger
from triangulate.repo.runner import RunnerFn, run_command, safe_rmtree
from triangulate.schemas import Candidate, FailureCase, GateResult, GateStatus, MutationReport, Spec

if TYPE_CHECKING:
    from triangulate.ledger import RunLedger

logger = get_logger(__name__)

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


class MutantCandidate(BaseModel):
    """Single AST mutation targeting a line modified in the oracle diff."""

    mutant_id: str
    file_path: str
    line_no: int
    description: str
    mutated_source: str


def extract_diff_changed_lines(patch_diff: str) -> dict[str, set[int]]:
    """Parse unified git diff and return mapping {rel_path: set_of_added_or_modified_lines}."""
    changed: dict[str, set[int]] = {}
    current_file: str | None = None
    cur_line = 0
    in_hunk = False

    for raw in patch_diff.splitlines():
        if raw.startswith("+++ "):
            target = raw[4:].strip()
            if target == "/dev/null":
                current_file = None
            else:
                current_file = target.removeprefix("b/")
                changed.setdefault(current_file, set())
            in_hunk = False
        elif raw.startswith("@@ ") and current_file is not None:
            m = _HUNK_RE.match(raw)
            if m:
                cur_line = int(m.group(1))
                in_hunk = True
        elif in_hunk and current_file is not None:
            if raw.startswith("+") and not raw.startswith("+++"):
                changed[current_file].add(cur_line)
                cur_line += 1
            elif raw.startswith("-") and not raw.startswith("---"):
                continue
            else:
                cur_line += 1
    return {k: v for k, v in changed.items() if v and k.endswith(".py")}


def _mutate_ast_at_lines(
    source_text: str,
    file_path: str,
    target_lines: set[int],
) -> list[MutantCandidate]:
    """Generate targeted AST mutations exclusively on target_lines."""
    tree = ast.parse(source_text)
    mutants: list[MutantCandidate] = []
    counter = 0

    def _emit(node_path_desc: str, lineno: int, mutated_tree: ast.Module) -> None:
        nonlocal counter
        counter += 1
        ast.fix_missing_locations(mutated_tree)
        mutants.append(
            MutantCandidate(
                mutant_id=f"mut_{counter:03d}",
                file_path=file_path,
                line_no=lineno,
                description=node_path_desc,
                mutated_source=ast.unparse(mutated_tree) + "\n",
            )
        )

    # Walk with index paths so each mutant clones the AST cleanly without mutating siblings.
    binop_swaps: dict[type[ast.operator], type[ast.operator]] = {
        ast.Add: ast.Sub,
        ast.Sub: ast.Add,
        ast.Mult: ast.FloorDiv,
        ast.Div: ast.Mult,
        ast.FloorDiv: ast.Mult,
    }
    cmp_swaps: dict[type[ast.cmpop], type[ast.cmpop]] = {
        ast.Eq: ast.NotEq,
        ast.NotEq: ast.Eq,
        ast.Lt: ast.LtE,
        ast.LtE: ast.Lt,
        ast.Gt: ast.GtE,
        ast.GtE: ast.Gt,
        ast.In: ast.NotIn,
        ast.NotIn: ast.In,
        ast.Is: ast.IsNot,
        ast.IsNot: ast.Is,
    }

    class _TargetCollector(ast.NodeVisitor):
        def __init__(self) -> None:
            self.hits: list[tuple[str, int, str]] = []

        def visit_BinOp(self, node: ast.BinOp) -> None:
            if node.lineno in target_lines and type(node.op) in binop_swaps:
                self.hits.append(("binop", node.lineno, type(node.op).__name__))
            self.generic_visit(node)

        def visit_Compare(self, node: ast.Compare) -> None:
            if node.lineno in target_lines:
                for op in node.ops:
                    if type(op) in cmp_swaps:
                        self.hits.append(("cmp", node.lineno, type(op).__name__))
                        break
            self.generic_visit(node)

        def visit_BoolOp(self, node: ast.BoolOp) -> None:
            if node.lineno in target_lines:
                self.hits.append(("boolop", node.lineno, type(node.op).__name__))
            self.generic_visit(node)

        def visit_If(self, node: ast.If) -> None:
            if node.lineno in target_lines:
                self.hits.append(("if_neg", node.lineno, "negate condition"))
            self.generic_visit(node)

        def visit_Return(self, node: ast.Return) -> None:
            if node.lineno in target_lines and node.value is not None:
                self.hits.append(("return", node.lineno, "mutate return"))
            self.generic_visit(node)

        def visit_Constant(self, node: ast.Constant) -> None:
            if node.lineno in target_lines and isinstance(node.value, int) and not isinstance(node.value, bool):
                self.hits.append(("int_const", node.lineno, f"boundary {node.value}"))
            self.generic_visit(node)

    collector = _TargetCollector()
    collector.visit(tree)

    for ordinal, (kind, lineno, label) in enumerate(collector.hits):
        cloned = copy.deepcopy(tree)
        seen_idx = -1

        class _SingleMutator(ast.NodeTransformer):
            def __init__(self, target_ordinal: int, target_kind: str) -> None:
                self.target_ordinal = target_ordinal
                self.target_kind = target_kind

            def _match(self, kind_name: str, node_lineno: int) -> bool:
                nonlocal seen_idx
                if node_lineno not in target_lines:
                    return False
                seen_idx += 1
                return seen_idx == self.target_ordinal and kind_name == self.target_kind

            def visit_BinOp(self, node: ast.BinOp) -> ast.AST:
                if type(node.op) in binop_swaps and self._match("binop", node.lineno):
                    node.op = binop_swaps[type(node.op)]()
                self.generic_visit(node)
                return node

            def visit_Compare(self, node: ast.Compare) -> ast.AST:
                if any(type(op) in cmp_swaps for op in node.ops) and self._match("cmp", node.lineno):
                    for idx, op in enumerate(node.ops):
                        if type(op) in cmp_swaps:
                            node.ops[idx] = cmp_swaps[type(op)]()
                            break
                self.generic_visit(node)
                return node

            def visit_BoolOp(self, node: ast.BoolOp) -> ast.AST:
                if self._match("boolop", node.lineno):
                    node.op = ast.Or() if isinstance(node.op, ast.And) else ast.And()
                self.generic_visit(node)
                return node

            def visit_If(self, node: ast.If) -> ast.AST:
                if self._match("if_neg", node.lineno):
                    node.test = ast.UnaryOp(op=ast.Not(), operand=node.test)
                self.generic_visit(node)
                return node

            def visit_Return(self, node: ast.Return) -> ast.AST:
                if node.value is not None and self._match("return", node.lineno):
                    if isinstance(node.value, ast.Constant) and isinstance(node.value.value, bool):
                        node.value = ast.Constant(value=not node.value.value)
                    else:
                        node.value = ast.Constant(value=None)
                self.generic_visit(node)
                return node

            def visit_Constant(self, node: ast.Constant) -> ast.AST:
                if (
                    isinstance(node.value, int)
                    and not isinstance(node.value, bool)
                    and self._match("int_const", node.lineno)
                ):
                    node.value = 1 if node.value == 0 else node.value + 1
                return node

        mutated = _SingleMutator(ordinal, kind).visit(cloned)
        if isinstance(mutated, ast.Module):
            _emit(f"{file_path}:{lineno} ({kind}: {label})", lineno, mutated)

    return mutants


def generate_oracle_diff_mutants(
    oracle_workdir: Path,
    oracle_patch: SolutionPatch,
    *,
    max_mutants: int = 100,
    seed: int = 42,
) -> list[MutantCandidate]:
    """Generate up to max_mutants AST mutants exclusively over lines changed in oracle_patch."""
    changed_map = extract_diff_changed_lines(oracle_patch.patch_diff)
    all_mutants: list[MutantCandidate] = []
    for rel_path, lines in sorted(changed_map.items()):
        target_file = oracle_workdir / rel_path
        if not target_file.is_file():
            continue
        source_text = target_file.read_text(encoding="utf-8", errors="replace")
        all_mutants.extend(_mutate_ast_at_lines(source_text, rel_path, lines))

    if len(all_mutants) > max_mutants:
        rng = random.Random(seed)
        all_mutants = rng.sample(all_mutants, max_mutants)

    for idx, mut in enumerate(all_mutants, start=1):
        mut.mutant_id = f"mut_{idx:03d}"
    return all_mutants


def compute_mutant_cap(suite_duration_sec: float, *, target_budget_sec: float = 360.0) -> int:
    """Cap mutant count based on measured baseline suite duration (~100 for 3.6s click suite)."""
    safe_dur = max(0.5, suite_duration_sec)
    estimated = int(target_budget_sec / safe_dur)
    return max(15, min(100, estimated))


def _evaluate_one_mutant(
    mutant: MutantCandidate,
    oracle_workdir: Path,
    test_paths: list[Path],
    work_root: Path,
    *,
    python_exe: str,
    timeout_sec: float,
    runner: RunnerFn,
) -> tuple[str, bool, bool]:
    """Return (mutant_id, killed, timed_out)."""
    mut_dir = work_root / mutant.mutant_id
    safe_rmtree(mut_dir)
    shutil.copytree(
        oracle_workdir,
        mut_dir,
        ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache", ".venv"),
    )
    mut_dir_abs = mut_dir.resolve()
    target = mut_dir_abs / mutant.file_path
    target.write_text(mutant.mutated_source, encoding="utf-8", newline="\n")

    staged_tests: list[str] = []
    for idx, tpath in enumerate(test_paths):
        dest_test = (mut_dir_abs / f"_mut_test_{idx}.py").resolve()
        dest_test.write_text(tpath.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
        staged_tests.append(str(dest_test))

    env = {"PYTHONPATH": str((mut_dir_abs / "src").resolve())} if (mut_dir_abs / "src").is_dir() else {"PYTHONPATH": str(mut_dir_abs)}
    res = runner(
        [
            python_exe,
            "-m",
            "pytest",
            *staged_tests,
            "-W",
            "ignore::pytest.PytestUnknownMarkWarning",
            "-q",
            "-x",
        ],
        cwd=mut_dir_abs,
        env=env,
        timeout_sec=timeout_sec,
        check=False,
    )
    with contextlib.suppress(OSError):
        safe_rmtree(mut_dir)
    if res.timed_out:
        return mutant.mutant_id, True, True
    killed = res.returncode != 0
    return mutant.mutant_id, killed, False


def run_mutation_gate(
    candidate: Candidate,
    spec: Spec,
    oracle_patch: SolutionPatch,
    test_file_path: Path,
    test_writer_sandbox: RoleSandbox,
    base_repo_dir: Path,
    config: TriangulateConfig,
    llm: LLMClient,
    *,
    twin_test_file_path: Path | None = None,
    suite_duration_sec: float = 3.6,
    python_exe: str | None = None,
    max_workers: int = 4,
    run_id: str | None = None,
    ledger: RunLedger | None = None,
    runner: RunnerFn = run_command,
) -> tuple[GateResult, MutationReport, Path]:
    """Mutate oracle diff and require >= mutation_kill_min (default 90%) killed, else repair or discard."""
    py_bin = python_exe or sys.executable
    evidence_dir = config.paths.evidence_dir / candidate.candidate_id
    evidence_dir.mkdir(parents=True, exist_ok=True)
    mutant_cap = compute_mutant_cap(suite_duration_sec)
    threshold_pct = config.thresholds.mutation_kill_min * 100.0
    per_mutant_timeout = max(20.0, suite_duration_sec * 3.0)

    oracle_workdir = config.paths.workspace_dir / "mutation_oracle" / candidate.candidate_id
    apply_patch_to_workdir(base_repo_dir, oracle_workdir, oracle_patch.patch_diff, runner=runner)
    mutants = generate_oracle_diff_mutants(
        oracle_workdir,
        oracle_patch,
        max_mutants=mutant_cap,
        seed=config.generation.seed,
    )

    current_test_path = test_file_path
    last_report = MutationReport(
        candidate_id=candidate.candidate_id,
        total_mutants=len(mutants),
        killed=0,
        survived=len(mutants),
        killed_pct=0.0,
        passed_threshold=False,
    )

    for attempt in range(0, config.thresholds.max_test_repair_rounds + 1):
        if not mutants:
            break
        test_paths = [current_test_path]
        if twin_test_file_path is not None and twin_test_file_path.is_file():
            test_paths.append(twin_test_file_path)

        mut_work_root = config.paths.workspace_dir / "mutants" / candidate.candidate_id / f"r{attempt}"
        mut_work_root.mkdir(parents=True, exist_ok=True)

        killed_count = 0
        timed_out_count = 0
        surviving: list[str] = []

        with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
            futures = {
                pool.submit(
                    _evaluate_one_mutant,
                    mut,
                    oracle_workdir,
                    test_paths,
                    mut_work_root,
                    python_exe=py_bin,
                    timeout_sec=per_mutant_timeout,
                    runner=runner,
                ): mut
                for mut in mutants
            }
            for fut in as_completed(futures):
                mut = futures[fut]
                _, killed, timed_out = fut.result()
                if killed:
                    killed_count += 1
                    if timed_out:
                        timed_out_count += 1
                else:
                    surviving.append(mut.description)

        total = len(mutants)
        killed_pct = (100.0 * killed_count / total) if total > 0 else 0.0
        passed_thresh = killed_pct >= threshold_pct
        last_report = MutationReport(
            candidate_id=candidate.candidate_id,
            total_mutants=total,
            killed=killed_count,
            survived=total - killed_count,
            timed_out=timed_out_count,
            killed_pct=round(killed_pct, 2),
            passed_threshold=passed_thresh,
            surviving_descriptions=sorted(surviving)[:20],
        )
        if passed_thresh:
            break

        if attempt < config.thresholds.max_test_repair_rounds:
            feedback = (
                f"Mutation kill rate was {killed_pct:.1f}% (< {threshold_pct:.1f}%). "
                "Strengthen boundary/error assertions covering surviving behaviors:\n"
                + "\n".join(f"- {desc}" for desc in last_report.surviving_descriptions[:10])
            )
            try:
                current_test_path, _ = repair_tests(llm, spec, test_writer_sandbox, feedback)
            except (TestAuditError, LLMProviderError, ValueError) as exc:
                logger.warning(
                    "mutation_test_repair_failed",
                    candidate_id=candidate.candidate_id,
                    attempt=attempt,
                    error=str(exc),
                )
                break

    (evidence_dir / "mutation_report.json").write_text(
        last_report.model_dump_json(indent=2), encoding="utf-8"
    )

    msg = (
        f"Mutants killed {last_report.killed}/{last_report.total_mutants} "
        f"({last_report.killed_pct:.1f}%)"
    )
    gate_res = GateResult(
        gate_name="mutation",
        candidate_id=candidate.candidate_id,
        status=GateStatus.PASS if last_report.passed_threshold else GateStatus.FAIL,
        score=last_report.killed_pct / 100.0,
        reason=msg if last_report.passed_threshold else f"Weak tests: {msg} < {threshold_pct:.1f}%",
        details=last_report.model_dump(),
    )
    if ledger is not None and run_id is not None:
        ledger.record_gate_result(run_id, gate_res)
        if not last_report.passed_threshold:
            ledger.record_failure_case(
                run_id,
                FailureCase(
                    candidate_id=candidate.candidate_id,
                    stage="mutation",
                    reason=gate_res.reason,
                    details=gate_res.details,
                ),
            )
    return gate_res, last_report, current_test_path
