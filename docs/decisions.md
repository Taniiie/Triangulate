# Architecture & Design Decisions Changelog

## 2026-12-05 — Phase 0: Scaffold & Harbor 0.25.0 Verification

1. **Python 3.12 via `uv` and strict dependency pinning**:
   - `harbor==0.25.0` requires Python `>=3.12`. Local host had Python 3.11 on PATH, so Python 3.12.13 was provisioned via `uv` and enforced in `pyproject.toml`, `Makefile`, and `Dockerfile`.
2. **Harbor 0.25.0 schema verified from package source**:
   - Inspected `harbor==0.25.0` wheel directly (`models/task/config.py`, `models/task/task.py`, `verifier/verifier.py`, `agents/nop.py`, `agents/oracle.py`, `cli/jobs.py`, `lint/task.py`).
   - Confirmed `schema_version = "1.4"`, `/logs/verifier/reward.txt` and `/logs/verifier/reward.json`, `harbor run -p ... -a nop|oracle`, and `harbor lint` rules (`docs/harbor_notes.md`).
3. **LLM Disk Cache Keying for Cross-Provider Replay**:
   - `llm/cache.py` keys prompt hashes on `(model, role, messages, temperature, max_tokens, seed, response_format)` rather than `provider`, while storing `provider` inside the cached payload metadata.
   - Rationale: Responses recorded under `anthropic` or `openai-compatible` can be deterministically replayed in `replay` mode without recomputing different hashes. `replay` fails closed with `ReplayCacheMissError` on any cache miss.
4. **No Hardcoded Model Strings**:
   - `RoleModelConfig.model` is mandatory (`...`) in Pydantic schemas and populated from `config/default.yaml` or `TRIANGULATE_ROLE_MODEL_<ROLE>` environment overrides.
5. **Top-level `adapters/` package**:
   - Kept `adapters/` at repository root as specified in the repo layout (`adapters/click.py`, `zod.py`, `jsoncpp.py`) and configured both `src/triangulate` and `adapters` in `pyproject.toml` so both install cleanly.
6. **Project Ownership & Author Metadata**:
   - All project metadata, documentation, and generated Harbor `[task].authors` default to `Taniya <tanniii3377@gmail.com>`.

## 2026-12-05 — Phase 1: Pin and Build

1. **Strict 40-Character SHA Enforcement**:
   - `RepoConfig.commit` enforces `^[0-9a-fA-F]{40}$` at config validation (short SHAs are rejected immediately). `pin_and_build` additionally verifies `git rev-parse HEAD` matches the 40-char SHA post-checkout.
2. **Unified Subprocess Helper (`repo/runner.py`)**:
   - All `git`, `docker`, `uv`, and `pytest` subprocess calls execute via `run_command(..., shell=False)` with explicit timeouts, UTF-8 capture, and Windows-safe POSIX mount normalization (`docker_mount_arg`).
3. **Fail-Closed Docker Requirement & `--local-dev` Non-Certifiable Fallback**:
   - When Docker is unavailable and `--local-dev` is omitted, `pin_and_build` raises `DockerUnavailableError` instructing the user to install Docker Desktop (WSL2 backend).
   - `--local-dev` runs in an isolated local Python 3.12 venv and marks `SuiteBuildRecord` / SQLite ledger / `evidence/pin_build/suite_record.json` with `mode="local-dev"` and `certifiable=false`. Downstream certification stages (`require_certifiable_suite`) refuse non-Docker builds.
4. **LF Line Endings for Linux Container Compatibility**:
   - Added `.gitattributes` enforcing `eol=lf` on `*.sh`, `*.toml`, `*.py`, `*.md`, `Dockerfile`, and `*.yaml`/`*.yml`, and renormalized the repository.

## 2026-12-05 — Milestone A: Vertical Slice Core Pipeline

1. **BehaviourAxis Canonical Names & Compatibility Aliases**:
   - Normalized `BehaviourAxis` values to `{new_param_type, cross_option_rule, precedence_defaults, help_ux, completion, group_alias}` while accepting Phase 0 config aliases transparently via Pydantic validation.
2. **Per-Role Sandbox Isolation (`agents/sandbox.py`)**:
   - Each role (`test_writer`, `oracle`, `implementer_1..3`, `cheater`) gets an isolated working directory copied without upstream `.git` history so branches/tags/logs never leak, plus path-containment guards raising `SandboxEscapeError` on any cross-role read or traversal.
3. **Harbor 0.25.0 Shared-Mode Task Verification (`packager.py`)**:
   - Coding-repo tasks modify `/app` during `solve.sh` and grade `/app` in `/tests/test.sh` using `verifier.environment_mode = "shared"`. `task.toml` explicitly pins `schema_version = "1.4"`, bakes exact `pytest`/`hypothesis`/`pytest-json-report` versions in `environment/Dockerfile`, and declares `[metadata.harbor.lint] ignore = ["shared-verifier", "root-agent"]`.
4. **Strict Docker-Only Certification Gate (`gates/harbor_gate.py`, `certificate.py`)**:
   - `run_harbor_gate`, `run_flake_gate`, and `build_certificate` call `require_certifiable_suite(build_record)` and fail closed if `mode != "docker"` or `certifiable != True`.

## 2026-12-05 — Milestone B: Hardening Gates, Diversity, and Pipeline Orchestration

1. **Diff-Scoped AST Mutation (`gates/mutation.py`)**:
   - Implemented AST mutators targeting ONLY lines modified in the oracle diff (arithmetic, comparison, boolean operators, `If` negation, integer boundary constants, return values), capped via measured suite runtime (~100 mutants).
   - Threshold failures (`<90%`) trigger `max_test_repair_rounds` Test Writer repairs before failing closed.
2. **Seeded Hypothesis Twins & Cheater Probe (`gates/twins.py`, `gates/cheater.py`)**:
   - Twin tests are AST-verified to use `hypothesis` `@given` + deterministic `@seed(...)` from config and must pass oracle while failing `nop`.
   - Cheater probe runs in an isolated sandbox seeing ONLY visible tests; gate passes iff the cheater fails twin tests.
3. **Greedy Farthest-First Diversity & Resume (`diversity.py`, `pipeline.py`)**:
   - Behaviour fingerprints combine axis, changed files, changed symbols, clause count, and title/summary tokens; greedy max-min selection picks `n_tasks` distinct survivors and exports all rejected/pruned candidates to `evidence/failure_cases.json`.
   - Added thread-safe SQLite ledger locking and `--resume-run` / `--workers` flags on `triangulate run`.

## 2026-12-05 — Milestone C: Static Report, Technical Docs, and Demo Deliverables

1. **Zero-Server Static HTML Dashboard (`src/triangulate/report/renderer.py`, `templates/dashboard.html.j2`)**:
   - All CSS is inlined with zero external CDNs or network requests so `evidence/report/index.html` opens directly via `file://`.
   - Includes a "How to read this certificate" box, certified tasks summary table, expandable raw `certificate.json` per task, relative links to `out/` and `evidence/`, and the full `failure_cases` table.
2. **Demo & Documentation Deliverables**:
   - Updated `docs/technical.md` with observed `.venv` tool versions and declared model configs, updated `README.md` with Docker and PowerShell setup/run commands, and added `scripts/demo.ps1` + updated `Makefile`.
   - Kept `adapters/zod.py` and `adapters/jsoncpp.py` as documented stubs.
