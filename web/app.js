const PIPELINE_STAGES = [
  {
    num: "[1/8]",
    name: "Pin + Build",
    module: "src/triangulate/repo/pin.py",
    summary: "Clones the target repo at an exact 40-character SHA, verifies git rev-parse HEAD, builds a CPU-capped python:3.12-slim Docker image, and runs the baseline test suite.",
    invariants: [
      "Rejects short SHAs at config validation (^[0-9a-fA-F]{40}$).",
      "Fails closed on any red baseline test or error.",
      "--local-dev marks build certifiable=false so Harbor gates refuse uncertified runs."
    ],
    observed: "pallets/click @ cf19179e8e2f: 2,351 passed, 0 failed, 107 skipped, 1 xfailed in 16.18s."
  },
  {
    num: "[2/8]",
    name: "Repo Scout",
    module: "src/triangulate/agents/scout.py",
    summary: "Extracts a tree-sitter Python symbol graph and coverage.py map, then proposes 10-12+ new user-facing features anchored at public extension points across 6 behavioural axes.",
    invariants: [
      "Automatically drops bug-fix / hotfix proposals.",
      "Bans private underscore internal helpers (._internal).",
      "Enforces broad coverage across 6 behavioural axes."
    ],
    observed: "210 proposals generated across 6 axes (34 unique feature concepts including Parameter Validation, Command Aliases, JSON Config Source)."
  },
  {
    num: "[3/8]",
    name: "Novelty Gate",
    module: "src/triangulate/gates/novelty.py",
    summary: "Checks post-base git tags, upstream commits, CHANGES.md, and git grep on HEAD, followed by an LLM classifier to eliminate features already shipped upstream.",
    invariants: [
      "Deterministic upstream text search + classifier vetting.",
      "Contaminated or already-shipped ideas are dropped and logged to failure_cases.json.",
      "Prevents training-data leakage from newer Click releases."
    ],
    observed: "108 novelty passes, 46 already-shipped drops (e.g., Custom Help Formatter, StreamMixer, FileError contextual messaging)."
  },
  {
    num: "[4/8]",
    name: "Spec Writer",
    module: "src/triangulate/agents/spec_writer.py",
    summary: "Synthesizes numbered black-box requirements R1..Rn and Out-of-Scope boundaries, then runs an automated black-box spec linter.",
    invariants: [
      "Rejects private symbol leaks and implementation-detail hints.",
      "Requires sequential clause IDs R1..Rn with observable behaviour and error cases.",
      "Only instruction.md crosses into blind build sandboxes."
    ],
    observed: "Generated multi-clause specs such as Dynamic Parameter Validation (R1..R4) and Command Aliases (R1..R4)."
  },
  {
    num: "[5/8]",
    name: "Blind Build",
    module: "src/triangulate/agents/sandbox.py",
    summary: "Creates isolated RoleSandbox working trees (stripped of .git history) for Test Writer, Oracle, and N=3 independent Implementers.",
    invariants: [
      "Path traversal (..) and cross-sandbox reads raise SandboxEscapeError.",
      "AST audit ensures every test_* cites exactly one clause @pytest.mark.clause('Ri').",
      "Orphan top-level assertions and multi-clause tests are rejected."
    ],
    observed: "Verified by unit tests in tests/test_spec_and_sandbox.py with strict sandbox containment."
  },
  {
    num: "[6/8]",
    name: "Triangulate",
    module: "src/triangulate/gates/triangulate.py",
    summary: "Executes generated tests and regression checks across Oracle + 3 Implementers. Disagreements trigger triage (spec_ambiguous, test_over_strict, solution_wrong) for up to 2 rounds.",
    invariants: [
      "Requires full agreement across Oracle + 3 diverse implementers (3/3).",
      "Amends spec or repairs tests strictly within max_spec_amend_rounds=2.",
      "Unresolved ambiguity is discarded to the Failure Ledger."
    ],
    observed: "Real r1..r3 Agreement Matrices captured for cand_01 and cand_02 in evidence/."
  },
  {
    num: "[7/8]",
    name: "Hardening Gates",
    module: "src/triangulate/gates/mutation.py",
    summary: "Injects single-point AST mutations scoped strictly to oracle-diff lines (>=90% kill rate), generates seeded Hypothesis twin tests, and probes with an adversarial Cheater.",
    invariants: [
      "AST mutators touch ONLY lines modified in oracle.patch.",
      "Hypothesis twins must use @given + deterministic @seed(...) and pass oracle while failing nop.",
      "Cheater Probe sees only visible tests and MUST fail the twin tests."
    ],
    observed: "Verified end-to-end across mutation, twins, and cheater unit tests."
  },
  {
    num: "[8/8]",
    name: "Harbor 0.25.0",
    module: "src/triangulate/gates/harbor_gate.py",
    summary: "Selects top-K diverse survivors via greedy farthest-first distance on behavioural fingerprints, packages Harbor schema v1.4 directories, and verifies nop=0.0, oracle=1.0, and K=3 flakes=0/3.",
    invariants: [
      "Refuses any non-Docker build (require_certifiable_suite).",
      "Runs Harbor lint + nop + oracle + 3 deterministic flake reruns.",
      "Emits machine-checkable certificate.json + offline HTML report."
    ],
    observed: "Harbor 0.25.0 layout & lint rules verified in tests; live Docker certification runs when Docker daemon is attached."
  }
];

