"""Phase 4: Isolated per-role workspaces guaranteeing strict blind triangulation."""

from __future__ import annotations

import ast
import re
import shutil
from pathlib import Path

from triangulate.repo.runner import safe_rmtree
from triangulate.schemas import Spec


class SandboxEscapeError(PermissionError):
    """Raised whenever a role attempts to read or write outside its isolated workspace."""


class RoleSandbox:
    """Isolated directory granting an agent role access only to permitted artifacts."""

    def __init__(
        self,
        root: Path,
        role: str,
        *,
        repo_dir: Path,
        allowed_artifacts: frozenset[str],
    ) -> None:
        self.root = root.resolve()
        self.role = role
        self.repo_dir = repo_dir.resolve()
        self.allowed_artifacts = allowed_artifacts

    def resolve_path(self, relative_or_path: str | Path) -> Path:
        """Resolve path strictly inside this sandbox root, rejecting escapes or symlinks."""
        candidate = Path(relative_or_path)
        if candidate.is_absolute():
            resolved = candidate.resolve()
        else:
            resolved = (self.root / candidate).resolve()
        if not resolved.is_relative_to(self.root):
            raise SandboxEscapeError(
                f"Role {self.role!r} cannot access path outside sandbox {self.root}: {relative_or_path}"
            )
        return resolved

    def read_text(self, relative_path: str | Path) -> str:
        """Read UTF-8 file strictly inside this sandbox."""
        target = self.resolve_path(relative_path)
        if not target.is_file():
            raise FileNotFoundError(f"File not found inside {self.role} sandbox: {relative_path}")
        return target.read_text(encoding="utf-8", errors="replace")

    def write_text(self, relative_path: str | Path, content: str) -> Path:
        """Write UTF-8 file strictly inside this sandbox with LF line endings."""
        target = self.resolve_path(relative_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")
        return target

    def list_files(self) -> list[str]:
        """List all relative file paths visible inside this sandbox."""
        return sorted(
            p.relative_to(self.root).as_posix()
            for p in self.root.rglob("*")
            if p.is_file() and ".git" not in p.parts
        )


def _copy_clean_repo(source_repo_dir: Path, dest_repo_dir: Path) -> None:
    safe_rmtree(dest_repo_dir)
    # Copy working tree at pinned base_commit WITHOUT .git so upstream refs/tags never leak,
    # then initialize an isolated single-commit git repo for clean `git diff` tracking.
    shutil.copytree(
        source_repo_dir,
        dest_repo_dir,
        ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache", ".venv"),
    )


def create_role_sandbox(
    sandbox_base: Path,
    candidate_id: str,
    role: str,
    pinned_repo_dir: Path,
    *,
    spec: Spec | None = None,
    visible_tests_content: str | None = None,
) -> RoleSandbox:
    """Create an isolated per-role sandbox containing ONLY artifacts permitted for that role."""
    role_root = (sandbox_base / candidate_id / role).resolve()
    safe_rmtree(role_root)
    role_root.mkdir(parents=True, exist_ok=True)

    repo_copy = role_root / "repo"
    _copy_clean_repo(pinned_repo_dir, repo_copy)

    allowed: set[str] = {"repo"}
    if role == "cheater":
        if visible_tests_content is None:
            raise ValueError("Cheater sandbox requires visible_tests_content.")
        tests_dir = role_root / "visible_tests"
        tests_dir.mkdir(parents=True, exist_ok=True)
        (tests_dir / "test_feature.py").write_text(
            visible_tests_content, encoding="utf-8", newline="\n"
        )
        allowed.add("visible_tests/test_feature.py")
    else:
        if spec is None:
            raise ValueError(f"Role {role!r} requires spec (instruction.md).")
        (role_root / "instruction.md").write_text(
            spec.instruction_markdown, encoding="utf-8", newline="\n"
        )
        allowed.add("instruction.md")

    return RoleSandbox(
        role_root,
        role,
        repo_dir=repo_copy,
        allowed_artifacts=frozenset(allowed),
    )


def _span_without_long_docstring(
    lines: list[str],
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    max_body_lines: int = 34,
) -> list[tuple[int, int]]:
    """Return verbatim line ranges for signature + body, skipping 6+ line docstrings."""
    start = node.lineno - 1
    end = node.end_lineno or node.lineno
    if (
        len(node.body) > 1
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
        and isinstance(node.body[0].value.value, str)
    ):
        doc_node = node.body[0]
        doc_len = (doc_node.end_lineno or doc_node.lineno) - doc_node.lineno + 1
        if doc_len > 5:
            sig_end = doc_node.lineno - 1
            body_start = node.body[1].lineno - 1
            body_end = min(end, body_start + max_body_lines)
            return [(start, sig_end), (body_start, body_end)]
    return [(start, min(end, start + max_body_lines + 4))]


def _ast_relevant_excerpt(text: str, keywords: set[str], cap: int) -> str:
    """Extract verbatim class/method bodies matching keywords via AST, skipping import headers."""
    lines = text.splitlines()
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return "\n".join(lines[:45])[:cap]

    candidates: list[tuple[int, int, int]] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            seg = "\n".join(lines[node.lineno - 1 : (node.end_lineno or node.lineno)])
            hits = sum(2 for kw in keywords if kw in node.name.lower()) + sum(
                1 for kw in keywords if kw in seg.lower()
            )
            if node.name.startswith("_"):
                hits -= 2
            for s, e in _span_without_long_docstring(lines, node):
                candidates.append((hits, s, e))
        elif isinstance(node, ast.ClassDef):
            cls_start = node.lineno - 1
            first_method_line = next(
                (
                    c.lineno - 1
                    for c in node.body
                    if isinstance(c, (ast.FunctionDef, ast.AsyncFunctionDef))
                ),
                node.end_lineno or node.lineno,
            )
            header_end = min(first_method_line, cls_start + 8)
            cls_name_l = node.name.lower()
            cls_hit = 6 if cls_name_l in keywords else (3 if any(kw in cls_name_l for kw in keywords) else 0)
            if header_end > cls_start:
                candidates.append((cls_hit, cls_start, header_end))
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    end_l = child.end_lineno or child.lineno
                    seg = "\n".join(lines[child.lineno - 1 : end_l])
                    hits = cls_hit + sum(2 for kw in keywords if kw in child.name.lower()) + sum(
                        1 for kw in keywords if kw in seg.lower()
                    )
                    if child.name == "__init__" and cls_hit > 0:
                        hits += 2
                    for s, e in _span_without_long_docstring(lines, child):
                        candidates.append((hits, s, e))

    candidates.sort(key=lambda item: (-item[0], item[1]))
    chosen_ranges: list[tuple[int, int]] = []
    used = 0
    for hits, start, end in candidates:
        if hits <= 0 and chosen_ranges:
            continue
        block_lines = min(end, start + 38)
        if any(s <= start and block_lines <= e for s, e in chosen_ranges):
            continue
        cost = sum(len(lines[i]) + 1 for i in range(start, block_lines)) + 25
        if chosen_ranges and used + cost > cap:
            continue
        chosen_ranges.append((start, block_lines))
        used += cost
        if used >= cap or len(chosen_ranges) >= 10:
            break

    if not chosen_ranges and candidates:
        _, s, e = candidates[0]
        chosen_ranges.append((s, min(e, s + 38)))

    chosen_ranges.sort()
    parts = [f"# Lines {s + 1}-{e}\n" + "\n".join(lines[s:e]) for s, e in chosen_ranges]
    return "\n...\n".join(parts)[:cap]


def select_relevant_repo_context(
    sandbox: RoleSandbox,
    query_text: str,
    *,
    max_total_chars: int = 5600,
    file_cap_chars: int = 2600,
) -> str:
    """Build a compact, query-scored snippet of public repository sources inside a sandbox."""
    all_py = [
        rel
        for rel in sandbox.list_files()
        if rel.endswith(".py")
        and not rel.startswith("repo/tests/")
        and not rel.startswith("generated_tests/")
    ]
    src_py = [rel for rel in all_py if rel.startswith("repo/src/")]
    pool = src_py or [rel for rel in all_py if rel.startswith("repo/")]
    if not pool:
        return "(no Python source files found)"

    stopwords = {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "when",
        "must",
        "should",
        "observable",
        "error",
        "handling",
        "requirements",
        "summary",
        "click",
    }
    keywords = [
        tok
        for tok in dict.fromkeys(re.findall(r"[a-zA-Z_][a-zA-Z0-9_]{2,}", query_text.lower()))
        if tok not in stopwords
    ]
    kw_set = set(keywords)

    scored: list[tuple[int, str, str]] = []
    for rel in pool:
        text = sandbox.read_text(rel)
        name = rel.rsplit("/", 1)[-1]
        stem = name.removesuffix(".py").lower()
        is_private = name.startswith("_") and name != "__init__.py"
        hay = f"{rel.lower()}\n{text.lower()}"
        hits = sum(1 for kw in kw_set if kw in hay)
        score = hits * 10 - (40 if is_private else 0)
        if stem in kw_set or (
            stem == "core"
            and kw_set
            & {"command", "group", "option", "parameter", "argument", "context", "alias", "aliases", "help"}
        ):
            score += 35
        if stem == "types" and kw_set & {"paramtype", "type", "choice", "convert", "parameter", "list"}:
            score += 30
        if stem == "decorators" and kw_set & {"option", "argument", "command", "group", "decorator"}:
            score += 28
        if stem == "exceptions" and kw_set & {"error", "usageerror", "exception", "abort"}:
            score += 20
        if stem == "formatting" and kw_set & {"help", "formatter", "wrap", "usage"}:
            score += 30
        if stem == "shell_completion" and kw_set & {"completion", "complete", "bash", "zsh", "fish", "shell"}:
            score += 30
        if name == "__init__.py":
            score += 12
        scored.append((score, rel, text))

    scored.sort(key=lambda item: (-item[0], item[1]))
    index_line = "Source files: " + ", ".join(rel.removeprefix("repo/") for rel in pool[:30])
    chunks: list[str] = [index_line]
    budget = max(500, max_total_chars - len(index_line))

    for _, rel, text in scored:
        if budget <= 250:
            break
        display_path = rel.removeprefix("repo/")
        cap = min(file_cap_chars, budget - 40)
        excerpt = text if len(text) <= cap else _ast_relevant_excerpt(text, kw_set, cap)
        block = f"### {display_path}\n```python\n{excerpt}\n```"
        if len(block) > budget:
            block = block[:budget]
        chunks.append(block)
        budget -= len(block) + 2

    return "\n\n".join(chunks)


def create_triangulation_sandboxes(
    sandbox_base: Path,
    candidate_id: str,
    pinned_repo_dir: Path,
    spec: Spec,
    n_implementers: int = 3,
) -> dict[str, RoleSandbox]:
    """Provision isolated workspaces for test_writer, oracle, and N implementers."""
    roles = ["test_writer", "oracle", *[f"implementer_{i}" for i in range(1, n_implementers + 1)]]
    return {
        role: create_role_sandbox(
            sandbox_base,
            candidate_id,
            role,
            pinned_repo_dir,
            spec=spec,
        )
        for role in roles
    }
