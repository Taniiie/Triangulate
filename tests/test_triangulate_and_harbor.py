"""Milestone A tests for Blind Triangulation, Harbor Packager, Harbor Gate, and Certificate."""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

import httpx
import pytest
from harbor.models.task.task import Task

from triangulate.agents.implementer import (
    SolutionPatch,
    apply_patch_to_workdir,
    generate_implementation,
    generate_oracle_and_implementations,
)
from triangulate.agents.sandbox import create_triangulation_sandboxes
from triangulate.agents.test_writer import generate_tests
from triangulate.certificate import build_certificate, write_certificate
from triangulate.config import TriangulateConfig, load_config
from triangulate.gates.flake import run_flake_gate
from triangulate.gates.harbor_gate import run_harbor_gate
from triangulate.gates.triangulate import run_triangulation
from triangulate.llm import LLMClient
from triangulate.packager import lint_harbor_task, package_harbor_task
from triangulate.repo.runner import CommandResult
from triangulate.schemas import (
    BehaviourAxis,
    Candidate,
    CheaterReport,
    Clause,
    GateResult,
    GateStatus,
    MutationReport,
    Spec,
    SuiteBuildRecord,
    TwinsReport,
)

FULL_SHA = "cf19179e8e2fd54c601378cec9e0d21bb12b6fb1"


def _cfg(tmp_path: Path, *, max_amend: int = 2) -> TriangulateConfig:
    return load_config(
        overrides={
            "llm": {"provider": "anthropic", "cache_dir": str(tmp_path / "llm_cache")},
            "thresholds": {"max_spec_amend_rounds": max_amend},
            "paths": {
                "workspace_dir": str(tmp_path / "work"),
                "out_dir": str(tmp_path / "out"),
                "evidence_dir": str(tmp_path / "evidence"),
                "ledger_path": str(tmp_path / "evidence" / "ledger.sqlite3"),
                "manual_fixes_path": str(tmp_path / "evidence" / "manual_fixes.md"),
            },
        },
        env={},
    )


def _mini_repo_and_spec(tmp_path: Path) -> tuple[Path, Candidate, Spec]:
    repo = tmp_path / "mini_repo"
    (repo / "src" / "mini").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "pyproject.toml").write_text(
        "[build-system]\nrequires=['setuptools']\nbuild-backend='setuptools.build_meta'\n"
        "[project]\nname='mini'\nversion='0.1.0'\n",
        encoding="utf-8",
    )
    (repo / "src" / "mini" / "__init__.py").write_text(
        "def parse_seconds(val: str) -> int:\n    return int(val)\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_base.py").write_text(
        "from mini import parse_seconds\n\ndef test_plain():\n    assert parse_seconds('5') == 5\n",
        encoding="utf-8",
    )
    cand = Candidate(
        candidate_id="cand_dur",
        repo="mini",
        base_commit=FULL_SHA,
        title="Duration suffix parsing",
        rationale="Allow suffix m/h on parse_seconds.",
        extension_points=["mini.parse_seconds"],
        behaviour_axis=BehaviourAxis.NEW_PARAM_TYPE,
    )
    spec = Spec(
        spec_id="spec_cand_dur_v1",
        candidate_id="cand_dur",
        title="Duration suffix parsing",
        summary="Support minute and hour suffixes.",
        clauses=[
            Clause(
                clause_id="R1",
                text="parse_seconds accepts 'Ns', 'Nm', and 'Nh' suffixes.",
                observable_behaviour="Returns integer seconds (60*N for m, 3600*N for h).",
            ),
            Clause(
                clause_id="R2",
                text="Invalid suffix raises ValueError.",
                observable_behaviour="Raises ValueError for unsupported suffixes.",
            ),
        ],
        instruction_markdown=(
            "# Duration suffix parsing\n\n"
            "- **R1**: parse_seconds accepts 'Ns', 'Nm', and 'Nh' suffixes.\n"
            "- **R2**: Invalid suffix raises ValueError.\n"
        ),
    )
    return repo, cand, spec


