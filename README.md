<div align="center">

# Triangulate

**An Eval Assurance Factory for Manufacturing Verified, Contamination-Free AI Coding Tasks**

[![Python 3.12+](https://img.shields.io/badge/python-3.12+-3776AB?logo=python&logoColor=white)](https://www.python.org/downloads/)
[![Harbor 0.25.0](https://img.shields.io/badge/Harbor-0.25.0-0F766E)](docs/harbor_notes.md)
[![Typed with mypy](https://img.shields.io/badge/mypy-strict-blue)](pyproject.toml)
[![Linted with Ruff](https://img.shields.io/badge/ruff-checked-D7FF64?logo=ruff&logoColor=black)](pyproject.toml)
[![Zero-Server Report](https://img.shields.io/badge/dashboard-static%20HTML-1E293B)](src/triangulate/report/renderer.py)

*Pin a commit. Synthesize specs & tests in blind sandboxes. Cross-verify across independent models. Harden with diff-scoped AST mutations, Hypothesis twins & cheater probes. Ship only tasks backed by a machine-checkable **Validity Certificate**.*

[Quickstart](#quickstart) • [How Blind Triangulation Works](#how-blind-triangulation-works) • [Quality Gates](#the-8-stage-pipeline) • [CLI Reference](#cli-reference) • [Providers & Configuration](#llm-providers--configuration) • [Architecture](#architecture--extending)

</div>

---

## Why Triangulate Exists

AI coding benchmarks routinely fail in five ways that inflate scores or unfairly punish capable agents:

| Benchmark Failure Mode | What Breaks in Practice | How Triangulate Eliminates It | Certificate Field |
|---|---|---|---|
| **Training Data Contamination** | Tasks mirror already-shipped features or leaked upstream PRs. | Pins an exact **40-char commit SHA**, inspects `git tags`, `git log`, changelog & `HEAD` symbols, plus LLM novelty classification. | `novelty_verified: true` |
| **Ambiguous Specifications** | Two valid interpretations exist; grading tests pick one silently. | **Blind Triangulation**: Spec Writer, Test Writer, and $N=3$ diverse Implementers work in isolated sandboxes with no cross-visibility. Disagreements trigger spec amendments or discard. | `solutions_agree: "3/3"` |
| **Over-Strict & Untraced Tests** | Hidden assertions reject valid solutions for unstated internal details. | Black-box spec linter bans internal symbol leaks; every test must AST-cite one clause `R1..Rn` from `instruction.md`. | `spec_clauses: [...]` |
| **Weak Suites & Reward Hacking** | Agents hardcode constants to pass visible tests without solving the spec. | Diff-scoped **AST mutation testing** ($\ge 90\%$ kill rate), seeded **Hypothesis twin tests**, and an adversarial **Cheater Probe** tested against twin checks. | `mutants_killed_pct`, `twin_tests_pass`, `cheater_failed` |
| **Broken / Flaky Task Packages** | Tasks auto-pass unpatched, fail oracle, or flake nondeterministically. | Real **Harbor 0.25.0** containerized verification: `nop` (`0.0`), `oracle` (`1.0`), plus $K=3$ flake reruns with zero tolerated variance. | `nop: 0.0`, `oracle: 1.0`, `flakes: "0/3"` |

> **Core Guarantee:** Every shipped Harbor task package in `out/` is backed by machine-verified evidence in `certificate.json` and rendered into an offline `file://`-compatible HTML dashboard (`evidence/report/index.html`). Rejected candidates are never hidden — they are preserved in `evidence/failure_cases.json` for full auditability.

---

## How Blind Triangulation Works

```mermaid
flowchart LR
    Repo["Pinned Git Commit<br/>(40-char SHA + Docker Green Suite)"] --> Intel["Repo Intel<br/>Tree-sitter Graph + coverage.py"]
    Intel --> Scout["Repo Scout<br/>6 Feature Axes"]
    Scout --> Novelty["Novelty Gate<br/>Drop Upstream Features"]
    Novelty --> Spec["Spec Writer<br/>R1..Rn Black-Box Clauses"]

    Spec -->|"instruction.md only"| TW["Test Writer Sandbox<br/>(Clause-Traced Tests)"]
    Spec -->|"instruction.md only"| Oracle["Oracle Sandbox<br/>(Reference Patch)"]
    Spec -->|"instruction.md only"| Imp["N=3 Implementers<br/>(Distinct Models / Temps)"]

    TW --> Tri{"Blind Triangulation<br/>Oracle + N Implementers Agree?"}
    Oracle --> Tri
    Imp --> Tri

    Tri -->|"Disagree (<=2 rounds)"| Amend["Classify & Amend Spec<br/>or Discard to Failure Ledger"]
    Amend --> Spec
    Tri -->|"Full Agreement"| Harden["Hardening Gate<br/>AST Mutation >=90% +<br/>Hypothesis Twins + Cheater Probe"]
    Harden --> Div["Farthest-First Diversity<br/>Select Top-K Substantive Tasks"]
    Div --> Harbor["Harbor 0.25.0 Gate<br/>nop=0.0 | oracle=1.0 | K=3 Flakes=0/3"]
    Harbor --> Ship["out/task_01..k + certificate.json<br/>+ Static HTML Dashboard"]
```

### Real Workspace Isolation (`RoleSandbox`)
- Each role (`test_writer`, `oracle`, `implementer_1..3`, `cheater`) operates in its own working copy stripped of `.git` history so upstream commits, tags, or sibling patches cannot leak.
- Path traversal (`..`) and cross-sandbox reads are blocked and fail with `SandboxEscapeError`, verified in [`tests/test_spec_and_sandbox.py`](tests/test_spec_and_sandbox.py).
- **Fail-Closed Certification:** `--local-dev` lets contributors run baseline builds without Docker (`mode="local-dev"`, `certifiable=false`), and Harbor certification gates explicitly refuse any non-Docker record.

---

## Quickstart

### Prerequisites
- **Python 3.12+** (managed effortlessly via [`uv`](https://docs.astral.sh/uv/))
- **Docker Engine / Docker Desktop** (required for certifiable baseline builds and Harbor 0.25.0 container runs)
- **An LLM Provider** (Anthropic Claude, OpenAI-compatible API such as Groq / OpenAI / vLLM / local Ollama, or cached `replay` mode)

### 1. Clone & Install
```bash
git clone https://github.com/Taniiie/Triangulate.git
cd Triangulate

uv venv --python 3.12 .venv
# Linux / macOS:
uv pip install --python .venv/bin/python -e ".[dev]"
# Windows PowerShell:
uv pip install --python .venv\Scripts\python.exe -e ".[dev]"
```

Or simply use Make (Linux/macOS/WSL):
```bash
make setup
make check   # runs ruff, mypy --strict, and pytest
```

### 2. Configure `.env`
Copy [`.env.example`](.env.example) to `.env` (automatically loaded on CLI startup; real process environment variables take precedence):

```env
# Pick one: replay | anthropic | openai-compatible
TRIANGULATE_LLM_PROVIDER=openai-compatible

# Example A: Groq / OpenAI / vLLM / Ollama (openai-compatible)
OPENAI_BASE_URL=https://api.groq.com/openai/v1
OPENAI_API_KEY=your-api-key-here

# Example B: Anthropic
# TRIANGULATE_LLM_PROVIDER=anthropic
# ANTHROPIC_API_KEY=your-api-key-here
```

Per-role models are configured declaratively in [`config/default.yaml`](config/default.yaml) and can be overridden in `.env` with `TRIANGULATE_ROLE_MODEL_<ROLE>` (e.g., `TRIANGULATE_ROLE_MODEL_SCOUT`, `TRIANGULATE_ROLE_MODEL_IMPLEMENTER_1..3`) — **zero model names are hardcoded in Python**.

### 3. Run the Factory
**Smoke test (1 certified task):**
```bash
triangulate run --repo click --commit cf19179e8e2fd54c601378cec9e0d21bb12b6fb1 --tasks 1 --workers 1
```

**Full 5-task run + static dashboard:**
```bash
triangulate run --repo click --commit cf19179e8e2fd54c601378cec9e0d21bb12b6fb1 --tasks 5 --workers 2
triangulate report
```

**Windows PowerShell one-command demo:**
```powershell
.\scripts\demo.ps1
```

**Dockerized execution (zero local Python install needed):**
```bash
docker build -t triangulate:latest .
docker run --rm \
  --env-file .env \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v $(pwd)/out:/workspace/out \
  -v $(pwd)/evidence:/workspace/evidence \
  triangulate:latest run --repo click --commit cf19179e8e2fd54c601378cec9e0d21bb12b6fb1 --tasks 5
```

---

## The 8-Stage Pipeline

Every run executes deterministically with a config seed (`seed: 42` in [`config/default.yaml`](config/default.yaml)), caches every LLM prompt/response to `.cache/llm/` by canonical SHA-256 hash, and persists all stage transitions to `evidence/ledger.sqlite3` so interrupted runs resume cleanly with `--resume-run`:

1. **`[1/8] pin+build`** — Checks out the full 40-character SHA, verifies `git rev-parse HEAD`, builds a CPU-capped `python:3.12-slim` image, runs the baseline pytest suite inside Docker, and records exact test counts. Fails closed on any non-green baseline.
2. **`[2/8] scout`** — Builds a `tree-sitter` symbol graph + `coverage.py` line map and proposes candidate features distributed across 6 behavioural axes: `new_param_type`, `cross_option_rule`, `precedence_defaults`, `help_ux`, `completion`, and `group_alias` (dropping bug fixes).
3. **`[3/8] novelty`** — Checks `git tag`, `git log` after base commit, changelog files, and upstream symbols, followed by classifier vetting to eliminate already-shipped features.
4. **`[4/8] spec`** — Generates black-box requirements `R1..Rn` and runs an automated lint rejecting internal/private symbol leaks or implementation hints.
5. **`[5/8] blind build`** — Spawns isolated sandboxes (`test_writer`, `oracle`, `implementer_1..3`). Verifies via AST inspection that every `test_*` function cites exactly one `R1..Rn` clause and rejects orphan tests.
6. **`[6/8] triangulate`** — Executes tests + regression checks across the oracle and all 3 blind implementers. Disagreements are triaged (`spec_ambiguous`, `test_over_strict`, `solution_wrong`) for up to `max_spec_amend_rounds=2` repairs before discarding.
7. **`[7/8] harden`** — Injects single-point AST mutations scoped strictly to lines changed in the oracle diff (requiring $\ge 90\%$ killed, with bounded test-repair loops), adds seeded `@given` / `@seed(...)` Hypothesis twin tests, and runs an adversarial cheater probe seeing only visible tests (must fail twins).
8. **`[8/8] harbor`** — Applies greedy farthest-first selection on behavioural fingerprints to pick `n_tasks` maximally distinct survivors, packages valid Harbor `0.25.0` directories (`schema_version = "1.4"`), runs Harbor `nop` (`0.0`) and `oracle` (`1.0`) plus `K=3` flake checks in Docker, emits `certificate.json`, and builds `evidence/report/index.html`.

---

## Output Artifacts & Validity Certificate

A completed run emits:

```text
out/
├── task_01/
│   ├── task.toml               # Harbor 0.25.0 schema_version = "1.4"
│   ├── instruction.md          # Numbered black-box clauses R1..Rn
│   ├── certificate.json        # Machine-checkable Validity Certificate
│   ├── environment/Dockerfile  # Pinned Python 3.12 environment at base SHA
│   ├── solution/solve.sh       # Hidden oracle patch
│   └── tests/
│       ├── test.sh             # Writes /logs/verifier/reward.txt (1 / 0)
│       └── test_outputs.py     # Clause-traced pytest + seeded Hypothesis twins
└── ...task_05/

evidence/
├── ledger.sqlite3              # Resumable SQLite audit trail across all runs
├── failure_cases.json          # Every rejected candidate + gate + failure reason
├── pin_build/                  # Raw pytest JSON/JUnit reports & container logs
└── report/index.html           # Zero-server offline HTML dashboard (file://)
```

### Validity Certificate Schema (`certificate.json`)
Every field in `certificate.json` is populated directly from [`src/triangulate/schemas.py`](src/triangulate/schemas.py) (`Certificate`):

```json
{
  "task_id": "task_01",
  "repo": "click",
  "base_commit": "cf19179e8e2fd54c601378cec9e0d21bb12b6fb1",
  "nop": 0.0,
  "oracle": 1.0,
  "solutions_agree": "3/3",
  "mutants_killed_pct": 94.5,
  "twin_tests_pass": true,
  "cheater_failed": true,
  "flakes": "0/3",
  "novelty_verified": true,
  "spec_clauses": ["R1", "R2", "R3"],
  "generated_at": "2026-12-05T00:00:00Z",
  "tool_versions": {"harbor": "0.25.0", "python": "3.12.13"},
  "models_declared": {"scout": "...", "implementers": ["..."]}
}
```
*(Illustrative schema structure showing validated types and passing thresholds; actual numbers are never fabricated and come exclusively from real gate runs.)*

---

## CLI Reference

| Command | Description | Key Options |
|---|---|---|
| `triangulate run` | Execute the 8-stage task factory | `--repo`, `--commit`, `--tasks`, `--workers`, `--provider`, `--seed`, `--config/-c`, `--resume-run`, `--local-dev`, `--dry-run` |
| `triangulate validate <dir>` | Verify Harbor `0.25.x` layout & lint rules | `--strict-lint / --no-strict-lint` |
| `triangulate report` | Render static HTML dashboard (`file://`) | `--run-id`, `--output/-o`, `--config/-c` |
| `triangulate clean` | Remove workspace scratch dirs (`.work/`) | `--all` (also removes `out/`, `evidence/`, `.cache/llm/`), `--config/-c` |

---

## LLM Providers & Configuration

All model calls pass through a single gateway ([`src/triangulate/llm/client.py`](src/triangulate/llm/client.py)) with automatic `.env` loading, exponential backoff retries on `429`/`5xx`, `<think>` stripping for reasoning models, and disk caching ([`src/triangulate/llm/cache.py`](src/triangulate/llm/cache.py)):

| `TRIANGULATE_LLM_PROVIDER` | Required Variables | Best For |
|---|---|---|
| `anthropic` | `ANTHROPIC_API_KEY` (optional `ANTHROPIC_BASE_URL`) | Direct Claude API execution |
| `openai-compatible` | `OPENAI_BASE_URL`, `OPENAI_API_KEY` | Groq, OpenAI, OpenRouter, vLLM, LM Studio, or local Ollama (`http://localhost:11434/v1`) |
| `replay` | Populated `.cache/llm/` directory | Deterministic offline CI & reproducible zero-cost re-runs (fails closed on cache miss) |

Because prompt hashes key on `(model, role, messages, temperature, max_tokens, seed, response_format)` rather than `provider`, traces captured live on Anthropic or Groq replay byte-for-byte offline under `TRIANGULATE_LLM_PROVIDER=replay`.

---

## Architecture & Extending

```text
src/triangulate/
├── config.py, schemas.py, ledger.py, cli.py, pipeline.py
├── llm/        -> client.py, cache.py, json_utils.py
├── repo/       -> runner.py, pin.py, intel.py
├── agents/     -> sandbox.py, scout.py, spec_writer.py, test_writer.py, implementer.py
├── gates/      -> novelty.py, triangulate.py, mutation.py, twins.py, cheater.py, harbor_gate.py, flake.py
├── packager.py, diversity.py, certificate.py
└── report/     -> renderer.py + templates/dashboard.html.j2

adapters/
├── base.py     -> RepoAdapter interface
├── click.py    -> Full Python / pytest adapter (pallets/click)
├── zod.py      -> TypeScript / Zod adapter stub (community-ready)
└── jsoncpp.py  -> C++ / CMake adapter stub (community-ready)
```

### Adding Support for Another Repository or Language
Implement the [`RepoAdapter`](adapters/base.py) interface in `adapters/<your_repo>.py` defining image build instructions, test runner command, parser hooks, and packaging metadata. [`adapters/zod.py`](adapters/zod.py) and [`adapters/jsoncpp.py`](adapters/jsoncpp.py) ship as clean extension scaffolds.

---

## Development & Contributing

Run the full quality suite locally:
```bash
.venv/bin/python -m ruff check src adapters tests
.venv/bin/python -m mypy src adapters tests
.venv/bin/python -m pytest -v
```

Real Docker container integration tests are marked `@pytest.mark.docker` (`pytest -m docker`) and skip cleanly when a Docker daemon is unavailable.

---

## Further Reading

- **[Technical Architecture & Exact Toolchain Versions](docs/technical.md)** — pipeline invariants, AST mutation scoping, diversity fingerprinting, and declared versions.
- **[Harbor 0.25.0 Verification Notes](docs/harbor_notes.md)** — schema `1.4` rules, `shared` vs `separate` verifier modes, and `/logs/verifier/reward.txt` contract verified directly against `harbor==0.25.0`.
- **[Design Decisions Log](docs/decisions.md)** — chronological trade-offs, fail-closed guarantees, and known simplifications.
- **[PowerShell Demo Script](scripts/demo.ps1)** — Windows end-to-end launcher.

---

<div align="center">

Built by **Taniya** (`tanniii3377@gmail.com`) • [GitHub Repository](https://github.com/Taniiie/Triangulate)

</div>
