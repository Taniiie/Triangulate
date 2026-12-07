"""Phase 4: Blind diversified Implementers and hidden Oracle solution generator."""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from triangulate.agents.sandbox import (
    RoleSandbox,
    SandboxEscapeError,
    _ast_relevant_excerpt,
    select_relevant_repo_context,
)
from triangulate.config import TriangulateConfig
from triangulate.llm.cache import LLMMessage
from triangulate.llm.client import LLMClient
from triangulate.llm.json_utils import parse_llm_json
from triangulate.logging_utils import get_logger
from triangulate.repo.runner import CommandError, RunnerFn, run_command, safe_rmtree
from triangulate.schemas import Spec

logger = get_logger(__name__)


class ImplementationError(RuntimeError):
    """Raised when an implementer or oracle solution fails to produce a valid patch."""


class SolutionPatch(BaseModel):
    """Unified git diff and metadata generated inside an isolated role sandbox."""

    role: str = Field(..., min_length=1)
    model: str = Field(..., min_length=1)
    temperature: float
    prompt_style: str
    patch_diff: str
    files_changed: list[str] = Field(default_factory=list)
    applied_cleanly: bool = True


_STYLE_GUIDANCE: dict[str, str] = {
    "canonical_reference": "Write clean, idiomatic, canonical code matching existing repository conventions.",
    "minimalist_idiomatic": "Favor the smallest clean, idiomatic change with zero unnecessary abstractions.",
    "defensive_explicit": "Favor explicit input validation, clear error messages, and well-guarded edge cases.",
    "extensible_protocol": "Favor clean helper methods and composable abstractions consistent with existing base classes.",
}


def _hint_lines_for_missing_find(target: Path, find_text: str, max_chars: int = 2400) -> str:
    if not target.is_file():
        return ""
    raw = target.read_text(encoding="utf-8", errors="replace")
    def_names = {
        n.lower()
        for n in re.findall(r"(?:class|def)\s+([a-zA-Z_][a-zA-Z0-9_]*)", find_text)
        if n != "__init__"
    }
    generic = {"self", "none", "true", "false", "return", "else", "elif", "typing", "str", "list", "dict", "__init__"}
    tokens = def_names or {
        t.lower()
        for t in re.findall(r"[a-zA-Z_][a-zA-Z0-9_]{3,}", find_text)
        if t.lower() not in generic
    }
    excerpt = _ast_relevant_excerpt(raw, tokens, max_chars - 350)
    lines = raw.splitlines()
    if len(lines) > 20:
        eof_start = max(0, len(lines) - 12)
        excerpt += f"\n...\n# End of file (lines {eof_start + 1}-{len(lines)})\n" + "\n".join(lines[eof_start:])
    return excerpt[:max_chars]


def _replace_trimmed_lines(existing: str, find_str: str, replace_str: str) -> str | None:
    src_lines = existing.splitlines(keepends=True)
    find_lines = [ln.rstrip() for ln in find_str.splitlines()]
    while find_lines and not find_lines[0]:
        find_lines.pop(0)
    while find_lines and not find_lines[-1]:
        find_lines.pop()
    if not find_lines:
        return None
    n = len(find_lines)
    for start in range(0, len(src_lines) - n + 1):
        window = [src_lines[start + k].rstrip("\r\n").rstrip() for k in range(n)]
        if window == find_lines:
            repl_body = replace_str.rstrip("\r\n") + "\n"
            return "".join(src_lines[:start]) + repl_body + "".join(src_lines[start + n :])
    return None


def _init_sandbox_git_baseline(repo_dir: Path, runner: RunnerFn) -> None:
    has_head = False
    if (repo_dir / ".git").is_dir():
        head_probe = runner(
            ["git", "rev-parse", "--verify", "HEAD"],
            cwd=repo_dir,
            timeout_sec=15.0,
            check=False,
        )
        has_head = head_probe.returncode == 0
    if not has_head:
        safe_rmtree(repo_dir / ".git")
        runner(["git", "init", "-b", "base"], cwd=repo_dir, timeout_sec=30.0, check=True)
        runner(
            ["git", "-c", "user.name=Triangulate", "-c", "user.email=triangulate@local", "add", "-A"],
            cwd=repo_dir,
            timeout_sec=30.0,
            check=True,
        )
        runner(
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
            cwd=repo_dir,
            timeout_sec=30.0,
            check=True,
        )
    else:
        runner(["git", "reset", "--hard", "HEAD"], cwd=repo_dir, timeout_sec=30.0, check=True)
        runner(["git", "clean", "-fdx"], cwd=repo_dir, timeout_sec=30.0, check=True)