def test_real_triangulation_agreement_and_harbor_packaging(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    base_repo, cand, spec = _mini_repo_and_spec(tmp_path)
    sandboxes = create_triangulation_sandboxes(
        cfg.paths.workspace_dir / "sandboxes",
        cand.candidate_id,
        base_repo,
        spec,
        n_implementers=3,
    )

    test_code = (
        "import pytest\n"
        "from mini import parse_seconds\n\n"
        "@pytest.mark.clause('R1')\n"
        "def test_duration_units():\n"
        "    '''[R1]'''\n"
        "    assert parse_seconds('10s') == 10\n"
        "    assert parse_seconds('2m') == 120\n"
        "    assert parse_seconds('1h') == 3600\n\n"
        "@pytest.mark.clause('R2')\n"
        "def test_invalid_unit():\n"
        "    '''[R2]'''\n"
        "    with pytest.raises(ValueError):\n"
        "        parse_seconds('3d')\n"
    )
    impl_good = (
        "def parse_seconds(val: str) -> int:\n"
        "    s = val.strip()\n"
        "    if s.endswith('s'):\n"
        "        return int(s[:-1])\n"
        "    if s.endswith('m'):\n"
        "        return int(s[:-1]) * 60\n"
        "    if s.endswith('h'):\n"
        "        return int(s[:-1]) * 3600\n"
        "    if s.isdigit():\n"
        "        return int(s)\n"
        "    raise ValueError(f'Invalid duration: {val}')\n"
    )

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        sys_text = body.get("system", "")
        payload: dict[str, object]
        if "Test Writer" in sys_text:
            payload = {"test_code": test_code}
        else:
            payload = {"edits": [{"path": "src/mini/__init__.py", "content": impl_good}]}
        return httpx.Response(200, json={"content": [{"type": "text", "text": json.dumps(payload)}]})

    llm = LLMClient(cfg, transport=httpx.MockTransport(handler), env={"ANTHROPIC_API_KEY": "k"})
    test_path, _ = generate_tests(llm, spec, sandboxes["test_writer"])
    oracle_patch, impl_patches = generate_oracle_and_implementations(llm, cfg, spec, sandboxes)

    gate_res, matrix, final_spec, final_test, final_oracle, _ = run_triangulation(
        cand,
        spec,
        test_path,
        oracle_patch,
        impl_patches,
        sandboxes,
        base_repo,
        cfg,
        llm,
        python_exe=sys.executable,
        run_pass_to_pass=True,
    )
    assert gate_res.status == GateStatus.PASS
    assert matrix.full_agreement is True
    assert matrix.implementers_agree == "3/3"
    assert (cfg.paths.evidence_dir / cand.candidate_id / "agreement_matrix.json").is_file()

    # Package as Harbor 0.25.0 task and validate with Harbor's own validator + linter.
    pkg = package_harbor_task(
        "task_01",
        cand,
        final_spec,
        final_oracle,
        final_test,
        base_repo,
        cfg,
        strict_lint=True,
    )
    assert Task.is_valid_dir(pkg.task_dir)
    assert lint_harbor_task(pkg.task_dir) == []

    # Refuse local-dev build records in Harbor certification gate!
    local_dev_record = SuiteBuildRecord(
        run_id="r1",
        repo_name="click",
        base_commit=FULL_SHA,
        passed=2351,
        failed=0,
        skipped=107,
        xfailed=1,
        errors=0,
        duration_sec=20.0,
        python_version="Python 3.12.13",
        pip_freeze_hash="a" * 64,
        mode="local-dev",
        certifiable=False,
        is_green=True,
    )
    with pytest.raises(RuntimeError, match="mode='docker'"):
        run_harbor_gate(pkg.task_dir, "task_01", cand.candidate_id, local_dev_record, cfg)

    # Docker-mode Harbor gate + 3 flake reruns (with mocked Harbor CLI emitting real reward.txt files).
    docker_record = local_dev_record.model_copy(
        update={"mode": "docker", "certifiable": True, "image_id": "sha256:1234"}
    )

    def harbor_runner(
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        timeout_sec: float = 300.0,
        env: Mapping[str, str] | None = None,
        check: bool = True,
    ) -> CommandResult:
        args = [str(a) for a in argv]
        if args[:2] == ["docker", "version"]:
            return CommandResult(argv=args, returncode=0, stdout="27.3.1")
        if "harbor.cli.main" in args:
            agent = args[args.index("-a") + 1]
            jobs_dir = Path(args[args.index("-o") + 1])
            job_name = args[args.index("--job-name") + 1]
            attempts = int(args[args.index("-k") + 1])
            reward_val = "0" if agent == "nop" else "1"
            for i in range(1, attempts + 1):
                verifier_dir = jobs_dir / job_name / f"trial_{i}" / "verifier"
                verifier_dir.mkdir(parents=True, exist_ok=True)
                (verifier_dir / "reward.txt").write_text(f"{reward_val}\n", encoding="utf-8")
            return CommandResult(argv=args, returncode=0, stdout="ok")
        return CommandResult(argv=args, returncode=0)

    h_gate, h_res = run_harbor_gate(
        pkg.task_dir, "task_01", cand.candidate_id, docker_record, cfg, runner=harbor_runner
    )
    f_gate, f_res = run_flake_gate(
        pkg.task_dir, "task_01", cand.candidate_id, docker_record, cfg, k_reruns=3, runner=harbor_runner
    )
    assert h_gate.status == GateStatus.PASS
    assert h_res.nop_reward == 0.0
    assert h_res.oracle_reward == 1.0
    assert f_gate.status == GateStatus.PASS
    assert f_res.flakes_observed == 0

    cert = build_certificate(
        task_id="task_01",
        config=cfg,
        build_record=docker_record,
        novelty_result=GateResult(
            gate_name="novelty",
            candidate_id=cand.candidate_id,
            status=GateStatus.PASS,
            reason="Novel",
        ),
        spec=final_spec,
        agreement=matrix,
        mutation_report=MutationReport(
            candidate_id=cand.candidate_id,
            total_mutants=20,
            killed=19,
            survived=1,
            killed_pct=95.0,
            passed_threshold=True,
        ),
        twins_report=TwinsReport(
            candidate_id=cand.candidate_id,
            seed=42,
            n_twin_tests=2,
            oracle_passed=True,
            nop_failed=True,
            passed=True,
        ),
        cheater_report=CheaterReport(
            candidate_id=cand.candidate_id,
            cheater_patch_applied=True,
            passed_visible_tests=True,
            failed_hidden_or_twins=True,
            gate_passed=True,
        ),
        harbor_result=h_res,
        flake_report=f_res,
    )
    cert_path = write_certificate(
        cert,
        cfg.paths.evidence_dir / "task_01" / "certificate.json",
        build_record=docker_record,
    )
    assert cert_path.is_file()
    loaded = json.loads(cert_path.read_text(encoding="utf-8"))
    assert loaded["nop"] == 0.0
    assert loaded["oracle"] == 1.0
    assert loaded["solutions_agree"] == "3/3"
    assert loaded["flakes"] == "0/3"


def test_triangulation_disagreement_amends_and_discards(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, max_amend=1)
    base_repo, cand, spec = _mini_repo_and_spec(tmp_path)
    sandboxes = create_triangulation_sandboxes(
        cfg.paths.workspace_dir / "sandboxes",
        cand.candidate_id,
        base_repo,
        spec,
        n_implementers=3,
    )
    test_file = sandboxes["test_writer"].write_text(
        "generated_tests/test_feature.py",
        "import pytest\nfrom mini import parse_seconds\n\n"
        "@pytest.mark.clause('R1')\n"
        "def test_always_fails_on_bad_impl():\n"
        "    '''[R1]'''\n"
        "    assert parse_seconds('2m') == 120\n",
    )
    good_patch = SolutionPatch(
        role="oracle",
        model="m",
        temperature=0.0,
        prompt_style="canonical",
        patch_diff=(
            "diff --git a/src/mini/__init__.py b/src/mini/__init__.py\n"
            "--- a/src/mini/__init__.py\n"
            "+++ b/src/mini/__init__.py\n"
            "@@ -1,2 +1,4 @@\n"
            " def parse_seconds(val: str) -> int:\n"
            "+    if val.endswith('m'):\n"
            "+        return int(val[:-1]) * 60\n"
            "     return int(val)\n"
        ),
        files_changed=["src/mini/__init__.py"],
    )
    bad_patch = good_patch.model_copy(
        update={
            "role": "implementer_1",
            "patch_diff": good_patch.patch_diff.replace("* 60", "* 10"),
        }
    )

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        sys_text = body.get("system", "")
        payload: dict[str, object]
        if "classify disagreements" in sys_text:
            payload = {"classification": "solution_wrong", "reason": "implementer_1 used *10"}
        else:
            payload = {
                "edits": [
                    {
                        "path": "src/mini/__init__.py",
                        "content": (
                            "def parse_seconds(val: str) -> int:\n"
                            "    if val.endswith('m'):\n"
                            "        return int(val[:-1]) * 10\n"
                            "    return int(val)\n"
                        ),
                    }
                ]
            }
        return httpx.Response(200, json={"content": [{"type": "text", "text": json.dumps(payload)}]})

    llm = LLMClient(cfg, transport=httpx.MockTransport(handler), env={"ANTHROPIC_API_KEY": "k"})
    gate_res, matrix, *_ = run_triangulation(
        cand,
        spec,
        test_file,
        good_patch,
        [
            bad_patch,
            good_patch.model_copy(update={"role": "implementer_2"}),
            good_patch.model_copy(update={"role": "implementer_3"}),
        ],
        sandboxes,
        base_repo,
        cfg,
        llm,
        python_exe=sys.executable,
        run_pass_to_pass=False,
    )
    assert gate_res.status == GateStatus.FAIL
    assert matrix.full_agreement is False
    assert matrix.implementers_agree == "2/3"


def test_triangulation_amendment_error_fails_gracefully(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, max_amend=1)
    base_repo, cand, spec = _mini_repo_and_spec(tmp_path)
    sandboxes = create_triangulation_sandboxes(
        cfg.paths.workspace_dir / "sandboxes",
        cand.candidate_id,
        base_repo,
        spec,
        n_implementers=3,
    )
    test_file = sandboxes["test_writer"].write_text(
        "test_fail_to_pass.py",
        "from mini import parse_seconds\n\ndef test_m():\n    '''[R1]'''\n    assert parse_seconds('2m') == 120\n",
    )
    good_patch = SolutionPatch(
        role="oracle",
        model="m",
        temperature=0.0,
        prompt_style="canonical",
        patch_diff=(
            "diff --git a/src/mini/__init__.py b/src/mini/__init__.py\n"
            "--- a/src/mini/__init__.py\n"
            "+++ b/src/mini/__init__.py\n"
            "@@ -1,2 +1,4 @@\n"
            " def parse_seconds(val: str) -> int:\n"
            "+    if val.endswith('m'):\n"
            "+        return int(val[:-1]) * 60\n"
            "     return int(val)\n"
        ),
        files_changed=["src/mini/__init__.py"],
    )
    bad_patch = good_patch.model_copy(
        update={
            "role": "implementer_1",
            "patch_diff": good_patch.patch_diff.replace("* 60", "* 10"),
        }
    )

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        sys_text = body.get("system", "")
        if "classify disagreements" in sys_text:
            payload: dict[str, object] = {
                "classification": "solution_wrong",
                "reason": "implementer_1 wrong",
            }
        else:
            payload = {
                "edits": [
                    {
                        "path": "src/mini/__init__.py",
                        "find": "NON_EXISTENT_ANCHOR",
                        "replace": "pass",
                    }
                ]
            }
        return httpx.Response(200, json={"content": [{"type": "text", "text": json.dumps(payload)}]})

    llm = LLMClient(cfg, transport=httpx.MockTransport(handler), env={"ANTHROPIC_API_KEY": "k"})
    gate_res, matrix, *_ = run_triangulation(
        cand,
        spec,
        test_file,
        good_patch,
        [
            bad_patch,
            good_patch.model_copy(update={"role": "implementer_2"}),
            good_patch.model_copy(update={"role": "implementer_3"}),
        ],
        sandboxes,
        base_repo,
        cfg,
        llm,
        python_exe=sys.executable,
        run_pass_to_pass=False,
    )
    assert gate_res.status == GateStatus.FAIL
    assert "aborted during round 1 amendment" in gate_res.reason
    assert matrix.implementers_agree == "2/3"
    assert (cfg.paths.evidence_dir / cand.candidate_id / "agreement_matrix.json").is_file()


def test_relative_workspace_paths_and_list_edits_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    cfg = load_config(
        overrides={
            "llm": {"provider": "anthropic", "cache_dir": "llm_cache"},
            "paths": {
                "workspace_dir": "rel_work",
                "out_dir": "out",
                "evidence_dir": "evidence",
                "ledger_path": "evidence/ledger.sqlite3",
                "manual_fixes_path": "evidence/manual_fixes.md",
            },
        },
        env={},
    )
    _, cand, spec = _mini_repo_and_spec(tmp_path)
    rel_base = Path("mini_repo")
    sandboxes = create_triangulation_sandboxes(
        Path("rel_work/sandboxes"), cand.candidate_id, rel_base, spec, n_implementers=1
    )
    list_payload = [
        {
            "edits": [
                {
                    "path": "src/mini/__init__.py",
                    "find": "return int(val)",
                    "replace": "return int(val[:-1]) * 60 if val.endswith('m') else int(val)",
                }
            ]
        }
    ]

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"content": [{"type": "text", "text": json.dumps(list_payload)}]})

    llm = LLMClient(cfg, transport=httpx.MockTransport(handler), env={"ANTHROPIC_API_KEY": "k"})
    patch = generate_implementation(llm, "oracle", spec, sandboxes["oracle"])
    applied_dir = apply_patch_to_workdir(rel_base, Path("rel_work/applied"), patch.patch_diff)
    assert applied_dir.is_absolute()
    assert "endswith('m')" in (applied_dir / "src/mini/__init__.py").read_text(encoding="utf-8")
