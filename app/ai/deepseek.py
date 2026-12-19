from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx

from app.ai.errors import LLMError
from app.core.config import Settings

logger = logging.getLogger(__name__)


@dataclass
class LLMResult:
    content: str
    prompt_tokens: int | None
    completion_tokens: int | None
    request_id: str | None
    model: str
    finish_reason: str | None = None


class DeepSeekClient:
    """Minimal OpenAI-compatible chat-completions client for DeepSeek."""

    def __init__(self, settings: Settings):
        self.settings = settings

    async def chat_json(
        self,
        *,
        system: str,
        user: str,
        model: str,
        max_tokens: int,
        temperature: float = 0.2,
        timeout: float | None = None,
    ) -> LLMResult:
        if not self.settings.llm_api_key.strip():
            raise LLMError("未配置 DeepSeek API Key", code="not_configured", retryable=False)
        base = self.settings.llm_base_url.rstrip("/")
        url = base + "/chat/completions"
        payload: dict = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "max_tokens": max_tokens,
            "stream": False,
            "response_format": {"type": "json_object"},
            "thinking": {"type": "enabled" if self.settings.llm_thinking_enabled else "disabled"},
        }
        if not self.settings.llm_thinking_enabled:
            payload["temperature"] = temperature
        headers = {
            "Authorization": f"Bearer {self.settings.llm_api_key}",
            "Content-Type": "application/json",
            "User-Agent": self.settings.resolved_user_agent,
        }
        try:
            async with httpx.AsyncClient(
                timeout=timeout or self.settings.llm_timeout_seconds,
                trust_env=self.settings.http_trust_env,
            ) as client:
                response = await client.post(url, json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise LLMError(f"DeepSeek 请求超时：{exc}", code="timeout", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise LLMError(f"DeepSeek 网络错误：{exc}", code="network", retryable=True) from exc

        status = response.status_code
        if status != 200:
            retryable = status == 429 or status >= 500
            if status in {401, 403}:
                code = "auth"
            elif status == 402:
                code = "insufficient_balance"
            elif status == 429:
                code = "rate_limit"
            elif status >= 500:
                code = "server_error"
            else:
                code = "bad_request"
            detail = (response.text or "")[:400].replace("\n", " ")
            raise LLMError(
                f"DeepSeek HTTP {status} ({code}): {detail}",
                code=code,
                retryable=retryable,
                status_code=status,
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise LLMError("DeepSeek 返回了无法解析的响应", code="invalid_response", retryable=True) from exc
        choices = data.get("choices") or []
        if not choices:
            raise LLMError("DeepSeek 响应缺少 choices", code="invalid_response", retryable=True)
        message = choices[0].get("message") or {}
        content = message.get("content") or ""
        usage = data.get("usage") or {}
        result = LLMResult(
            content=str(content),
            prompt_tokens=_as_int(usage.get("prompt_tokens")),
            completion_tokens=_as_int(usage.get("completion_tokens")),
            request_id=data.get("id"),
            model=str(data.get("model") or model),
            finish_reason=choices[0].get("finish_reason"),
        )
        logger.info(
            "DeepSeek call ok model=%s prompt_tokens=%s completion_tokens=%s finish=%s",
            result.model, result.prompt_tokens, result.completion_tokens, result.finish_reason,
        )
        return result


def _as_int(value: object | None) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
