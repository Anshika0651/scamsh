"""Minimal Phase 0 FastAPI app with provider and optional Telegram checks."""

import logging

import httpx
from fastapi import FastAPI, Query

from backend.config import get_settings
from backend.llm import gemini_text, groq_text, provider_check

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

app = FastAPI(title="ScamShield", version="0.1.0")


@app.get("/health")
def health(telegram: bool = Query(default=False)) -> dict:
    """Check both model providers; Telegram sends only on explicit opt-in."""
    settings = get_settings()
    checks = {
        "groq": provider_check(
            "Groq", lambda: groq_text(settings, "Reply with exactly: OK")
        ),
        "gemini": provider_check(
            "Gemini", lambda: gemini_text(settings, "Reply with exactly: OK")
        ),
    }

    if telegram:
        checks["telegram"] = _telegram_test(settings)
    else:
        checks["telegram"] = {"tested": False, "message": "Use ?telegram=true to send a test."}

    return {"status": "ok" if all(item.get("ok", True) for item in checks.values()) else "degraded", "checks": checks}


def _telegram_test(settings) -> dict:
    """Send one explicit test message to each configured chat ID."""
    if not settings.telegram_bot_token or not settings.telegram_chats:
        return {"tested": True, "ok": False, "error": "missing_configuration"}

    url = f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage"
    delivered = 0
    try:
        with httpx.Client(timeout=settings.http_timeout_seconds) as client:
            for chat_id in settings.telegram_chats:
                response = client.post(
                    url,
                    json={"chat_id": chat_id, "text": "ScamShield Phase 0 Telegram test."},
                )
                response.raise_for_status()
                if not response.json().get("ok"):
                    raise httpx.HTTPStatusError(
                        "Telegram rejected the message", request=response.request, response=response
                    )
                delivered += 1
    except Exception as exc:
        # Do not include the URL, response body, or exception string: the URL carries the bot token.
        logging.getLogger(__name__).warning("Telegram health check failed (%s)", type(exc).__name__)
        return {"tested": True, "ok": False, "error": "telegram_request_failed", "delivered": delivered}

    return {"tested": True, "ok": True, "delivered": delivered}
