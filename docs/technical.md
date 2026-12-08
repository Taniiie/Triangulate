# Triangulate — Technical Documentation

**Author:** Taniya (`tanniii3377@gmail.com`)  
**Repository:** `https://github.com/Taniiie/Triangulate`

## 1. Architecture Overview
Triangulate is an Eval Assurance coding-task factory that generates Harbor 0.25.x feature-development tasks from a pinned open-source commit (`pallets/click` tag `8.5.1`, full SHA `cf19179e8e2fd54c601378cec9e0d21bb12b6fb1`). Every shipped task must clear 8 fail-closed gates and emits a machine-checkable `certificate.json` plus a static HTML report (`evidence/report/index.html`).

```text
[1/8] pin+build   -> Clone 40-char SHA, build python:3.12-slim image, verify green suite
[2/8] scout       -> tree-sitter symbol graph + coverage.py map -> 10-12 feature proposals
[3/8] novelty     -> git tags/log/changelog + LLM classifier -> drop already-shipped features
[4/8] spec        -> Spec Writer emits R1..Rn clauses; black-box lint rejects leaks
[5/8] blind build -> Isolated per-role sandboxes: Test Writer, Oracle, N=3 Implementers
[6/8] triangulate -> Cross-check tests across Oracle + N=3 Implementers (<=2 amend rounds)
[7/8] harden      -> AST mutation (>=90% on oracle diff) + seeded Hypothesis twins + cheater probe
[8/8] harbor      -> Diversity selection (k=5), Harbor nop=0.0, oracle=1.0, K=3 flakes=0/3, certificate.json
```

## 2. Design Decisions & Assumptions
1. **Blind Triangulation & Real Filesystem Isolation (`src/triangulate/agents/sandbox.py`)**:
   - Each role (`test_writer`, `oracle`, `implementer_1..3`, `cheater`) operates in its own isolated working tree copied without `.git` upstream history.
   - `RoleSandbox.resolve_path` enforces strict containment; cross-role reads or `..` traversals raise `SandboxEscapeError`.
   - `Test Writer` and `Implementers` see only `instruction.md` and the pinned repository, never each other's files or the oracle diff.
2. **Clause-Traced Tests (`src/triangulate/agents/test_writer.py`)**:
   - AST validation ensures every `test_*` function cites exactly one requirement clause (`@pytest.mark.clause("R1")` / `[R1]`) and rejects orphan top-level assertions or multi-clause ambiguity.
3. **LLM Abstraction & Cross-Provider Replay (`src/triangulate/llm/client.py`, `cache.py`)**:
   - All LLM access routes through `LLMClient` with `TRIANGULATE_LLM_PROVIDER` selectable across `replay`, `anthropic`, and `openai-compatible` (Ollama/free endpoints via `OPENAI_BASE_URL`).
   - Prompt hashes use canonical SHA-256 of `(model, role, messages, temperature, max_tokens, seed, response_format)`, allowing runs recorded on live providers to replay deterministically offline in `replay` mode.
4. **Harbor 0.25.0 Compliance & Docker-Only Certification (`docs/harbor_notes.md`, `packager.py`, `gates/harbor_gate.py`)**:
   - Packaged tasks follow `schema_version = "1.4"` `task.toml`, `instruction.md`, `environment/Dockerfile` (pinned dependencies baked in), `solution/solve.sh`, and `tests/test.sh` writing `/logs/verifier/reward.txt`.
   - `require_certifiable_suite` refuses any build with `mode != "docker"` or `certifiable != True` (`--local-dev` runs are explicitly flagged non-certifiable).
5. **Static HTML Dashboard (`src/triangulate/report/renderer.py`)**:
   - Single-file self-contained Jinja2 HTML with inline CSS and zero server or CDN dependencies (`file://` compatible).

