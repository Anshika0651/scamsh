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
    *,
    caller_transcript: str | None = None,
    report_url: str | None = None,
) -> bool:
    """Send a transcript-based alert; never log the bot URL or token."""
    if not settings.telegram_bot_token or not settings.telegram_chats:
        logger.warning("Family alert not sent: Telegram is not configured")
        return False

    transcript = caller_transcript if caller_transcript is not None else caller_message
    transcript = transcript.strip() or "(No caller transcript recorded.)"
    signals = result.signals.model_dump()
    active_signals = [name for name, value in signals.items() if value is True or (name == "authority_claim" and value)]
    claimed_identity = " ".join((result.claimed_identity or "not stated").split())[:240]
    purpose = " ".join((result.caller_purpose or "not stated").split())[:240]
    summary = (
        f"Claimed identity: {claimed_identity}\n"
        f"Caller purpose: {purpose}\n"
        f"Signals: {', '.join(active_signals) if active_signals else 'none reported'}"
    )
    report_line = f"\nReport: {report_url}" if report_url else ""
    header = (
        "ScamShield call alert\n"
        f"Verdict: {result.verdict}; scam type: {result.scam_type}; action: {decision.action}\n"
        f"Summary:\n{summary}\nCaller transcript:\n"
    )
    # Telegram limits a message to 4096 characters; split long transcripts without dropping text.
    first_budget = max(500, 3600 - len(header) - len(report_line))
    transcript_parts = [transcript[index : index + first_budget] for index in range(0, len(transcript), first_budget)]
    if not transcript_parts:
        transcript_parts = [""]
    messages = [header + transcript_parts[0] + report_line]
    messages.extend(
        f"Caller transcript (continued):\n{transcript_parts[index]}"
        for index in range(1, len(transcript_parts))
    )
    url = f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage"
    sent = 0
    try:
        with httpx.Client(timeout=settings.http_timeout_seconds) as client:
            for chat_id in settings.telegram_chats:
                for message in messages:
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
