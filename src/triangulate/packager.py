"""Phase 7: Harbor 0.25.x task packager conforming to docs/harbor_notes.md."""

from __future__ import annotations

import shutil
import subprocess
import tomllib
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

from harbor.lint import lint_task
from harbor.lint.models import DEFAULT_RULES, LintConfig, LintFinding
from harbor.models.task.config import (
    Author,
    EnvironmentConfig,
    NetworkMode,
    PackageInfo,
    TaskConfig,
    VerifierConfig,
    VerifierEnvironmentMode,
)
from harbor.models.task.task import Task

from triangulate.agents.implementer import SolutionPatch
from triangulate.config import TriangulateConfig
from triangulate.repo.runner import safe_rmtree
from triangulate.schemas import Candidate, Spec, TaskPackage


class PackagingError(RuntimeError):
    """Raised when a Harbor task package fails validation or lint."""


def _pkg_version(name: str, fallback: str) -> str:
    try:
        return version(name)
    except PackageNotFoundError:
        return fallback


def _seed_clean_git_repo(source_repo_dir: Path, dest_repo_dir: Path) -> None:
    safe_rmtree(dest_repo_dir)
    shutil.copytree(
        source_repo_dir,
        dest_repo_dir,
        ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache", ".venv"),
    )
    subprocess.run(["git", "init", "-b", "base"], cwd=dest_repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=Triangulate", "-c", "user.email=triangulate@local", "add", "-A"],
        cwd=dest_repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Triangulate",
            "-c",
            "user.email=triangulate@local",
            "commit",
            "-m",
            "base",
            "--no-gpg-sign",
        ],
        cwd=dest_repo_dir,
        check=True,
        capture_output=True,
    )


def lint_harbor_task(task_dir: Path) -> list[LintFinding]:
    """Run Harbor lint respecting [metadata.harbor.lint] rules in task.toml."""
    selected = set(DEFAULT_RULES)
    cfg_path = task_dir / "task.toml"
    if cfg_path.is_file():
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
        lint_section = data.get("metadata", {}).get("harbor", {}).get("lint", {})
        if isinstance(lint_section, dict) and lint_section:
            selected = LintConfig.model_validate(lint_section).apply(selected)
    return list(lint_task(task_dir, selected_rules=selected))


