"""Gemini analyst with JSON mode, validation, and a safe uncertain fallback."""

import json
import logging
from pathlib import Path
from typing import Callable

from backend.config import Settings
from backend.llm import RequestBudgetExceeded, gemini_text
from backend.schemas import AnalysisResult, Signals, unsure_result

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
        "risk": {"type": "number", "minimum": 0, "maximum": 1},
        "verdict": {"type": "string", "enum": ["scam", "legit", "unsure"]},
        "next_probe": {"type": "string"},
        "evidence_quotes": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "signals",
        "claimed_identity",
        "caller_purpose",
        "scam_type",
        "risk",
        "verdict",
        "next_probe",
        "evidence_quotes",
    ],
}


def _make_prompt(conversation: list[dict[str, str]], retry: bool = False) -> str:
    prompt = PROMPT_PATH.read_text(encoding="utf-8")
    turns = json.dumps(conversation, ensure_ascii=False)
    correction = (
        "\nYour previous response did not pass schema or evidence validation. "
        "Reassess the same conversation and return a corrected JSON object.\n"
        if retry
        else "\n"
    )
    return (
        f"{prompt}\n\nConversation turns as JSON data (roles are caller or assistant):\n"
        f"{turns}\n{correction}"
    )


def _validate_caller_evidence(result: AnalysisResult, conversation: list[dict[str, str]]) -> None:
    caller_text = [turn["text"] for turn in conversation if turn["role"] == "caller"]
    for quote in result.evidence_quotes:
        if not any(quote in turn for turn in caller_text):
            raise ValueError("evidence quote is not an exact caller substring")
    for phrase in (result.claimed_identity, result.caller_purpose):
        if phrase and not any(phrase in turn for turn in caller_text):
            raise ValueError("identity or purpose is not an exact caller substring")


def _merge_signals(*items: Signals | None) -> Signals:
    present = [item for item in items if item is not None]
    if not present:
        return unsure_result().signals
    merged = present[0].model_dump()
    for item in present[1:]:
        newer = item.model_dump()
        for key, value in newer.items():
            merged[key] = (merged[key] or value) if isinstance(value, bool) else (value or merged[key])
    return Signals(**merged)


def _signals_from_raw(raw: str) -> Signals | None:
    """Preserve clearly parsed flags even if the rest of a reply is invalid."""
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
    )
    safe_fields = {key: fields.get(key) is True for key in boolean_fields}
    authority = fields.get("authority_claim")
    safe_fields["authority_claim"] = authority if isinstance(authority, str) else None
    return Signals(**safe_fields)


def _aligned_data(data: dict, signals: Signals) -> dict:
    data["signals"] = signals.model_dump()
    if signals.hard_trigger or signals.independent_scam_signal_count >= 2:
        data["verdict"] = "scam"
        data["risk"] = max(0.71, float(data["risk"]))
    elif data["verdict"] == "scam" or (
        data["verdict"] == "legit" and signals.independent_scam_signal_count > 0
    ):
        data["verdict"] = "unsure"
        data["risk"] = 0.5
    return data


def _align_result_to_signals(result: AnalysisResult, signals: Signals) -> AnalysisResult:
    return AnalysisResult.model_validate(_aligned_data(result.model_dump(), signals))


def _merge_cumulative(previous: AnalysisResult | None, current: AnalysisResult) -> AnalysisResult:
    if previous is None:
        return current

    merged_signals = _merge_signals(previous.signals, current.signals)

    data = current.model_dump()
    data["signals"] = merged_signals.model_dump()
    data["claimed_identity"] = current.claimed_identity or previous.claimed_identity
    data["caller_purpose"] = current.caller_purpose or previous.caller_purpose
    data["evidence_quotes"] = list(dict.fromkeys(previous.evidence_quotes + current.evidence_quotes))
    if current.scam_type == "none" and previous.scam_type != "none":
        data["scam_type"] = previous.scam_type

    return AnalysisResult.model_validate(_aligned_data(data, merged_signals))


def analyze_transcript(
    settings: Settings,
    conversation: list[dict[str, str]],
    previous: AnalysisResult | None = None,
    before_request: Callable[[], None] | None = None,
    diagnostics: dict | None = None,
) -> AnalysisResult:
    """Ask Gemini for structured analysis, retry invalid output once, then fail safe."""
    observed_signals = previous.signals if previous else None
    if diagnostics is not None:
        diagnostics["fallback_used"] = False
        diagnostics["validation_error"] = []
        diagnostics["attempts"] = []

    for attempt in range(2):
        response_diagnostics: dict = {"http_statuses": []}
        try:
            if before_request:
                before_request()
            raw = gemini_text(
                settings,
                _make_prompt(conversation, retry=attempt == 1),
                response_json_schema=GEMINI_RESPONSE_SCHEMA,
                diagnostics=response_diagnostics,
            )
            parsed_signals = _signals_from_raw(raw)
            observed_signals = _merge_signals(observed_signals, parsed_signals)
            result = AnalysisResult.model_validate_json(raw)
            _validate_caller_evidence(result, conversation)
            result = _align_result_to_signals(result, _merge_signals(result.signals, observed_signals))
            if diagnostics is not None:
                diagnostics["attempts"].append(
                    {"attempt": attempt + 1, "outcome": "valid_model_output", **response_diagnostics}
                )
            return _merge_cumulative(previous, result)
        except RequestBudgetExceeded:
            raise
        except Exception as exc:
            # Provider response text can contain caller data; log only the exception class.
            logger.warning("Analyst attempt %d failed (%s)", attempt + 1, type(exc).__name__)
            if diagnostics is not None:
                if hasattr(exc, "errors"):
                    diagnostic = str(exc)
                elif isinstance(exc, ValueError):
                    diagnostic = str(exc)
                else:
                    diagnostic = "provider/runtime error; details omitted"
                status = getattr(getattr(exc, "response", None), "status_code", None)
                failure = {
                    "attempt": attempt + 1,
                    "error_type": type(exc).__name__,
                    "validation_error": diagnostic if isinstance(exc, ValueError) or hasattr(exc, "errors") else None,
                    "http_status": status,
                    **response_diagnostics,
                }
                diagnostics["attempts"].append({"outcome": "failed", **failure})
                if failure["validation_error"] is not None:
                    diagnostics["validation_error"].append(failure)
    logger.error("Analyst returned invalid output twice; using unsure fallback")
    if diagnostics is not None:
        diagnostics["fallback_used"] = True
    fallback = unsure_result()
    if observed_signals is not None:
        # Invalid JSON still cannot choose a verdict, but its explicit hard flags
        # remain visible to the code guardrails instead of being silently dropped.
        fallback = fallback.model_copy(update={"signals": observed_signals})
    return fallback
