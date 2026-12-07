"""Phase 3: Black-box Spec Writer emitting numbered clauses R1..Rn and strict leak linter."""

from __future__ import annotations

import re
from typing import Any

from triangulate.llm.cache import LLMMessage
from triangulate.llm.client import LLMClient
from triangulate.llm.json_utils import parse_llm_json
from triangulate.logging_utils import get_logger
from triangulate.schemas import Candidate, Clause, Spec

logger = get_logger(__name__)

_PRIVATE_IDENT_RE = re.compile(r"\b_[a-zA-Z][a-zA-Z0-9_]*\b")
_SOURCE_PATH_RE = re.compile(r"(?:src/|\b[a-zA-Z0-9_]+\.py\b|:\d+\b)")
_TEST_LEAK_RE = re.compile(r"\b(pytest|fail_to_pass|pass_to_pass|unit\s+test|test_[a-zA-Z0-9_]+)\b", re.IGNORECASE)
_IMPL_HINT_RE = re.compile(
    r"\b(subclass\s+ParamType|override\s+convert|edit\s+file|inside\s+function|"
    r"modify\s+class|use\s+a\s+dict|add\s+an\s+if\s+statement|patch\s+method)\b",
    re.IGNORECASE,
)


class SpecLintError(RuntimeError):
    """Raised when generated specification clauses leak internals, tests, or hints."""


def lint_spec(spec: Spec, internal_symbols: set[str] | None = None) -> list[str]:
    """Validate black-box constraints on Spec; return list of violation strings (empty if clean)."""
    violations: list[str] = []
    internals = internal_symbols or set()

    texts_to_check: list[tuple[str, str]] = [
        ("summary", spec.summary),
        ("instruction_markdown", spec.instruction_markdown),
    ]
    for clause in spec.clauses:
        texts_to_check.append((clause.clause_id, clause.text))
        texts_to_check.append((f"{clause.clause_id}.observable", clause.observable_behaviour))
        if clause.error_case:
            texts_to_check.append((f"{clause.clause_id}.error_case", clause.error_case))

    for location, text in texts_to_check:
        if match := _PRIVATE_IDENT_RE.search(text):
            violations.append(f"{location}: references private identifier {match.group(0)!r}")
        if match := _SOURCE_PATH_RE.search(text):
            violations.append(f"{location}: references internal file/line {match.group(0)!r}")
        if match := _TEST_LEAK_RE.search(text):
            violations.append(f"{location}: mentions test terminology {match.group(0)!r}")
        if match := _IMPL_HINT_RE.search(text):
            violations.append(f"{location}: contains implementation hint {match.group(0)!r}")
        for sym in internals:
            if sym and re.search(rf"\b{re.escape(sym)}\b", text):
                violations.append(f"{location}: names internal symbol {sym!r}")

    for clause in spec.clauses:
        if clause.clause_id not in spec.instruction_markdown:
            violations.append(f"{clause.clause_id}: missing from rendered instruction_markdown")

    return violations


def render_instruction_markdown(title: str, summary: str, clauses: list[Clause], out_of_scope: list[str]) -> str:
    """Render clean Harbor instruction.md with numbered requirements R1..Rn."""
    lines = [
        f"# {title}",
        "",
        summary.strip(),
        "",
        "## Requirements",
        "",
    ]
    for clause in clauses:
        line = f"- **{clause.clause_id}**: {clause.text.strip()} (Observable: {clause.observable_behaviour.strip()})"
        if clause.error_case:
            line += f" Error handling: {clause.error_case.strip()}"
        lines.append(line)

    if out_of_scope:
        lines.extend(["", "## Out of Scope", ""])
        lines.extend(f"- {item.strip()}" for item in out_of_scope if item.strip())

    lines.append("")
    return "\n".join(lines)


def _build_spec_from_json(
    candidate: Candidate,
    payload: Any,
    *,
    version: int = 1,
) -> Spec:
    if not isinstance(payload, dict):
        raise SpecLintError("Spec Writer JSON must be an object.")
    raw_clauses = payload.get("clauses")
    if not isinstance(raw_clauses, list) or not raw_clauses:
        raise SpecLintError("Spec Writer JSON must contain a non-empty 'clauses' list.")

    clauses: list[Clause] = []
    for idx, item in enumerate(raw_clauses, start=1):
        if not isinstance(item, dict):
            raise SpecLintError(f"Clause entry #{idx} is not an object.")
        raw_text = re.sub(rf"^R{idx}\s*[:.-]?\s*", "", str(item.get("text", "")).strip())
        clauses.append(
            Clause(
                clause_id=f"R{idx}",
                text=raw_text,
                observable_behaviour=str(item.get("observable_behaviour", "")).strip(),
                error_case=(
                    str(item["error_case"]).strip() if item.get("error_case") else None
                ),
            )
        )

    title = str(payload.get("title") or candidate.title).strip()
    summary = str(payload.get("summary") or candidate.rationale).strip()
    out_of_scope = [str(x).strip() for x in payload.get("out_of_scope", []) if str(x).strip()]
    instruction_md = render_instruction_markdown(title, summary, clauses, out_of_scope)
    return Spec(
        spec_id=f"spec_{candidate.candidate_id}_v{version}",
        candidate_id=candidate.candidate_id,
        title=title,
        summary=summary,
        clauses=clauses,
        out_of_scope=out_of_scope,
        version=version,
        instruction_markdown=instruction_md,
    )