def package_harbor_task(
    task_id: str,
    candidate: Candidate,
    spec: Spec,
    oracle_patch: SolutionPatch,
    test_file_path: Path,
    pinned_repo_dir: Path,
    config: TriangulateConfig,
    *,
    twin_test_file_path: Path | None = None,
    out_dir: Path | None = None,
    strict_lint: bool = True,
) -> TaskPackage:
    """Materialize and validate a Harbor 0.25.0 task directory under out/<task_id>/."""
    target_root = (out_dir or config.paths.out_dir).resolve()
    task_dir = target_root / task_id
    safe_rmtree(task_dir)

    env_dir = task_dir / "environment"
    sol_dir = task_dir / "solution"
    tests_dir = task_dir / "tests"
    env_dir.mkdir(parents=True, exist_ok=True)
    sol_dir.mkdir(parents=True, exist_ok=True)
    tests_dir.mkdir(parents=True, exist_ok=True)

    # 1. instruction.md
    instruction_path = task_dir / "instruction.md"
    instruction_path.write_text(spec.instruction_markdown, encoding="utf-8", newline="\n")

    # 2. environment/repo + environment/Dockerfile (pinned Python deps baked into image)
    _seed_clean_git_repo(pinned_repo_dir, env_dir / "repo")
    pytest_ver = _pkg_version("pytest", "9.2.0")
    hyp_ver = _pkg_version("hypothesis", "6.170.28")
    json_rep_ver = _pkg_version("pytest-json-report", "1.5.0")

    dockerfile_path = env_dir / "Dockerfile"
    dockerfile_content = (
        "FROM python:3.12-slim\n\n"
        "ENV PYTHONDONTWRITEBYTECODE=1 \\\n"
        "    PYTHONUNBUFFERED=1 \\\n"
        "    PIP_NO_CACHE_DIR=1\n\n"
        "RUN apt-get update && apt-get install -y --no-install-recommends git "
        "&& rm -rf /var/lib/apt/lists/*\n\n"
        "WORKDIR /app\n"
        "COPY repo /app\n"
        f"RUN pip install --no-cache-dir -e . pytest=={pytest_ver} "
        f"pytest-json-report=={json_rep_ver} hypothesis=={hyp_ver}\n"
    )
    dockerfile_path.write_text(dockerfile_content, encoding="utf-8", newline="\n")

    # 3. solution/oracle.patch + solution/solve.sh
    patch_path = sol_dir / "oracle.patch"
    patch_path.write_text(oracle_patch.patch_diff, encoding="utf-8", newline="\n")
    solve_sh_path = sol_dir / "solve.sh"
    solve_sh_path.write_text(
        "#!/bin/bash\n"
        "set -euo pipefail\n"
        "cd /app\n"
        "git apply --whitespace=nowarn /solution/oracle.patch\n",
        encoding="utf-8",
        newline="\n",
    )

    # 4. tests/test_outputs.py (+ optional twin tests) + tests/test.sh
    outputs_py = tests_dir / "test_outputs.py"
    outputs_py.write_text(test_file_path.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
    test_targets = ["/tests/test_outputs.py"]
    if twin_test_file_path is not None and twin_test_file_path.is_file():
        twins_dest = tests_dir / "test_twins.py"
        twins_dest.write_text(
            twin_test_file_path.read_text(encoding="utf-8"), encoding="utf-8", newline="\n"
        )
        test_targets.append("/tests/test_twins.py")

    test_sh_path = tests_dir / "test.sh"
    targets_str = " ".join(test_targets)
    test_sh_path.write_text(
        "#!/bin/bash\n"
        "set -u\n"
        "mkdir -p /logs/verifier\n"
        "cd /app\n"
        f"if pytest -q -W ignore::pytest.PytestUnknownMarkWarning {targets_str}; then\n"
        "  echo 1 > /logs/verifier/reward.txt\n"
        "else\n"
        "  echo 0 > /logs/verifier/reward.txt\n"
        "fi\n",
        encoding="utf-8",
        newline="\n",
    )

    # 5. task.toml matching Harbor 0.25.0 TaskConfig (schema_version = "1.4")
    pkg_slug = task_id.replace("_", "-").lower()
    metadata: dict[str, Any] = {
        "candidate_id": candidate.candidate_id,
        "repo": candidate.repo,
        "base_commit": candidate.base_commit,
        "behaviour_axis": candidate.behaviour_axis.value,
        "harbor": {
            "lint": {
                # Coding-repo tasks apply edits to /app and verify /app in shared mode.
                "ignore": ["shared-verifier", "root-agent"],
            }
        },
    }
    task_cfg = TaskConfig(
        schema_version="1.4",
        task=PackageInfo(
            name=f"triangulate/{pkg_slug}",
            version="1.0.0",
            description=candidate.title,
            authors=[
                Author(
                    name=config.project.author,
                    email=config.project.author_email,
                )
            ],
            keywords=[candidate.repo, candidate.behaviour_axis.value, "triangulate"],
        ),
        metadata=metadata,
        verifier=VerifierConfig(
            timeout_sec=config.docker.verifier_timeout_sec,
            environment_mode=VerifierEnvironmentMode.SHARED,
        ),
        environment=EnvironmentConfig(
            build_timeout_sec=config.docker.build_timeout_sec,
            cpus=config.docker.cpu_limit,
            memory_mb=config.docker.memory_mb,
            network_mode=NetworkMode.NO_NETWORK,
            workdir="/app",
        ),
    )
    task_cfg.agent.timeout_sec = config.docker.agent_timeout_sec

    task_toml_path = task_dir / "task.toml"
    task_toml_path.write_text(task_cfg.model_dump_toml(), encoding="utf-8", newline="\n")

    if not Task.is_valid_dir(task_dir):
        raise PackagingError(f"Harbor Task.is_valid_dir failed for {task_dir}")

    if strict_lint:
        findings = lint_harbor_task(task_dir)
        if findings:
            summary = "; ".join(f"{f.rule}: {f.message}" for f in findings)
            raise PackagingError(f"Harbor lint failed for {task_dir}: {summary}")

    return TaskPackage(
        task_id=task_id,
        candidate_id=candidate.candidate_id,
        repo=candidate.repo,
        base_commit=candidate.base_commit,
        task_dir=task_dir,
        instruction_path=instruction_path,
        task_toml_path=task_toml_path,
        dockerfile_path=dockerfile_path,
        solve_sh_path=solve_sh_path,
        test_sh_path=test_sh_path,
    )
