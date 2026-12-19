"""Provider-backed transcript extraction; guardrails own verdict and risk."""

import json
import logging
from pathlib import Path
from typing import Callable

from pydantic import ValidationError

from backend.config import Settings
from backend.guardrails import classify_extraction
from backend.llm import RequestBudgetExceeded, gemini_text, groq_text
from backend.schemas import AnalystExtraction, AnalysisResult, Signals, unsure_result

logger = logging.getLogger(__name__)
PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "analyst.md"

GEMINI_RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "signals": {
            "type": "object",
            "properties": {
                "authority_claim": {"type": "string", "nullable": True},
                "urgency": {"type": "boolean"},
                "secrecy": {"type": "boolean"},
                "asks_otp_or_remote_app": {"type": "boolean"},
                "asks_money_transfer": {"type": "boolean"},
                "pushes_channel_switch": {"type": "boolean"},
                "refuses_verification": {"type": "boolean"},
                "asks_sensitive_info": {"type": "boolean"},
                "asks_pin_or_cvv": {"type": "boolean"},
                "claims_emergency": {"type": "boolean"},
                "verification_compliance": {"type": "boolean"},
            },
            "required": [
                "authority_claim",
                "urgency",
                "secrecy",
                "asks_otp_or_remote_app",
                "asks_money_transfer",
                "pushes_channel_switch",
                "refuses_verification",
                "asks_sensitive_info",
                "asks_pin_or_cvv",
                "claims_emergency",
                "verification_compliance",
            ],
        },
        "claimed_identity": {"type": "string", "nullable": True},
        "caller_purpose": {"type": "string", "nullable": True},
        "scam_type": {
            "type": "string",
            "enum": [
                "digital_arrest",
                "kyc_expiry",
                "courier",
                "electricity_disconnection",
                "loan_app",
                "fake_job",
                "other",
                "none",
            ],
        },
        "next_probe": {"type": "string"},
        "evidence_quotes": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "signals",
        "claimed_identity",
        "caller_purpose",
        "scam_type",
        "next_probe",
        "evidence_quotes",
    ],
}


def _make_prompt(conversation: list[dict[str, str]], retry: bool = False) -> str:
    prompt = PROMPT_PATH.read_text(encoding="utf-8")
    turns = json.dumps(conversation, ensure_ascii=False)
    correction = "\nReturn a corrected JSON object containing only the requested extracted fields.\n" if retry else "\n"
    return (
        f"{prompt}\n\nConversation turns as JSON data (roles are caller or assistant):\n"
        f"{turns}{correction}"
    )


def _normalized(value: str) -> str:
    return " ".join(value.casefold().split())


def _caller_text(conversation: list[dict[str, str]]) -> list[str]:
    return [turn["text"] for turn in conversation if turn["role"] == "caller"]


def _clean_extraction(
    extraction: AnalystExtraction,
    conversation: list[dict[str, str]],
) -> AnalystExtraction:
    callers = _caller_text(conversation)
    normalized_callers = [_normalized(text) for text in callers]

    quotes: list[str] = []
    for quote in extraction.evidence_quotes:
        normalized_quote = _normalized(quote)
        if normalized_quote and any(normalized_quote in caller for caller in normalized_callers):
            quotes.append(quote)
        else:
            logger.warning("Dropped analyst evidence quote that did not match a caller turn")

    identity = extraction.claimed_identity
    if identity and not any(_normalized(identity) in caller for caller in normalized_callers):
        logger.warning("Dropped analyst identity that did not match a caller turn")
        identity = None
    purpose = extraction.caller_purpose
    if purpose and not any(_normalized(purpose) in caller for caller in normalized_callers):
        logger.warning("Dropped analyst purpose that did not match a caller turn")
        purpose = None

    return extraction.model_copy(
        update={"claimed_identity": identity, "caller_purpose": purpose, "evidence_quotes": quotes}
    )


def _merge_signals(*items: Signals | None) -> Signals:
    present = [item for item in items if item is not None]
    if not present:
        return unsure_result().signals
    merged = present[0].model_dump()
    for item in present[1:]:
        newer = item.model_dump()
        for key, value in newer.items():
            if isinstance(value, bool):
                merged[key] = merged[key] or value
            else:
                merged[key] = value or merged[key]
    return Signals(**merged)


def _signals_from_raw(raw: str) -> Signals | None:
    """Preserve clear safety flags even when other extracted fields are malformed."""
    try:
        fields = json.loads(raw).get("signals")
    except (json.JSONDecodeError, AttributeError, TypeError):
        return None
    if not isinstance(fields, dict):
        return None
    boolean_fields = (
        "urgency",
        "secrecy",
        "asks_otp_or_remote_app",
        "asks_money_transfer",
        "pushes_channel_switch",
        "refuses_verification",
        "asks_sensitive_info",
        "asks_pin_or_cvv",
        "claims_emergency",
        "verification_compliance",
    )
    safe_fields = {key: fields.get(key) is True for key in boolean_fields}
    authority = fields.get("authority_claim")
    safe_fields["authority_claim"] = authority if isinstance(authority, str) else None
    return Signals(**safe_fields)


