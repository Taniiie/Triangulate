"""Milestone C tests for static Jinja2 HTML dashboard and `triangulate report` CLI."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from triangulate.cli import app
from triangulate.config import load_config
from triangulate.ledger import RunLedger
from triangulate.report.renderer import render_static_report
from triangulate.schemas import (
    BehaviourAxis,
    Candidate,
    Certificate,
    FailureCase,
    RunRecord,
    SuiteBuildRecord,
)

FULL_SHA = "cf19179e8e2fd54c601378cec9e0d21bb12b6fb1"


def test_static_html_report_renders_certificates_failures_and_zero_external_urls(
    tmp_path: Path,
) -> None:
    cfg = load_config(
        overrides={
            "paths": {
                "workspace_dir": str(tmp_path / "work"),
                "out_dir": str(tmp_path / "out"),
                "evidence_dir": str(tmp_path / "evidence"),
                "ledger_path": str(tmp_path / "evidence" / "ledger.sqlite3"),
                "manual_fixes_path": str(tmp_path / "evidence" / "manual_fixes.md"),
            }
        },
        env={},
    )
    run_id = "report-test-run"
    with RunLedger(cfg.paths.ledger_path) as ledger:
        ledger.create_run(
            RunRecord(
                run_id=run_id,
                repo_name="click",
                base_commit=FULL_SHA,
                n_tasks=5,
                seed=42,
                provider="replay",
                status="completed",
            ),
            config_json="{}",
        )
        ledger.record_suite_build(
            SuiteBuildRecord(
                run_id=run_id,
                repo_name="click",
                base_commit=FULL_SHA,
                passed=2434,
                failed=0,
                skipped=24,
                xfailed=1,
                errors=0,
                duration_sec=3.6,
                python_version="Python 3.12.13",
                pip_freeze_hash="c" * 64,
                image_id="sha256:test",
                working_tree_clean=True,
                is_green=True,
                mode="docker",
                certifiable=True,
            )
        )
        cand = Candidate(
            candidate_id="cand_01",
            repo="click",
            base_commit=FULL_SHA,
            title="Duration parameter type",
            rationale="Add duration parsing to Click parameters.",
            extension_points=["click.ParamType"],
            behaviour_axis=BehaviourAxis.NEW_PARAM_TYPE,
        )
        ledger.upsert_candidate(run_id, cand, status="certified")
        ledger.record_certificate(
            run_id,
            "cand_01",
            Certificate(
                task_id="task_01",
                repo="click",
                base_commit=FULL_SHA,
                nop=0.0,
                oracle=1.0,
                solutions_agree="3/3",
                mutants_killed_pct=94.5,
                twin_tests_pass=True,
                cheater_failed=True,
                flakes="0/3",
                novelty_verified=True,
                spec_clauses=["R1", "R2"],
                tool_versions={"harbor": "0.25.0"},
                models_declared={"scout": "claude-sonnet-4-5"},
            ),
        )
        ledger.record_failure_case(
            run_id,
            FailureCase(
                candidate_id="cand_02",
                stage="novelty",
                reason="Already shipped in upstream Click 8.6.0.",
            ),
        )

        out_html = cfg.paths.evidence_dir / "report" / "index.html"
        rendered = render_static_report(run_id, out_html, config=cfg, ledger=ledger)

    assert rendered.is_file()
    html = rendered.read_text(encoding="utf-8")
    assert "Taniya" in html
    assert "How to Read This Validity Certificate" in html
    assert "task_01" in html
    assert "Duration parameter type" in html
    assert "94.5%" in html
    assert "0/3" in html
    assert "cand_02" in html
    assert "Already shipped in upstream Click 8.6.0." in html
    # Zero external HTTP/HTTPS network dependencies so file:// works completely offline.
    assert "http://" not in html
    assert "https://" not in html


def test_cli_report_generates_dashboard_from_latest_ledger_run(tmp_path: Path) -> None:
    cfg_text = Path("config/default.yaml").read_text(encoding="utf-8")
    ledger_path = (tmp_path / "evidence" / "ledger.sqlite3").as_posix()
    evidence_dir = (tmp_path / "evidence").as_posix()
    out_dir = (tmp_path / "out").as_posix()
    cfg_text = cfg_text.replace("ledger_path: evidence/ledger.sqlite3", f"ledger_path: {ledger_path}")
    cfg_text = cfg_text.replace("evidence_dir: evidence", f"evidence_dir: {evidence_dir}")
    cfg_text = cfg_text.replace("out_dir: out", f"out_dir: {out_dir}")
    cfg_file = tmp_path / "cfg.yaml"
    cfg_file.write_text(cfg_text, encoding="utf-8")

    with RunLedger(tmp_path / "evidence" / "ledger.sqlite3") as ledger:
        ledger.create_run(
            RunRecord(
                run_id="cli-rep-1",
                repo_name="click",
                base_commit=FULL_SHA,
                n_tasks=5,
                seed=42,
                provider="replay",
                status="completed",
            ),
            config_json="{}",
        )

    out_html = tmp_path / "dashboard.html"
    res = CliRunner().invoke(
        app,
        ["report", "--config", str(cfg_file), "--output", str(out_html)],
    )
    assert res.exit_code == 0, res.stdout
    assert out_html.is_file()
    assert "cli-rep-1" in out_html.read_text(encoding="utf-8")