function escapeHtml(text) {
  return String(text ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function statusBadge(status) {
  const s = String(status || "").toLowerCase();
  if (s.includes("pass") || s === "completed" || s === "certified") {
    return `<span class="badge badge-pass">${escapeHtml(status)}</span>`;
  }
  if (s.includes("fail") || s.includes("drop") || s === "error") {
    return `<span class="badge badge-fail">${escapeHtml(status)}</span>`;
  }
  return `<span class="badge badge-warn">${escapeHtml(status)}</span>`;
}

function renderPipeline() {
  const rail = document.getElementById("pipeline-rail");
  const detail = document.getElementById("stage-detail");
  let activeIdx = 0;

  function draw() {
    rail.innerHTML = PIPELINE_STAGES.map(
      (st, idx) => `
      <button class="stage-btn ${idx === activeIdx ? "active" : ""}" data-idx="${idx}">
        <span class="stage-num">${escapeHtml(st.num)}</span>
        <span class="stage-name">${escapeHtml(st.name)}</span>
      </button>`
    ).join("");

    const cur = PIPELINE_STAGES[activeIdx];
    detail.innerHTML = `
      <div>
        <div class="pill-row" style="margin-bottom:0.5rem;">
          <span class="pill pill-accent">${escapeHtml(cur.num)} ${escapeHtml(cur.name)}</span>
          <span class="pill">${escapeHtml(cur.module)}</span>
        </div>
        <h3>${escapeHtml(cur.name)}</h3>
        <p>${escapeHtml(cur.summary)}</p>
        <div class="callout" style="margin-bottom:0;">
          <strong>Observed Project Telemetry:</strong> ${escapeHtml(cur.observed)}
        </div>
      </div>
      <div>
        <strong style="display:block;font-size:0.86rem;margin-bottom:0.55rem;color:var(--muted);text-transform:uppercase;letter-spacing:0.05em;">Fail-Closed Invariants</strong>
        <ul class="kv-list">
          ${cur.invariants.map((inv) => `<li>${escapeHtml(inv)}</li>`).join("")}
        </ul>
      </div>`;

    rail.querySelectorAll(".stage-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        activeIdx = Number(btn.dataset.idx);
        draw();
      });
    });
  }

  draw();
}

function renderBars(containerId, countsObj) {
  const el = document.getElementById(containerId);
  const entries = Object.entries(countsObj || {});
  const maxVal = Math.max(1, ...entries.map(([, v]) => v));
  el.innerHTML = entries
    .map(
      ([label, val]) => `
      <div class="bar-row">
        <code>${escapeHtml(label)}</code>
        <div class="bar-track"><div class="bar-fill" style="width:${Math.round((val / maxVal) * 100)}%"></div></div>
        <strong style="text-align:right;font-family:var(--mono);">${val}</strong>
      </div>`
    )
    .join("");
}