def _merge_extraction(
    previous: AnalysisResult | None,
    current: AnalystExtraction,
    observed_signals: Signals,
) -> AnalystExtraction:
    if previous is None:
        return current.model_copy(update={"signals": observed_signals})
    return AnalystExtraction(
        signals=observed_signals,
        claimed_identity=current.claimed_identity or previous.claimed_identity,
        caller_purpose=current.caller_purpose or previous.caller_purpose,
        scam_type=current.scam_type if current.scam_type != "none" else previous.scam_type,
        next_probe=current.next_probe,
        evidence_quotes=list(dict.fromkeys(previous.evidence_quotes + current.evidence_quotes)),
    )


def analyze_transcript(
    settings: Settings,
    conversation: list[dict[str, str]],
    previous: AnalysisResult | None = None,
    before_request: Callable[[], None] | None = None,
    before_groq_request: Callable[[], None] | None = None,
    diagnostics: dict | None = None,
) -> AnalysisResult:
    """Extract with Gemini, retry, then fall back to another Gemini model and Groq."""
    if diagnostics is not None:
        diagnostics.update(
            {
                "fallback_used": False,
                "provider": None,
                "fallbacks": [],
                "validation_error": [],
                "attempts": [],
            }
        )
    observed_signals = previous.signals if previous else None
    prompt = _make_prompt(conversation)
    providers = [
        ("gemini", settings.gemini_model, 2),
        ("gemini_fallback", settings.gemini_fallback_model, 1),
        ("groq", settings.groq_model, 1),
    ]
    last_provider: str | None = None

    for provider, model, tries in providers:
        if last_provider is not None and provider != last_provider and diagnostics is not None:
            diagnostics["fallbacks"].append({"from": last_provider, "to": provider})
        for attempt in range(1, tries + 1):
            response_diagnostics: dict = {"http_statuses": []}
            try:
                if provider.startswith("gemini"):
                    if before_request:
                        before_request()
                    raw = gemini_text(
                        settings,
                        prompt if attempt == 1 else _make_prompt(conversation, retry=True),
                        model=model,
                        response_json_schema=GEMINI_RESPONSE_SCHEMA,
                        diagnostics=response_diagnostics,
                    )
                else:
                    if before_groq_request:
                        before_groq_request()
                    raw = groq_text(
                        settings,
                        prompt,
                        max_completion_tokens=512,
                        response_json=True,
                        diagnostics=response_diagnostics,
                    )
                parsed_signals = _signals_from_raw(raw)
                observed_signals = _merge_signals(observed_signals, parsed_signals)
                extracted = AnalystExtraction.model_validate_json(raw)
                extracted = _clean_extraction(extracted, conversation)
                extracted = _merge_extraction(previous, extracted, _merge_signals(extracted.signals, observed_signals))
                result = classify_extraction(extracted)
                if diagnostics is not None:
                    diagnostics["provider"] = provider
                    diagnostics["attempts"].append(
                        {
                            "provider": provider,
                            "model": model,
                            "attempt": attempt,
                            "outcome": "valid_model_output",
                            **response_diagnostics,
                        }
                    )
                return result
            except RequestBudgetExceeded:
                raise
            except Exception as exc:
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if hasattr(exc, "errors"):
                    validation_error = str(exc)
                elif isinstance(exc, ValueError):
                    validation_error = str(exc)
                else:
                    validation_error = None
                record = {
                    "provider": provider,
                    "model": model,
                    "attempt": attempt,
                    "outcome": "failed",
                    "error_type": type(exc).__name__,
                    "http_status": status,
                    "validation_error": validation_error,
                    **response_diagnostics,
                }
                if diagnostics is not None:
                    diagnostics["attempts"].append(record)
                    if validation_error is not None:
                        diagnostics["validation_error"].append(record)
                raw = response_diagnostics.get("raw_output", "")
                if raw:
                    observed_signals = _merge_signals(observed_signals, _signals_from_raw(raw))
                logger.warning("Analyst %s attempt %d failed (%s)", provider, attempt, type(exc).__name__)
        last_provider = provider

    fallback = unsure_result()
    if observed_signals is not None:
        fallback = fallback.model_copy(update={"signals": observed_signals})
    result = classify_extraction(
        AnalystExtraction(
            signals=fallback.signals,
            claimed_identity=previous.claimed_identity if previous else None,
            caller_purpose=previous.caller_purpose if previous else None,
            scam_type=previous.scam_type if previous else "none",
            next_probe="",
            evidence_quotes=previous.evidence_quotes if previous else [],
        )
    )
    if diagnostics is not None:
        diagnostics["fallback_used"] = True
        diagnostics["provider"] = None
    logger.error("All analyst providers failed; using code-classified fallback")
    return result