## 3. Variation Strategy
- **Implementer Diversification (`config/default.yaml`)**:
  - `implementer_1`: `claude-sonnet-4-5`, `temperature=0.0`, `seed=201`, `prompt_style=minimalist_idiomatic`
  - `implementer_2`: `claude-haiku-4-5`, `temperature=0.2`, `seed=202`, `prompt_style=defensive_explicit`
  - `implementer_3`: `claude-sonnet-4-5`, `temperature=0.4`, `seed=203`, `prompt_style=extensible_protocol`
- **Greedy Behaviour Fingerprint Selection (`src/triangulate/diversity.py`)**:
  - Over-generates proposals (`over_generation = 3`) across 6 axes (`new_param_type`, `cross_option_rule`, `precedence_defaults`, `help_ux`, `completion`, `group_alias`) and greedily selects `k=5` survivors maximizing minimum pairwise fingerprint distance across axis, changed files, changed symbols, clause counts, and summary keywords.

## 4. Declared Tools & Models (Exact Observed Versions)
### Toolchain Versions (Verified in `.venv`)
| Component | Version | Role |
|---|---|---|
| Python | `3.12.13` | Pipeline & target container runtime |
| `uv` | `0.11.1` | Environment provisioning & wheel management |
| `harbor` | `0.25.0` | Task schema validation, lint, `nop`/`oracle` execution |
| `pydantic` / `pydantic-settings` | `2.14.4` / `2.16.4` | Strict schema validation at every boundary |
| `typer` / `rich` | `0.29.3` / `15.0.0` | CLI commands and live gate status output |
| `structlog` | `26.1.0` | Structured console & JSONL pipeline logging |
| `jinja2` | `3.1.6` | Static offline HTML dashboard rendering |
| `httpx` | `0.28.1` | Provider HTTP client (`anthropic`, `openai-compatible`) |
| `tree-sitter` / `tree-sitter-python` | `0.27.0` / `0.25.0` | Python AST symbol graph extraction |
| `coverage` | `7.18.0` | Baseline coverage map for Scout prioritization |
| `pytest` / `pytest-json-report` | `9.2.0` / `1.5.0` | Test runner & structured JSON reports |
| `hypothesis` | `6.170.28` | Seeded property-based twin tests |
| `ruff` / `mypy` | `0.17.6` / `2.4.1` | Lint & strict type checking |

### Declared Models (`config/default.yaml`)
- `scout`: `claude-sonnet-4-5` (`temperature=0.2`, `seed=101`)
- `spec_writer`: `claude-sonnet-4-5` (`temperature=0.1`, `seed=102`)
- `test_writer`: `claude-sonnet-4-5` (`temperature=0.1`, `seed=103`)
- `oracle`: `claude-sonnet-4-5` (`temperature=0.0`, `seed=104`)
- `classifier`: `claude-haiku-4-5` (`temperature=0.0`, `seed=105`)
- `cheater`: `claude-haiku-4-5` (`temperature=0.3`, `seed=106`)
- `implementers`: `[claude-sonnet-4-5@0.0, claude-haiku-4-5@0.2, claude-sonnet-4-5@0.4]`

## 5. Known Limitations & Simplifications
- **Custom AST Mutators vs. `mutmut`**: Implemented focused single-point Python `ast.NodeTransformer` mutators scoped strictly to oracle-diff lines rather than wrapping `mutmut`, making Windows + Docker execution uniform and fast (`<=100` mutants capped by baseline suite runtime).
- **Lightweight Cheater Probe**: Runs a single-shot hardcoded special-casing probe seeing only visible tests rather than a multi-turn iterative exploit agent.
- **Adapter Coverage**: Only `adapters/click.py` is implemented end-to-end; `adapters/zod.py` and `adapters/jsoncpp.py` are documented stubs.
- **Host Prerequisites for Live Certification**: Running unmocked Harbor container certification (`mode="docker"`) requires Docker Desktop (WSL2 backend on Windows) plus an active LLM provider (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, or local Ollama) or populated `.cache/llm/` entries for `replay` mode.