def _apply_payload_in_sandbox(
    sandbox: RoleSandbox,
    payload: Any,
    *,
    runner: RunnerFn,
) -> tuple[str, list[str]]:
    if isinstance(payload, list):
        flattened: list[dict[str, Any]] = []
        for item in payload:
            if not isinstance(item, dict):
                continue
            if isinstance(item.get("edits"), list):
                flattened.extend(e for e in item["edits"] if isinstance(e, dict))
            elif "path" in item:
                flattened.append(item)
        payload = {"edits": flattened}
    if not isinstance(payload, dict):
        raise ImplementationError("Implementer output JSON must be an object.")

    _init_sandbox_git_baseline(sandbox.repo_dir, runner)

    edits = payload.get("edits")
    if (
        isinstance(payload.get("replace"), str)
        and isinstance(edits, list)
        and len(edits) == 1
        and isinstance(edits[0], dict)
        and "find" in edits[0]
        and "replace" not in edits[0]
    ):
        edits = [{**edits[0], "replace": payload["replace"]}]
    patch_text = payload.get("patch")

    if isinstance(edits, list) and edits:
        changed: list[str] = []
        for entry in edits:
            if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                raise ImplementationError("Each edit entry must have string 'path' and 'content'.")
            rel_repo_path = entry["path"].lstrip("/")
            if rel_repo_path.startswith("repo/"):
                rel_repo_path = rel_repo_path.removeprefix("repo/")
            target = sandbox.resolve_path(Path("repo") / rel_repo_path)
            if not target.is_relative_to(sandbox.repo_dir):
                raise SandboxEscapeError(
                    f"Edit path escapes sandbox repo_dir: {entry['path']!r}"
                )
            if "content" in entry and isinstance(entry["content"], str):
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(entry["content"], encoding="utf-8", newline="\n")
            elif isinstance(entry.get("append"), str) and entry["append"].strip():
                target.parent.mkdir(parents=True, exist_ok=True)
                prior = target.read_text(encoding="utf-8") if target.is_file() else ""
                sep = "\n" if prior and not prior.endswith("\n") else ""
                target.write_text(
                    prior + sep + entry["append"].lstrip("\n").rstrip() + "\n",
                    encoding="utf-8",
                    newline="\n",
                )
            elif isinstance(entry.get("find"), str) and isinstance(entry.get("replace"), str):
                existing = target.read_text(encoding="utf-8")
                find_str = entry["find"]
                replace_str = entry["replace"]
                if find_str in existing:
                    updated = existing.replace(find_str, replace_str, 1)
                elif find_str.strip() in existing:
                    updated = existing.replace(find_str.strip(), replace_str.strip(), 1)
                elif (trimmed := _replace_trimmed_lines(existing, find_str, replace_str)) is not None:
                    updated = trimmed
                else:
                    hint = _hint_lines_for_missing_find(target, find_str)
                    detail = f"Find target not found in {rel_repo_path!r}."
                    if hint:
                        detail += f"\nActual verbatim lines from {rel_repo_path}:\n```python\n{hint}\n```"
                    raise ImplementationError(detail)
                target.write_text(updated, encoding="utf-8", newline="\n")
            else:
                raise ImplementationError(
                    f"Edit entry for {rel_repo_path!r} must include 'find'/'replace', 'append', or 'content'."
                )
            changed.append(rel_repo_path)
    elif isinstance(patch_text, str) and patch_text.strip():
        patch_file = sandbox.write_text("candidate.patch", patch_text)
        try:
            runner(
                ["git", "apply", "--whitespace=nowarn", str(patch_file.resolve())],
                cwd=sandbox.repo_dir.resolve(),
                timeout_sec=30.0,
                check=True,
            )
        except CommandError as exc:
            raise ImplementationError(f"git apply failed for {sandbox.role}: {exc}") from exc
        changed = []
    else:
        raise ImplementationError("Implementer JSON must provide non-empty 'edits' or 'patch'.")

    runner(["git", "add", "-A"], cwd=sandbox.repo_dir, timeout_sec=30.0, check=True)
    diff_res = runner(
        ["git", "diff", "--cached"],
        cwd=sandbox.repo_dir,
        timeout_sec=30.0,
        check=True,
    )
    diff_text = diff_res.stdout
    if not diff_text.strip():
        raise ImplementationError(f"Role {sandbox.role} produced an empty diff.")

    names_res = runner(
        ["git", "diff", "--cached", "--name-only"],
        cwd=sandbox.repo_dir,
        timeout_sec=30.0,
        check=True,
    )
    files_changed = [line.strip() for line in names_res.stdout.splitlines() if line.strip()]
    sandbox.write_text("solution.patch", diff_text)
    return diff_text, files_changed or changed