def write_spec(
    llm: LLMClient,
    candidate: Candidate,
    *,
    internal_symbols: set[str] | None = None,
    max_attempts: int = 2,
) -> Spec:
    """Produce numbered clauses R1..Rn for candidate, failing closed if spec lint rejects."""
    last_violations: list[str] = []
    for attempt in range(1, max_attempts + 1):
        feedback = (
            f"\nPrevious draft violated black-box rules: {'; '.join(last_violations)}. Fix all violations."
            if last_violations
            else ""
        )
        system_msg = LLMMessage(
            role="system",
            content=(
                "You are Spec Writer for Triangulate. Write a pure black-box behavioral "
                "specification for the feature as numbered requirements R1..Rn.\n"
                "CRITICAL: You MUST explicitly name the exact PUBLIC API signatures "
                "(exact new class/function/method names, exact parameter/keyword argument names "
                "and defaults on existing decorators/classes, e.g. `click.option(..., group='...')` "
                "or `click.TypedList(item_type, delimiter=',')`, exact CLI flags, exit codes, and "
                "exact error messages) so an independent Test Writer and Implementers agree on the "
                "exact names without guessing.\n"
                "Rules: describe ONLY observable public CLI/API behaviour and error cases. "
                "NEVER mention internal/private symbols (_names), source file paths (.py), "
                "implementation hints, or tests.\n"
                "Return JSON ONLY: {\"title\": str, \"summary\": str, \"clauses\": "
                "[{\"text\": str, \"observable_behaviour\": str, \"error_case\": str|null}], "
                "\"out_of_scope\": [str]}."
            ),
        )
        user_msg = LLMMessage(
            role="user",
            content=(
                f"Feature title: {candidate.title}\n"
                f"Behaviour axis: {candidate.behaviour_axis.value}\n"
                f"Rationale: {candidate.rationale}\n"
                f"Public extension context: {', '.join(candidate.extension_points)}\n"
                f"Attempt: {attempt}{feedback}"
            ),
        )
        resp = llm.complete("spec_writer", [system_msg, user_msg], response_format="json")
        try:
            payload = parse_llm_json(resp.content)
            spec = _build_spec_from_json(candidate, payload, version=1)
        except (ValueError, SpecLintError) as exc:
            last_violations = [f"JSON/schema error: {exc}"]
            logger.warning("spec_json_rejected_attempt", attempt=attempt, error=str(exc))
            continue
        violations = lint_spec(spec, internal_symbols=internal_symbols)
        if not violations:
            return spec
        last_violations = violations
        logger.warning("spec_lint_rejected_attempt", attempt=attempt, violations=violations)

    raise SpecLintError(
        f"Spec Writer failed lint after {max_attempts} attempts: {'; '.join(last_violations)}"
    )


def amend_spec(
    llm: LLMClient,
    spec: Spec,
    candidate: Candidate,
    disagreement_summary: str,
    *,
    internal_symbols: set[str] | None = None,
) -> Spec:
    """Clarify an ambiguous spec after triangulation disagreement without leaking solutions."""
    system_msg = LLMMessage(
        role="system",
        content=(
            "You are Spec Writer amending an ambiguous specification after independent "
            "implementations disagreed. Clarify all ambiguous public API names, exact keyword "
            "argument/parameter names, default values, CLI flags, exit codes, and error templates "
            "via observable black-box rules R1..Rn ONLY. NEVER mention private symbols (_names), "
            "source file paths (.py), implementation hints, or tests.\n"
            "Return JSON ONLY with title, summary, clauses, out_of_scope."
        ),
    )
    user_msg = LLMMessage(
        role="user",
        content=(
            f"Current instruction.md:\n{spec.instruction_markdown}\n\n"
            f"Observed ambiguity summary:\n{disagreement_summary}\n"
        ),
    )
    resp = llm.complete("spec_writer", [system_msg, user_msg], response_format="json")
    payload = parse_llm_json(resp.content)
    amended = _build_spec_from_json(candidate, payload, version=spec.version + 1)
    violations = lint_spec(amended, internal_symbols=internal_symbols)
    if violations:
        raise SpecLintError(f"Amended spec failed lint: {'; '.join(violations)}")
    return amended