function setupTabs() {
  const buttons = document.querySelectorAll(".tab-btn");
  const panels = document.querySelectorAll(".tab-panel");
  buttons.forEach((btn) => {
    btn.addEventListener("click", () => {
      buttons.forEach((b) => b.classList.remove("active"));
      panels.forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      document.getElementById(btn.dataset.tab).classList.add("active");
    });
  });
}

function renderDashboard(data) {
  if (data.suite_record) {
    document.getElementById("kpi-baseline").textContent = `${data.suite_record.passed.toLocaleString()} passed`;
    document.getElementById("kpi-baseline-meta").textContent =
      `${data.suite_record.failed} failed • ${data.suite_record.skipped} skipped • ${data.suite_record.duration_sec.toFixed(1)}s`;
  }
  document.getElementById("kpi-runs").textContent = String(data.summary.total_runs);
  document.getElementById("kpi-cands").textContent = String(data.summary.total_candidates);
  document.getElementById("kpi-cands-meta").textContent = `${data.summary.unique_proposals} unique features across 6 axes`;
  document.getElementById("kpi-failures").textContent = String(data.summary.total_failures);
  document.getElementById("featured-run-badge").textContent = `Run: ${data.featured_run_id}`;
  document.getElementById("failure-tab-count").textContent = String(data.failure_cases.length);

  renderBars("axis-bars", data.summary.axis_counts);
  renderBars("failure-bars", data.summary.failure_stage_counts);

  // Candidates table
  const candsBody = document.getElementById("candidates-tbody");
  candsBody.innerHTML = data.featured_candidates
    .map((c) => {
      const gateReason = c.latest_gate ? c.latest_gate.reason : "Pending downstream gate";
      const ext = (c.extension_points || []).map((e) => `<code>${escapeHtml(e)}</code>`).join(", ");
      return `
        <tr>
          <td><code>${escapeHtml(c.candidate_id)}</code></td>
          <td><strong>${escapeHtml(c.title)}</strong><br><span style="color:var(--muted);font-size:0.82rem;">${escapeHtml(c.rationale)}</span></td>
          <td><code>${escapeHtml(c.behaviour_axis)}</code></td>
          <td>${ext}</td>
          <td>${statusBadge(c.status)}</td>
          <td style="font-size:0.83rem;color:var(--muted);">${escapeHtml(gateReason)}</td>
        </tr>`;
    })
    .join("");

  // Blind triangulation & specs viewer
  let activeCid = "cand_01";
  let activeRoundIdx = 0;

  function drawTriangulation() {
    const specViewer = document.getElementById("spec-viewer");
    specViewer.textContent = data.specs[activeCid] || "No specification captured for this candidate.";

    const rounds = data.agreement_matrices[activeCid] || [];
    const roundSelector = document.getElementById("tri-round-selector");
    roundSelector.innerHTML = rounds
      .map(
        (r, idx) =>
          `<button class="filter-chip ${idx === activeRoundIdx ? "active" : ""}" data-ridx="${idx}">Round ${r.round_num}</button>`
      )
      .join("");

    roundSelector.querySelectorAll(".filter-chip").forEach((btn) => {
      btn.addEventListener("click", () => {
        activeRoundIdx = Number(btn.dataset.ridx);
        drawTriangulation();
      });
    });

    const matrix = rounds[activeRoundIdx];
    const metaEl = document.getElementById("matrix-meta");
    const gridEl = document.getElementById("matrix-grid");
    if (!matrix) {
      metaEl.innerHTML = "<p>No agreement matrix recorded.</p>";
      gridEl.innerHTML = "";
      return;
    }

    metaEl.innerHTML = `
      <div class="callout" style="margin-bottom:0.75rem;">
        <div><strong>Agreement:</strong> <code>${escapeHtml(matrix.implementers_agree)}</code> &nbsp;|&nbsp;
        <strong>Triage Classification:</strong> ${statusBadge(matrix.classification || "pending")}</div>
        <div style="margin-top:0.35rem;font-size:0.83rem;">${escapeHtml(matrix.classification_reason || "")}</div>
      </div>`;

    gridEl.innerHTML = (matrix.solutions || [])
      .map(
        (sol) => `
        <div class="matrix-card">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:0.4rem;">
            <code><strong>${escapeHtml(sol.role)}</strong></code>
            ${statusBadge(sol.passed_all ? "pass" : "fail")}
          </div>
          <div style="font-size:0.82rem;color:var(--muted);">
            Patch applied: <code>${String(sol.patch_applied)}</code><br>
            F2P tests: <code>${sol.fail_to_pass_passed}/${sol.fail_to_pass_total}</code><br>
            P2P regression: <code>${String(sol.pass_to_pass_passed)}</code>
          </div>
        </div>`
      )
      .join("");
  }

  document.querySelectorAll("#tri-cand-selector .filter-chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#tri-cand-selector .filter-chip").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      activeCid = btn.dataset.cid;
      activeRoundIdx = 0;
      drawTriangulation();
    });
  });
  drawTriangulation();

  // Failure ledger table with filters
  let stageFilter = "all";
  let searchQuery = "";

  function drawFailures() {
    const tbody = document.getElementById("failures-tbody");
    const filtered = data.failure_cases.filter((fc) => {
      const stageOk = stageFilter === "all" || fc.stage === stageFilter;
      const hay = `${fc.candidate_id} ${fc.stage} ${fc.reason}`.toLowerCase();
      const qOk = !searchQuery || hay.includes(searchQuery.toLowerCase());
      return stageOk && qOk;
    });
    tbody.innerHTML = filtered
      .map(
        (fc) => `
        <tr>
          <td><code>${escapeHtml(fc.candidate_id)}</code></td>
          <td>${statusBadge(fc.stage)}</td>
          <td style="font-size:0.84rem;">${escapeHtml(fc.reason)}</td>
          <td><code>${escapeHtml(String(fc.created_at || "").slice(0, 19).replace("T", " "))}</code></td>
        </tr>`
      )
      .join("");
  }

  document.querySelectorAll("#failure-stage-filters .filter-chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#failure-stage-filters .filter-chip").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      stageFilter = btn.dataset.stage;
      drawFailures();
    });
  });

  document.getElementById("failure-search").addEventListener("input", (e) => {
    searchQuery = e.target.value;
    drawFailures();
  });
  drawFailures();

  // Runs table
  document.getElementById("runs-tbody").innerHTML = data.recent_runs
    .map(
      (r) => `
      <tr>
        <td><code>${escapeHtml(r.run_id)}</code></td>
        <td><code>${escapeHtml(r.repo_name)}</code></td>
        <td><code>${escapeHtml(r.provider)}</code></td>
        <td>${statusBadge(r.status)}</td>
        <td>${r.candidate_count}</td>
        <td>${r.gate_count}</td>
        <td>${r.failure_count}</td>
        <td><code>${escapeHtml(String(r.started_at || "").slice(0, 19).replace("T", " "))}</code></td>
      </tr>`
    )
    .join("");
}

function setupCopyButton() {
  const btn = document.getElementById("copy-cli-btn");
  const code = document.getElementById("cli-snippet");
  btn.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(code.textContent);
      btn.textContent = "Copied!";
      setTimeout(() => {
        btn.textContent = "Copy Commands";
      }, 1500);
    } catch {
      btn.textContent = "Copy manually";
    }
  });
}

async function init() {
  renderPipeline();
  setupTabs();
  setupCopyButton();
  try {
    const resp = await fetch("./data.json");
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    renderDashboard(data);
  } catch (err) {
    console.error("Failed to load telemetry data.json:", err);
  }
}

init();
