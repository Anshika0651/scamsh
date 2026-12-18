"""Code-owned call decisions and fixed spoken lines."""

from dataclasses import dataclass
from typing import Literal

from backend.config import Settings
from backend.schemas import AnalysisResult

Action = Literal["continue_probing", "route", "take_message", "block_and_alert"]

OPENING_LINE = (
    "Hi, I'm the AI assistant taking calls for the account holder. "
    "Who's calling, and what's it about?"
)
FIXED_LINES = {
    "en": {
        "message_prompt": "Please leave a short message for the account holder now.",
        "take_message": "Thank you. This conversation will end now.",
        "block": "I can't help with that request. This conversation will end now.",
    },
    "ta": {
        "message_prompt": "கணக்கு வைத்திருப்பவருக்காக ஒரு சுருக்கமான செய்தியைச் சொல்லுங்கள்.",
        "take_message": "நன்றி. இந்த உரையாடல் இப்போது முடிகிறது.",
        "block": "அந்தக் கோரிக்கைக்கு உதவ முடியாது. இந்த உரையாடல் இப்போது முடிகிறது.",
    },
    "hi": {
        "message_prompt": "कृपया खाताधारक के लिए एक छोटा संदेश छोड़ें।",
        "take_message": "धन्यवाद। यह बातचीत अब समाप्त होगी।",
        "block": "इस अनुरोध में मदद करना संभव नहीं है। यह बातचीत अब समाप्त होगी।",
    },
}


@dataclass(frozen=True)
class GuardrailDecision:
    action: Action
    closing_line: str | None = None
    message_prompt: str | None = None
    alert_family: bool = False
    reason: str = ""


def _normalize_name(value: str) -> str:
    return " ".join(value.casefold().split()).strip(" .,!?;:")


def _language_of(text: str) -> str:
    if any("\u0b80" <= char <= "\u0bff" for char in text):
        return "ta"
    if any("\u0900" <= char <= "\u097f" for char in text):
        return "hi"
    return "en"


def _is_trusted_caller(identity: str | None, settings: Settings) -> bool:
    if not identity:
        return False
    claimed = _normalize_name(identity)
    return any(claimed == _normalize_name(name) for name in settings.trusted_caller_names)


def decide_action(
    result: AnalysisResult,
    settings: Settings,
    caller_text: str = "",
) -> GuardrailDecision:
    """Apply non-negotiable safety rules without delegating choices to the LLM."""
    signals = result.signals
    fixed = FIXED_LINES[_language_of(caller_text)]

    if signals.hard_trigger:
        return GuardrailDecision(
            action="block_and_alert",
            closing_line=fixed["block"],
            alert_family=True,
            reason="hard trigger",
        )

    if result.verdict == "scam":
        return GuardrailDecision(
            action="block_and_alert",
            closing_line=fixed["block"],
            alert_family=True,
            reason="validated scam verdict",
        )

    if result.verdict == "unsure" or signals.claims_emergency:
        return GuardrailDecision(
            action="take_message",
            closing_line=fixed["take_message"],
            message_prompt=fixed["message_prompt"],
            alert_family=True,
            reason="unsure verdict or caller claims an emergency",
        )

    trusted = _is_trusted_caller(result.claimed_identity, settings)
    preset = settings.strictness.casefold().strip()
    preset_allows_route = preset in {"professional", "student", "shopkeeper"}

    if result.verdict == "legit" and (trusted or preset_allows_route):
        return GuardrailDecision(action="route", reason="legit verdict and routing policy permits it")

    # Unknown presets behave like the strictest preset so a typo cannot enable routing.
    return GuardrailDecision(
        action="take_message",
        closing_line=fixed["take_message"],
        message_prompt=fixed["message_prompt"],
        alert_family=True,
        reason="strictness setting requires screening",
    )