def generate_implementation(
    llm: LLMClient,
    role: str,
    spec: Spec,
    sandbox: RoleSandbox,
    *,
    feedback: str | None = None,
    runner: RunnerFn = run_command,
    max_attempts: int = 3,
) -> SolutionPatch:
    """Generate and apply a solution patch inside an isolated role sandbox."""
    if sandbox.role != role:
        raise ValueError(f"Sandbox role mismatch: expected {role!r}, got {sandbox.role!r}.")

    role_cfg = llm.config.llm.roles.resolve_role(role)
    style_hint = _STYLE_GUIDANCE.get(role_cfg.prompt_style, "Write clean, idiomatic Python.")
    instruction_text = sandbox.read_text("instruction.md")
    repo_ctx = select_relevant_repo_context(sandbox, instruction_text)

    last_error = ""
    for attempt in range(1, max_attempts + 1):
        combined_feedback = "\n".join(x for x in (feedback, last_error) if x)
        if combined_feedback:
            combined_feedback = (
                "IMPORTANT: Your sandbox repository resets to the clean UNPATCHED base commit before "
                "applying edits. Emit ALL changes from scratch against the shown base Repository sources; "
                "never use 'find' anchors referencing functions/classes created in a previous round.\n"
                + combined_feedback
            )
        system_msg = LLMMessage(
            role="system",
            content=(
                f"You are {role} implementing a feature solely from instruction.md and the "
                f"base repository. Style directive ({role_cfg.prompt_style}): {style_hint}\n"
                "You CANNOT see any test files or other solutions. No browser/tool calls exist; NEVER invoke tools.\n"
                "Return JSON ONLY using edits (do NOT emit unified diffs or *** Begin Patch):\n"
                "Edit existing classes/methods directly in place using TINY 1-4 line verbatim 'find'/'replace' anchors (NEVER copy whole 30-line functions into 'find' or 'replace'; never monkey-patch classes at EOF or self-import the current module). Use 'append' only for brand-new top-level classes or helper functions:\n"
                '1) {"edits": [{"path": "src/click/...", "find": "<exact verbatim lines from below>", "replace": "<new lines>"}]}\n'
                '2) To append a new class/function/export at EOF: {"edits": [{"path": "src/click/...", "append": "\\n<new python code>\\n"}]}\n'
                '3) For brand-new files ONLY: {"edits": [{"path": "src/click/...", "content": "<full file>"}]}\n'
                "You MUST return non-empty 'edits'."
            ),
        )
        user_msg = LLMMessage(
            role="user",
            content=(
                f"instruction.md:\n{instruction_text}\n\n"
                f"Repository sources:\n{repo_ctx}\n"
                + (f"\nPrevious attempt feedback:\n{combined_feedback}\n" if combined_feedback else "")
            ),
        )

        resp = llm.complete(role, [system_msg, user_msg], response_format="json")
        try:
            payload = parse_llm_json(resp.content)
            diff_text, files_changed = _apply_payload_in_sandbox(sandbox, payload, runner=runner)
            break
        except (ValueError, ImplementationError) as exc:
            last_error = str(exc)
            logger.warning(
                "implementation_attempt_failed",
                role=role,
                attempt=attempt,
                error=last_error,
            )
    else:
        raise ImplementationError(
            f"Role {role} failed after {max_attempts} attempts: {last_error}"
        )

    logger.info(
        "implementation_generated",
        role=role,
        model=role_cfg.model,
        files_changed=files_changed,
    )
    return SolutionPatch(
        role=role,
        model=role_cfg.model,
        temperature=role_cfg.temperature,
        prompt_style=role_cfg.prompt_style,
        patch_diff=diff_text,
        files_changed=files_changed,
        applied_cleanly=True,
    )


def generate_oracle_and_implementations(
    llm: LLMClient,
    config: TriangulateConfig,
    spec: Spec,
    sandboxes: dict[str, RoleSandbox],
    *,
    runner: RunnerFn = run_command,
) -> tuple[SolutionPatch, list[SolutionPatch]]:
    """Produce hidden oracle patch and N independent implementer patches."""
    oracle_patch = generate_implementation(
        llm, "oracle", spec, sandboxes["oracle"], runner=runner
    )
    impl_patches: list[SolutionPatch] = []
    for idx in range(1, len(config.llm.roles.implementers) + 1):
        role = f"implementer_{idx}"
        impl_patches.append(
            generate_implementation(llm, role, spec, sandboxes[role], runner=runner)
        )
    return oracle_patch, impl_patches


def apply_patch_to_workdir(
    base_repo_dir: Path,
    workdir: Path,
    patch_diff: str,
    *,
    runner: RunnerFn = run_command,
) -> Path:
    """Copy base_repo_dir to workdir and apply patch_diff cleanly without touching base_repo_dir."""
    safe_rmtree(workdir)
    shutil.copytree(
        base_repo_dir,
        workdir,
        ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache", ".venv"),
    )
    _init_sandbox_git_baseline(workdir, runner)
    workdir_abs = workdir.resolve()
    patch_file = workdir_abs / ".triangulate_apply.patch"
    patch_file.write_text(patch_diff, encoding="utf-8", newline="\n")
    try:
        runner(
            ["git", "apply", "--whitespace=nowarn", str(patch_file)],
            cwd=workdir_abs,
            timeout_sec=30.0,
            check=True,
        )
    finally:
        patch_file.unlink(missing_ok=True)
    return workdir_abs
