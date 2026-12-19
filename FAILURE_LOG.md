# Failure log

## 2026-12-16 — Groq free-tier model unavailable
- **What broke:** The planned Llama model was no longer available on Groq's free tier.
- **Why:** The model ID selected during setup was no longer usable for free-tier requests.
- **What changed:** Switched the configured Groq model to `openai/gpt-oss-20b`, based on the current Groq model documentation. Phase 0 was then verified with Groq, Gemini, and Telegram.

## 2026-12-16 — Requests to `/` returned 404
- **What broke:** Opening the site root (`/`) returned HTTP 404.
- **Why:** Phase 0 intentionally exposes only the `/health` endpoint; no route was defined for `/`.
- **What changed:** No code change was needed. Use `/health` to check Phase 0.

## 2026-12-16 — Talker repeated its opening in the first reply
- **What broke:** The first generated talker reply repeated the AI disclosure and ended mid-sentence.
- **Why:** The terminal displayed the fixed opening but did not include it in the transcript sent to the talker.
- **What changed:** Added the opening to conversation context, clarified that later replies must not repeat it, and made the spoken-text filter discard incomplete final sentences.

## 2026-12-19 — Phase 2 analyst validation rejected otherwise usable outputs
- **What broke:** The diagnostic eval had 31 validation failures in 49 analyst attempts. The validator rejected outputs for verdict/risk-band mismatches, the model's verdict not meeting a two-signal rule, and identity/purpose text that was not an exact caller substring. The run also recorded repeated Gemini 503 responses: 29 HTTP 503 responses, including four analyst attempts that exhausted retries.
- **Why:** The LLM was being asked to choose verdict and risk while Pydantic also enforced those decisions. Exact substring checks treated harmless casing/spacing differences and partial speech-recognition text as fatal. The provider client retried transient failures without jitter and had no analyst failover path.
- **What changed:** The analyst now extracts signals and caller evidence only. `guardrails.py` computes verdict/risk in `DECISION_CONFIG`; validation covers structure and enum values. Evidence matching normalizes whitespace/case and drops/logs unmatched quotes, identity, and purpose rather than rejecting the whole output. Gemini retries now use exponential backoff with jitter, then try a second Gemini model and Groq; the eval records provider/fallback details.
