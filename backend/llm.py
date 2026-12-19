"""Small provider clients used by Phase 0 health checks and later call logic."""

import logging
import random
import time
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone
from typing import Any

import httpx

from backend.config import Settings

logger = logging.getLogger(__name__)


class RequestBudgetExceeded(RuntimeError):
    """Raised by callers that must stop before exceeding a provider request budget."""

GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"
GEMINI_GENERATE_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


def _post_with_retries(
    client: httpx.Client, url: str, *, headers: dict[str, str], payload: dict[str, Any],
    params: dict[str, str] | None = None,
    status_observer: Any = None,
) -> httpx.Response:
    """Retry transient provider failures without logging request data or credentials."""
    for attempt in range(3):
        try:
            response = client.post(url, headers=headers, json=payload, params=params)
            if status_observer is not None:
                status_observer(response.status_code)
            if response.status_code == 429 or response.status_code >= 500:
                if attempt < 2:
                    retry_after = response.headers.get("retry-after")
                    delay = min(30.0, 0.5 * (2**attempt) + random.uniform(0, 0.5 * (2**attempt)))
                    if response.status_code == 429:
                        try:
                            delay = float(retry_after) if retry_after else max(5.0, delay)
                        except ValueError:
                            try:
                                retry_at = parsedate_to_datetime(retry_after)
                                delay = max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
                            except (TypeError, ValueError, OverflowError):
                                delay = max(5.0, delay)
                    response.close()
                    time.sleep(min(delay, 60.0))
                    continue
            response.raise_for_status()
            return response
        except (httpx.TimeoutException, httpx.TransportError):
            if attempt == 2:
                raise
            time.sleep(0.5 * (2**attempt))
    # The loop always returns or raises; this is only for static type checkers.
    raise RuntimeError("Provider request did not complete")


def groq_text(
    settings: Settings,
    prompt: str,
    *,
    client: httpx.Client | None = None,
    max_completion_tokens: int = 128,
    response_json: bool = False,
    diagnostics: dict[str, Any] | None = None,
) -> str:
    """Send a text prompt to Groq's documented chat-completions endpoint."""
    if not settings.groq_api_key:
        raise ValueError("GROQ_API_KEY is not configured")
    own_client = client is None
    active_client = client or httpx.Client(timeout=settings.http_timeout_seconds)
    try:
        response = _post_with_retries(
            active_client,
            GROQ_CHAT_URL,
            headers={"Authorization": f"Bearer {settings.groq_api_key}"},
            payload={
                "model": settings.groq_model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.3,
                "max_completion_tokens": max_completion_tokens,
                "reasoning_effort": "low",
                "include_reasoning": False,
                **({"response_format": {"type": "json_object"}} if response_json else {}),
            },
            status_observer=(diagnostics.setdefault("http_statuses", []).append if diagnostics is not None else None),
        )
        data = response.json()
        choice = data["choices"][0]
        content = choice["message"]["content"].strip()
        if diagnostics is not None:
            diagnostics["finish_reason"] = choice.get("finish_reason")
            diagnostics["token_usage"] = data.get("usage") or {}
            diagnostics["raw_output"] = content
        return content
    finally:
        if own_client:
            active_client.close()


def gemini_text(
    settings: Settings,
    prompt: str,
    *,
    client: httpx.Client | None = None,
    model: str | None = None,
    response_json_schema: dict[str, Any] | None = None,
    max_output_tokens: int = 512,
    diagnostics: dict[str, Any] | None = None,
) -> str:
    """Send a text prompt to Gemini's documented generateContent endpoint."""
    if not settings.gemini_api_key:
        raise ValueError("GEMINI_API_KEY is not configured")
    own_client = client is None
    active_client = client or httpx.Client(timeout=settings.http_timeout_seconds)
    try:
        generation_config: dict[str, Any] = {
            "temperature": 0,
            "maxOutputTokens": max_output_tokens,
        }
        if response_json_schema is not None:
            generation_config["responseMimeType"] = "application/json"
            generation_config["responseJsonSchema"] = response_json_schema

        response = _post_with_retries(
            active_client,
            GEMINI_GENERATE_URL.format(model=model or settings.gemini_model),
            headers={"Content-Type": "application/json"},
            params={"key": settings.gemini_api_key},
            status_observer=(diagnostics.setdefault("http_statuses", []).append if diagnostics is not None else None),
            payload={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": generation_config,
            },
        )
        data = response.json()
        if diagnostics is not None:
            candidates = data.get("candidates") or []
            diagnostics["finish_reason"] = candidates[0].get("finishReason") if candidates else None
            diagnostics["token_usage"] = {
                key: value
                for key, value in (data.get("usageMetadata") or {}).items()
                if key in {
                    "promptTokenCount",
                    "candidatesTokenCount",
                    "totalTokenCount",
                    "thoughtsTokenCount",
                    "cachedContentTokenCount",
                }
            }
            parts = candidates[0].get("content", {}).get("parts", []) if candidates else []
            diagnostics["raw_output"] = "".join(
                part.get("text", "") for part in parts if isinstance(part, dict)
            )
        return data["candidates"][0]["content"]["parts"][0]["text"].strip()
    finally:
        if own_client:
            active_client.close()


def provider_check(name: str, call: Any) -> dict[str, Any]:
    """Return safe health details without exposing provider errors or secrets."""
    try:
        reply = call()
        return {"configured": True, "ok": bool(reply), "reply_received": bool(reply)}
    except ValueError:
        return {"configured": False, "ok": False, "error": "missing_configuration"}
    except Exception as exc:
        # Provider error bodies can contain request details; keep only the class name.
        logger.warning("%s health check failed (%s)", name, type(exc).__name__)
        return {"configured": True, "ok": False, "error": "provider_request_failed"}
