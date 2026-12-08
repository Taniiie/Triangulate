"""Unit tests for Triangulate configuration loading and fail-closed validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from triangulate.config import ConfigError, LLMProvider, load_config


def test_default_config_loads_and_declares_all_roles() -> None:
    cfg = load_config(env={})

    assert cfg.project.author == "Taniya"
    assert cfg.repo.name == "click"
    assert cfg.repo.commit == "cf19179e8e2fd54c601378cec9e0d21bb12b6fb1"
    assert cfg.repo.is_full_sha is True
    assert cfg.generation.n_tasks == 5
    assert cfg.generation.over_generation == 3
    assert cfg.generation.seed == 42
    assert cfg.thresholds.mutation_kill_min == pytest.approx(0.90)
    assert cfg.llm.provider == LLMProvider.REPLAY

    for role in ("scout", "spec_writer", "test_writer", "oracle", "classifier", "cheater"):
        role_cfg = cfg.llm.roles.resolve_role(role)
        assert role_cfg.model

    implementers = [cfg.llm.roles.resolve_role(f"implementer_{i}") for i in (1, 2, 3)]
    assert len({(i.model, i.temperature, i.prompt_style) for i in implementers}) == 3


def test_env_overrides_select_provider_and_models(tmp_path: Path) -> None:
    cache_dir = tmp_path / "llm-cache"
    cfg = load_config(
        env={
            "TRIANGULATE_LLM_PROVIDER": "openai-compatible",
            "TRIANGULATE_LLM_CACHE_DIR": str(cache_dir),
            "OPENAI_BASE_URL": "http://localhost:11434/v1",
            "TRIANGULATE_ROLE_MODEL_SCOUT": "qwen2.5-coder:32b",
            "TRIANGULATE_ROLE_MODEL_IMPLEMENTER_2": "llama3.3:70b",
        }
    )

    assert cfg.llm.provider == LLMProvider.OPENAI_COMPATIBLE
    assert cfg.llm.cache_dir == cache_dir
    assert cfg.llm.openai_base_url == "http://localhost:11434/v1"
    assert cfg.llm.roles.resolve_role("scout").model == "qwen2.5-coder:32b"
    assert cfg.llm.roles.resolve_role("implementer_2").model == "llama3.3:70b"


def test_cli_overrides_merge_cleanly() -> None:
    alt_sha = "a" * 40
    cfg = load_config(
        overrides={
            "repo": {"name": "click", "commit": alt_sha},
            "generation": {"n_tasks": 3, "seed": 99},
        },
        env={},
    )
    assert cfg.repo.commit == alt_sha
    assert cfg.repo.is_full_sha is True
    assert cfg.repo.short_sha == "aaaaaaaa"
    assert cfg.generation.n_tasks == 3
    assert cfg.generation.seed == 99


def test_short_sha_rejected_at_config_validation() -> None:
    with pytest.raises(ConfigError):
        load_config(
            overrides={"repo": {"name": "click", "commit": "cf19179e"}},
            env={},
        )


def test_missing_model_fails_closed(tmp_path: Path) -> None:
    bad_yaml = tmp_path / "bad.yaml"
    raw = Path("config/default.yaml").read_text(encoding="utf-8")
    bad_yaml.write_text(raw.replace("model: claude-sonnet-4-5", "model: ''", 1), encoding="utf-8")

    with pytest.raises(ConfigError):
        load_config(bad_yaml, env={})


def test_invalid_commit_sha_and_thresholds_rejected(tmp_path: Path) -> None:
    bad_yaml = tmp_path / "bad_sha.yaml"
    raw = Path("config/default.yaml").read_text(encoding="utf-8")
    bad_yaml.write_text(
        raw.replace("commit: cf19179e8e2fd54c601378cec9e0d21bb12b6fb1", "commit: not-hex"),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_config(bad_yaml, env={})

    bad_thresh = tmp_path / "bad_thresh.yaml"
    bad_thresh.write_text(raw.replace("mutation_kill_min: 0.90", "mutation_kill_min: 1.5"), encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(bad_thresh, env={})
