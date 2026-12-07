"""Unified LLM client supporting replay, anthropic, and openai-compatible providers."""

from __future__ import annotations

import contextlib
import re
import time
from collections.abc import Mapping
from typing import Any

import httpx

from triangulate.config import LLMProvider, RoleModelConfig, TriangulateConfig, load_runtime_env
from triangulate.llm.cache import (
    DiskLLMCache,
    LLMMessage,
    LLMRequest,
    LLMResponse,
    compute_prompt_hash,
)
from triangulate.logging_utils import get_logger

_ANTHROPIC_DEFAULT_URL = "https://api.anthropic.com/v1/messages"
_OPENAI_DEFAULT_BASE_URL = "https://api.openai.com/v1"

logger = get_logger(__name__)


class ReplayCacheMissError(RuntimeError):
    """Raised in replay mode when no cached response exists for a prompt hash."""


class LLMProviderError(RuntimeError):
    """Raised when an LLM provider is misconfigured or returns an error."""


class LLMClient:
    """Single abstraction for every LLM call across Triangulate."""

    def __init__(
        self,
        config: TriangulateConfig,
        *,
        cache: DiskLLMCache | None = None,
        transport: httpx.BaseTransport | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.config = config
        self.cache = cache if cache is not None else DiskLLMCache(config.llm.cache_dir)
        self._transport = transport
        self._env = load_runtime_env() if env is None else env

    @property
    def provider(self) -> LLMProvider:
        """Effective provider resolved from config/env."""
        return self.config.llm.provider

    def complete(
        self,
        role: str,
        messages: list[LLMMessage],
        *,
        model_config: RoleModelConfig | None = None,
        response_format: str | None = None,
        bypass_cache: bool = False,
    ) -> LLMResponse:
        """Complete a prompt for an agent role, caching every response to disk."""
        resolved_model = (
            model_config
            if model_config is not None
            else self.config.llm.roles.resolve_role(role)
        )
        request = LLMRequest(
            provider=self.provider.value,
            model=resolved_model.model,
            role=role,
            messages=messages,
            temperature=resolved_model.temperature,
            max_tokens=resolved_model.max_tokens,
            seed=resolved_model.seed,
            response_format=response_format,
        )
        prompt_hash = compute_prompt_hash(request)

        if not bypass_cache:
            cached = self.cache.get(request)
            if cached is not None:
                logger.debug(
                    "llm_cache_hit",
                    role=role,
                    model=resolved_model.model,
                    prompt_hash=prompt_hash[:12],
                )
                return cached

        if self.provider == LLMProvider.REPLAY:
            raise ReplayCacheMissError(
                f"Replay cache miss for role={role!r}, model={resolved_model.model!r}, "
                f"prompt_hash={prompt_hash}. Populate {self.cache.cache_dir} first or "
                "set TRIANGULATE_LLM_PROVIDER to 'anthropic' or 'openai-compatible'."
            )

        if self.provider == LLMProvider.ANTHROPIC:
            response = self._call_anthropic(request, prompt_hash)
        elif self.provider == LLMProvider.OPENAI_COMPATIBLE:
            response = self._call_openai_compatible(request, prompt_hash)
        else:  # pragma: no cover - guarded by LLMProvider enum
            raise LLMProviderError(f"Unsupported LLM provider: {self.provider!r}")

        self.cache.put(request, response)
        logger.info(
            "llm_call_completed",
            provider=self.provider.value,
            role=role,
            model=resolved_model.model,
            prompt_hash=prompt_hash[:12],
            input_tokens=response.input_tokens,
            output_tokens=response.output_tokens,
        )
        return response

    def _build_http_client(self) -> httpx.Client:
        return httpx.Client(
            timeout=self.config.llm.timeout_sec,
            transport=self._transport,
        )

    def _post_with_retries(
        self,
        url: str,
        *,
        body: dict[str, Any],
        headers: dict[str, str],
    ) -> httpx.Response:
        base_attempts = max(1, self.config.llm.max_retries + 1)
        rate_limit_attempts = max(base_attempts, 8)
        last_exc: Exception | None = None
        attempt = 0
        while True:
            try:
                with self._build_http_client() as client:
                    resp = client.post(url, json=body, headers=headers)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if attempt + 1 >= base_attempts:
                    raise LLMProviderError(f"LLM HTTP request failed: {exc}") from exc
                time.sleep(min(2.0**attempt * 1.5, 20.0))
                attempt += 1
                continue

            retry_after = resp.headers.get("retry-after", "").strip()
            retry_sec_val = 0.0
            if retry_after:
                with contextlib.suppress(ValueError):
                    retry_sec_val = float(retry_after)
            lower_text = resp.text.lower()
            is_daily_quota = resp.status_code == 429 and (
                retry_sec_val > 120.0
                or any(
                    marker in lower_text
                    for marker in ("tokens per day", "requests per day", "daily limit", "(tpd)", "(rpd)")
                )
            )
            max_for_status = rate_limit_attempts if resp.status_code == 429 else base_attempts
            if (
                not is_daily_quota
                and resp.status_code in {429, 500, 502, 503, 504}
                and attempt + 1 < max_for_status
            ):
                delay = min(2.0**attempt * 2.0, 30.0)
                if retry_sec_val > 0.0:
                    delay = max(delay, min(max(retry_sec_val, 0.5), 60.0))
                if match := re.search(
                    r"try again in\s+(?:([0-9]+)m)?\s*([0-9]+(?:\.[0-9]+)?)\s*(ms|s)",
                    resp.text,
                    re.IGNORECASE,
                ):
                    mins = int(match.group(1)) if match.group(1) else 0
                    raw_wait = mins * 60.0 + float(match.group(2))
                    if match.group(3).lower() == "ms":
                        raw_wait /= 1000.0
                    delay = max(delay, min(raw_wait + 1.0, 90.0))
                logger.warning(
                    "llm_http_retry",
                    status_code=resp.status_code,
                    attempt=attempt + 1,
                    delay_sec=round(delay, 2),
                    retry_after=retry_after or None,
                    detail=resp.text[:220],
                )
                time.sleep(delay)
                attempt += 1
                continue
            return resp

        raise LLMProviderError(f"LLM HTTP request exhausted retries: {last_exc}")

    def _call_anthropic(self, request: LLMRequest, prompt_hash: str) -> LLMResponse:
        api_key = self._env.get("ANTHROPIC_API_KEY", "").strip()
        if not api_key:
            raise LLMProviderError(
                "ANTHROPIC_API_KEY must be set when TRIANGULATE_LLM_PROVIDER=anthropic."
            )

        system_parts = [m.content for m in request.messages if m.role == "system"]
        chat_messages = [
            {"role": m.role, "content": m.content}
            for m in request.messages
            if m.role != "system"
        ]
        if not chat_messages:
            raise LLMProviderError("Anthropic requests require at least one user/assistant message.")

        body: dict[str, Any] = {
            "model": request.model,
            "max_tokens": request.max_tokens,
            "temperature": request.temperature,
            "messages": chat_messages,
        }
        if system_parts:
            body["system"] = "\n\n".join(system_parts)

        url = self._env.get("ANTHROPIC_BASE_URL", _ANTHROPIC_DEFAULT_URL).strip()
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        resp = self._post_with_retries(url, body=body, headers=headers)
        if resp.status_code >= 400:
            raise LLMProviderError(
                f"Anthropic API error ({resp.status_code}): {resp.text[:500]}"
            )

        data = resp.json()
        content_blocks = data.get("content", [])
        text_parts = [
            block.get("text", "")
            for block in content_blocks
            if isinstance(block, dict) and block.get("type") == "text"
        ]
        usage = data.get("usage", {})
        return LLMResponse(
            prompt_hash=prompt_hash,
            provider=self.provider.value,
            model=request.model,
            role=request.role,
            content="\n".join(text_parts),
            input_tokens=usage.get("input_tokens"),
            output_tokens=usage.get("output_tokens"),
            cached=False,
        )

    def _call_openai_compatible(self, request: LLMRequest, prompt_hash: str) -> LLMResponse:
        base_url = (
            self.config.llm.openai_base_url
            or self._env.get("OPENAI_BASE_URL")
            or _OPENAI_DEFAULT_BASE_URL
        ).rstrip("/")
        api_key = self._env.get("OPENAI_API_KEY", "").strip()
        is_local = base_url.startswith(("http://localhost", "http://127.0.0.1"))
        if not api_key and not is_local:
            raise LLMProviderError(
                "OPENAI_API_KEY must be set for remote openai-compatible endpoints."
            )

        body: dict[str, Any] = {
            "model": request.model,
            "messages": [m.model_dump() for m in request.messages],
            "temperature": request.temperature,
            "max_tokens": request.max_tokens,
        }
        if request.seed is not None:
            body["seed"] = request.seed
        if request.response_format == "json":
            body["response_format"] = {"type": "json_object"}
        if "groq.com" in base_url or "gpt-oss" in request.model or "qwen3" in request.model:
            body["reasoning_effort"] = "low"

        headers = {"content-type": "application/json"}
        if api_key:
            headers["authorization"] = f"Bearer {api_key}"

        url = f"{base_url}/chat/completions"
        resp = self._post_with_retries(url, body=body, headers=headers)
        if (
            resp.status_code == 400
            and "reasoning_effort" in body
            and "reasoning_effort" in resp.text
        ):
            body = dict(body)
            body.pop("reasoning_effort", None)
            resp = self._post_with_retries(url, body=body, headers=headers)
        if (
            resp.status_code == 400
            and (
                ("response_format" in body and "json_validate_failed" in resp.text)
                or "tool_use_failed" in resp.text
            )
        ):
            logger.warning(
                "llm_json_mode_fallback",
                role=request.role,
                model=request.model,
            )
            fallback_body = dict(body)
            fallback_body.pop("response_format", None)
            fallback_body["max_tokens"] = max(int(fallback_body.get("max_tokens", 2048)), 2048)
            if "tool_use_failed" in resp.text:
                fallback_msgs = list(fallback_body.get("messages", []))
                fallback_msgs.append(
                    {
                        "role": "user",
                        "content": "No tool calls exist. Output ONLY raw JSON text directly.",
                    }
                )
                fallback_body["messages"] = fallback_msgs
            resp = self._post_with_retries(url, body=fallback_body, headers=headers)
        if (
            resp.status_code == 413
            and "tokens per minute" in resp.text.lower()
            and int(body.get("max_tokens", 0)) > 2048
        ):
            shrunk_tokens = max(2048, int(body["max_tokens"]) // 2)
            logger.warning(
                "llm_tpm_max_tokens_shrink",
                role=request.role,
                model=request.model,
                max_tokens=shrunk_tokens,
            )
            shrunk_body = dict(body)
            shrunk_body["max_tokens"] = shrunk_tokens
            shrunk_body.pop("response_format", None)
            resp = self._post_with_retries(url, body=shrunk_body, headers=headers)
        if resp.status_code >= 400:
            raise LLMProviderError(
                f"OpenAI-compatible API error ({resp.status_code}): {resp.text[:500]}"
            )

        data = resp.json()
        choices = data.get("choices", [])
        if not choices:
            raise LLMProviderError("OpenAI-compatible response contained no choices.")
        message = choices[0].get("message", {})
        content = message.get("content") or ""
        usage = data.get("usage", {})
        return LLMResponse(
            prompt_hash=prompt_hash,
            provider=self.provider.value,
            model=request.model,
            role=request.role,
            content=content,
            input_tokens=usage.get("prompt_tokens"),
            output_tokens=usage.get("completion_tokens"),
            cached=False,
        )
