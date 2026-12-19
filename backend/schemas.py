"""Typed analyst extraction and code-owned assessment models."""

from typing import Literal

from pydantic import BaseModel, ConfigDict


ScamType = Literal[
    "digital_arrest",
    "kyc_expiry",
    "courier",
    "electricity_disconnection",
    "loan_app",
    "fake_job",
    "other",
    "none",
]
Verdict = Literal["scam", "legit", "unsure"]


class Signals(BaseModel):
    model_config = ConfigDict(extra="forbid")

    authority_claim: str | None
    urgency: bool
    secrecy: bool
    asks_otp_or_remote_app: bool
    asks_money_transfer: bool
    pushes_channel_switch: bool
    refuses_verification: bool
    asks_sensitive_info: bool
    asks_pin_or_cvv: bool
    claims_emergency: bool
    verification_compliance: bool = False

    @property
    def hard_trigger(self) -> bool:
        return self.asks_otp_or_remote_app or self.asks_money_transfer or self.asks_pin_or_cvv

    @property
    def independent_scam_signal_count(self) -> int:
        # PIN/CVV is represented by asks_sensitive_info too; count it only once.
        return sum(
            (
                self.urgency,
                self.secrecy,
                self.asks_otp_or_remote_app,
                self.asks_money_transfer,
                self.pushes_channel_switch,
                self.refuses_verification,
                self.asks_sensitive_info,
            )
        )


class AnalystExtraction(BaseModel):
    """What the LLM extracts; verdict and risk are deliberately absent."""

    model_config = ConfigDict(extra="ignore")

    signals: Signals
    claimed_identity: str | None
    caller_purpose: str | None
    scam_type: ScamType
    next_probe: str
    evidence_quotes: list[str]


class AnalysisResult(AnalystExtraction):
    """Extraction plus the verdict and risk computed by guardrails.py."""

    risk: float
    verdict: Verdict


def unsure_result() -> AnalysisResult:
    """Safe extraction fallback after all model providers fail."""
    return AnalysisResult(
        signals=Signals(
            authority_claim=None,
            urgency=False,
            secrecy=False,
            asks_otp_or_remote_app=False,
            asks_money_transfer=False,
            pushes_channel_switch=False,
            refuses_verification=False,
            asks_sensitive_info=False,
            asks_pin_or_cvv=False,
            claims_emergency=False,
            verification_compliance=False,
        ),
        claimed_identity=None,
        caller_purpose=None,
        scam_type="none",
        next_probe="",
        evidence_quotes=[],
        risk=0.5,
        verdict="unsure",
    )
