"""Unit tests for LLM disk cache and unified provider client."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from triangulate.config import TriangulateConfig, load_config
from triangulate.llm import (
    DiskLLMCache,
    LLMClient,
    LLMMessage,
    LLMProviderError,
    LLMRequest,
    LLMResponse,
    ReplayCacheMissError,
)
from triangulate.llm.cache import compute_prompt_hash


def _make_config(tmp_path: Path, provider: str) -> TriangulateConfig:
    return load_config(
        overrides={
            "llm": {
                "provider": provider,
                "cache_dir": str(tmp_path / "llm_cache"),
            }
        },
        env={},
    )


def test_prompt_hash_is_deterministic_and_sensitive() -> None:
    base = LLMRequest(
        provider="anthropic",
        model="claude-sonnet-4-5",
        role="scout",
        messages=[
            LLMMessage(role="system", content="You are a scout."),
            LLMMessage(role="user", content="Analyze click."),
        ],
        temperature=0.2,
        max_tokens=4096,
        seed=101,
    )
    replay_same = base.model_copy(update={"provider": "replay"})
    different_prompt = base.model_copy(
        update={
            "messages": [
                LLMMessage(role="system", content="You are a scout."),
                LLMMessage(role="user", content="Analyze click differently."),
            ]
        }
    )
    different_seed = base.model_copy(update={"seed": 102})

    assert compute_prompt_hash(base) == compute_prompt_hash(replay_same)
    assert compute_prompt_hash(base) != compute_prompt_hash(different_prompt)
    assert compute_prompt_hash(base) != compute_prompt_hash(different_seed)


def test_disk_cache_round_trip_and_clear(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    cache = DiskLLMCache(cache_dir)
    req = LLMRequest(
        provider="replay",
        model="claude-sonnet-4-5",
        role="scout",
        messages=[LLMMessage(role="user", content="hello")],
        temperature=0.0,
        max_tokens=100,
        seed=1,
    )
    assert cache.get(req) is None
    assert cache.stats.misses == 1

    prompt_hash = compute_prompt_hash(req)
    cache.put(
        req,
        LLMResponse(
            prompt_hash=prompt_hash,
            provider="anthropic",
            model="claude-sonnet-4-5",
            role="scout",
            content="world",
            input_tokens=10,
            output_tokens=5,
        ),
    )
    assert cache.has(prompt_hash)
    assert cache.stats.writes == 1

    # Fresh cache instance reads persisted entry from disk.
    reloaded = DiskLLMCache(cache_dir)
    hit = reloaded.get(req)
    assert hit is not None
    assert hit.cached is True
    assert hit.content == "world"
    assert hit.input_tokens == 10
    assert reloaded.clear() == 1
    assert not cache.has(prompt_hash)


def test_replay_mode_fails_closed_on_cache_miss(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, "replay")
    client = LLMClient(cfg)

    with pytest.raises(ReplayCacheMissError):
        client.complete("scout", [LLMMessage(role="user", content="uncached prompt")])


def test_anthropic_caches_to_disk_and_replays_offline(tmp_path: Path) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.headers["x-api-key"] == "test-ant-key"
        payload = json.loads(request.content.decode("utf-8"))
        assert payload["model"] == "claude-sonnet-4-5"
        assert payload["system"] == "System rule"
        return httpx.Response(
            200,
            json={
                "content": [{"type": "text", "text": '{"candidates": []}'}],
                "usage": {"input_tokens": 12, "output_tokens": 4},
            },
        )

    transport = httpx.MockTransport(handler)
    live_cfg = _make_config(tmp_path, "anthropic")
    live_client = LLMClient(
        live_cfg,
        transport=transport,
        env={"ANTHROPIC_API_KEY": "test-ant-key"},
    )
    messages = [
        LLMMessage(role="system", content="System rule"),
        LLMMessage(role="user", content="Generate feature"),
    ]
    first = live_client.complete("scout", messages)
    assert first.cached is False
    assert first.content == '{"candidates": []}'
    assert calls == 1

    # Same live client hits disk cache without HTTP call.
    second = live_client.complete("scout", messages)
    assert second.cached is True
    assert calls == 1

    # Offline replay client finds exact disk-cached entry.
    replay_cfg = _make_config(tmp_path, "replay")
    replay_client = LLMClient(replay_cfg)
    replayed = replay_client.complete("scout", messages)
    assert replayed.cached is True
    assert replayed.content == '{"candidates": []}'


def test_openai_compatible_local_ollama_and_missing_key_checks(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://localhost:11434/v1/chat/completions"
        payload = json.loads(request.content.decode("utf-8"))
        assert payload["seed"] == 101
        assert payload["response_format"] == {"type": "json_object"}
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": '{"ok": true}'}}],
                "usage": {"prompt_tokens": 8, "completion_tokens": 3},
            },
        )

    cfg = load_config(
        overrides={
            "llm": {
                "provider": "openai-compatible",
                "cache_dir": str(tmp_path / "llm_cache"),
                "openai_base_url": "http://localhost:11434/v1",
            }
        },
        env={},
    )
    local_client = LLMClient(cfg, transport=httpx.MockTransport(handler), env={})
    resp = local_client.complete(
        "scout",
        [LLMMessage(role="user", content="ping")],
        response_format="json",
    )
    assert resp.content == '{"ok": true}'
    assert resp.cached is False

    # Remote openai-compatible without OPENAI_API_KEY must fail closed.
    remote_cfg = _make_config(tmp_path, "openai-compatible")
    remote_client = LLMClient(remote_cfg, env={})
    with pytest.raises(LLMProviderError):
        remote_client.complete("scout", [LLMMessage(role="user", content="ping")])

    # Anthropic without ANTHROPIC_API_KEY must fail closed.
    ant_cfg = _make_config(tmp_path, "anthropic")
    ant_client = LLMClient(ant_cfg, env={})
    with pytest.raises(LLMProviderError):
        ant_client.complete("scout", [LLMMessage(role="user", content="ping")])


def test_daily_quota_429_fails_fast_without_retrying(tmp_path: Path) -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            429,
            headers={"retry-after": "1800"},
            json={"error": {"message": "Rate limit reached on tokens per day (TPD)"}},
        )

    cfg = _make_config(tmp_path, "openai-compatible")
    client = LLMClient(
        cfg,
        transport=httpx.MockTransport(handler),
        env={"OPENAI_API_KEY": "test-key", "OPENAI_BASE_URL": "https://api.groq.com/openai/v1"},
    )
    with pytest.raises(LLMProviderError, match="429"):
        client.complete("scout", [LLMMessage(role="user", content="ping")])
    assert calls == 1
