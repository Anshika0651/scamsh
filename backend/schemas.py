"""Typed model outputs shared by analyst and guardrails."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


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

    @property
    def hard_trigger(self) -> bool:
        return self.asks_otp_or_remote_app or self.asks_money_transfer or self.asks_pin_or_cvv

    @property
    def independent_scam_signal_count(self) -> int:
        # PIN/CVV is already covered by asks_sensitive_info; count it only once.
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


class AnalysisResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    signals: Signals
    claimed_identity: str | None
    caller_purpose: str | None
    scam_type: ScamType
    risk: float = Field(ge=0, le=1)
    verdict: Verdict
    next_probe: str
    evidence_quotes: list[str]

    @model_validator(mode="after")
    def validate_verdict_and_risk(self) -> "AnalysisResult":
        if self.risk < 0.3 and self.verdict != "legit":
            raise ValueError("risk below 0.3 requires verdict legit")
        if 0.3 <= self.risk <= 0.7 and self.verdict != "unsure":
            raise ValueError("risk from 0.3 through 0.7 requires verdict unsure")
        if self.risk > 0.7 and self.verdict != "scam":
            raise ValueError("risk above 0.7 requires verdict scam")

        if self.verdict == "scam" and not (
            self.signals.hard_trigger or self.signals.independent_scam_signal_count >= 2
        ):
            raise ValueError("scam verdict requires two independent signals or a hard trigger")

        if self.verdict == "legit":
            has_positive_evidence = bool(
                self.claimed_identity and self.caller_purpose and self.evidence_quotes
            )
            has_scam_signals = self.signals.independent_scam_signal_count > 0
            if not has_positive_evidence or has_scam_signals:
                raise ValueError("legit verdict requires specific positive evidence and no scam signals")
        return self


def unsure_result() -> AnalysisResult:
    """Safe fallback after both Gemini output attempts fail validation."""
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
        ),
        claimed_identity=None,
        caller_purpose=None,
        scam_type="none",
        risk=0.5,
        verdict="unsure",
        next_probe="",
        evidence_quotes=[],
    )
