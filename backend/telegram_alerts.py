"""Minimal Telegram family alerts used by the terminal Phase 1 loop."""

import logging

import httpx

from backend.config import Settings
from backend.guardrails import GuardrailDecision
from backend.schemas import AnalysisResult

logger = logging.getLogger(__name__)


def send_family_alert(
    settings: Settings,
    result: AnalysisResult,
    decision: GuardrailDecision,
    caller_message: str = "",
) -> bool:
    """Send only a short transcript-based alert; never log the bot URL or token."""
    if not settings.telegram_bot_token or not settings.telegram_chats:
        logger.warning("Family alert not sent: Telegram is not configured")
        return False

    snippet = " ".join(caller_message.split())[:500]
    message = (
        "ScamShield call alert\n"
        f"Decision: {decision.action}; verdict: {result.verdict}; type: {result.scam_type}; "
        f"risk: {result.risk:.2f}.\n"
        f"Caller message: {snippet or '(no message left)'}"
    )
    url = f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage"
    sent = 0
    try:
        with httpx.Client(timeout=settings.http_timeout_seconds) as client:
            for chat_id in settings.telegram_chats:
                response = client.post(url, json={"chat_id": chat_id, "text": message})
                response.raise_for_status()
                if not response.json().get("ok"):
                    raise RuntimeError("Telegram did not accept the alert")
                sent += 1
    except Exception as exc:
        logger.warning("Family alert failed (%s); delivered to %d chat(s)", type(exc).__name__, sent)
        return False

    logger.info("Family alert delivered to %d chat(s)", sent)
    return True
