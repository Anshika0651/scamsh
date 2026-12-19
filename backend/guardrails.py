"""Code-owned call decisions and fixed spoken lines."""

from dataclasses import dataclass
from typing import Literal

from backend.config import Settings
from backend.schemas import AnalystExtraction, AnalysisResult

Action = Literal["continue_probing", "route", "take_message", "block_and_alert"]

# Change these together to tune code-owned classification; actions still obey guardrails.
DECISION_CONFIG = {
    "scam_risk": 0.9,
    "legit_risk": 0.1,
    "unsure_risk": 0.5,
    "minimum_independent_scam_signals": 2,
    "minimum_specific_purpose_characters": 8,
    "max_probe_turns": 4,
}

PRESSURE_OR_HARM_SIGNAL_FIELDS = (
    "secrecy",
    "pushes_channel_switch",
    "refuses_verification",
    "asks_sensitive_info",
    "asks_money_transfer",
    "asks_otp_or_remote_app",
)

OPENING_LINE = (
    "Hi, I'm the AI assistant taking calls for the account holder. "
    "Who's calling, and what's it about?"
)
FIXED_LINES = {
    "en": {
        "message_prompt": "Please leave a short message for the account holder now.",
        "take_message": "Thank you. This conversation will end now.",
        "block": "I can't help with that request. This conversation will end now.",
        "route": "Thank you. The account holder can verify through the official number. This call will end now.",
    },
    "ta": {
        "message_prompt": "கணக்கு வைத்திருப்பவருக்காக ஒரு சுருக்கமான செய்தியைச் சொல்லுங்கள்.",
        "take_message": "நன்றி. இந்த உரையாடல் இப்போது முடிகிறது.",
        "block": "அந்தக் கோரிக்கைக்கு உதவ முடியாது. இந்த உரையாடல் இப்போது முடிகிறது.",
        "route": "நன்றி. கணக்கு வைத்திருப்பவர் அதிகாரப்பூர்வ எண்ணின் மூலம் சரிபார்க்கலாம். இந்த அழைப்பு இப்போது முடியும்.",
    },
    "hi": {
        "message_prompt": "कृपया खाताधारक के लिए एक छोटा संदेश छोड़ें।",
        "take_message": "धन्यवाद। यह बातचीत अब समाप्त होगी।",
        "block": "इस अनुरोध में मदद करना संभव नहीं है। यह बातचीत अब समाप्त होगी।",
        "route": "धन्यवाद। खाताधारक आधिकारिक नंबर से पुष्टि कर सकते हैं। यह कॉल अब समाप्त होगी।",
    },
}


@dataclass(frozen=True)
class GuardrailDecision:
    action: Action
    closing_line: str | None = None
    message_prompt: str | None = None
    probe_prompt: str | None = None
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


def classify_extraction(extraction: AnalystExtraction) -> AnalysisResult:
    """Compute verdict and risk from extracted fields; the analyst does not choose them."""
    signals = extraction.signals
    pressure_or_harm = any(getattr(signals, name) for name in PRESSURE_OR_HARM_SIGNAL_FIELDS)
    scam = (
        signals.hard_trigger
        or (
            pressure_or_harm
            and (
                bool(signals.authority_claim)
                or signals.independent_scam_signal_count
                >= DECISION_CONFIG["minimum_independent_scam_signals"]
            )
        )
    )
    specific_purpose = bool(
        extraction.caller_purpose
        and len(" ".join(extraction.caller_purpose.split()))
        >= DECISION_CONFIG["minimum_specific_purpose_characters"]
    )
    positive_legit_evidence = (
        specific_purpose
        and bool(extraction.evidence_quotes)
        and signals.verification_compliance
        and signals.independent_scam_signal_count == 0
        and extraction.scam_type == "none"
    )

    if scam:
        verdict, risk = "scam", DECISION_CONFIG["scam_risk"]
    elif positive_legit_evidence:
        verdict, risk = "legit", DECISION_CONFIG["legit_risk"]
    else:
        verdict, risk = "unsure", DECISION_CONFIG["unsure_risk"]

    return AnalysisResult(
        **extraction.model_dump(),
        verdict=verdict,
        risk=risk,
    )


def decide_action(
    result: AnalysisResult,
    settings: Settings,
    caller_text: str = "",
    caller_turn_count: int = 1,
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
            reason="code-classified scam signals",
        )

    if signals.claims_emergency:
        return GuardrailDecision(
            action="take_message",
            closing_line=fixed["take_message"],
            message_prompt=fixed["message_prompt"],
            alert_family=True,
            reason="caller claims an emergency",
        )

    if result.verdict == "unsure" or result.scam_type != "none":
        if caller_turn_count < DECISION_CONFIG["max_probe_turns"]:
            fallback_probe = {
                "en": "What official number or website can we use to verify this?",
                "ta": "இதைச் சரிபார்க்க எந்த அதிகாரப்பூர்வ எண்ணை அல்லது இணையதளத்தைப் பயன்படுத்தலாம்?",
                "hi": "इसे जाँचने के लिए कौन सा आधिकारिक नंबर या वेबसाइट इस्तेमाल कर सकते हैं?",
            }[_language_of(caller_text)]
            return GuardrailDecision(
                action="continue_probing",
                probe_prompt=result.next_probe or fallback_probe,
                reason=(
                    "non-none scam type cannot route; continue verification"
                    if result.scam_type != "none"
                    else "unsure verdict; continue verification within probe limit"
                ),
            )
        return GuardrailDecision(
            action="take_message",
            closing_line=fixed["take_message"],
            message_prompt=fixed["message_prompt"],
            alert_family=True,
            reason="unsure verdict at probe limit",
        )

    trusted = _is_trusted_caller(result.claimed_identity, settings)
    preset = settings.strictness.casefold().strip()
    preset_allows_route = preset in {"professional", "student", "shopkeeper"}

    if result.verdict == "legit" and (trusted or preset_allows_route):
        return GuardrailDecision(
            action="route",
            closing_line=fixed["route"],
            reason="legit verdict and routing policy permits it",
        )

    # Unknown presets behave like the strictest preset so a typo cannot enable routing.
    return GuardrailDecision(
        action="take_message",
        closing_line=fixed["take_message"],
        message_prompt=fixed["message_prompt"],
        alert_family=True,
        reason="strictness setting requires screening",
    )
