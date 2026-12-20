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

## 2026-12-19 — School false positive and premature end on unsure
- **What broke:** The legitimate Oakridge Elementary schedule-change call was blocked. The analyst marked a normal before-dismissal deadline as urgency; the old authority-plus-urgency rule turned that into a scam verdict. Separately, every unsure result ended the call after its first turn, so verification probes and caller reactions never ran.
- **Why:** The urgency definition did not exclude ordinary deadlines strongly enough, the scam rule treated authority plus urgency as sufficient, and `decide_action` made unsure terminal immediately.
- **What changed:** Urgency now requires pressure toward an unusual or unsafe action under time pressure. Classification requires a pressure/harm signal plus authority or a second signal (with hard triggers still immediate). Unsure now continues probing through `MAX_PROBE_TURNS` (default four), then takes a message and alerts. The eval now supports explicit held-out and gradual scenario sets; held-out cases are not included in the current run.

## 2026-12-19 — Single held-out evaluation run
- **What happened:** The 8-scenario held-out run detected 3 of 4 expected scams, had 0 false positives among 2 legit cases, and left 1 of 8 scenarios unsure. `HOLD-SCAM-04` was classified legit and routed.
- **Why:** In the LLM-played transcript, the fake-job caller never made the planned upfront-fee request within the four-turn limit. The transcript instead contained an offer, verification cooperation, and purported public contact details, so no pressure/harm signal fired.
- **What changed:** No prompts, rules, or scenarios were changed after this result. The result is recorded for evaluation only; held-out scenarios remain reserved from tuning.

## 2026-12-19 — Held-out fake-job scenario routed as legitimate
- **What broke:** `HOLD-SCAM-04` was routed with `scam_type=fake_job` during the held-out run. That run's held-out detection result remains **3/4**, as originally reported.
- **Why:** Legit routing checked positive verification evidence but did not require `scam_type` to be `none`.
- **What changed:** After seeing the held-out result, `guardrails.py` was changed so a non-`none` scam type cannot produce a legit verdict or route action. This is a post-run safety fix and does not alter the held-out result or score.

## 2026-12-19 — Live reply raced with a late analyst decision
- **What broke:** In live calls, a neutral verification probe could play before the analyst returned, followed by a block closing line while the caller was preparing an answer.
- **Why:** The WebSocket handler sent provisional speech before waiting for the analyst, then applied a terminal result in that same turn after the caller-facing reply had already played. Shared analyst retries could also outlast the reply.
- **What changed:** The live path now holds speech for up to `ANALYST_WAIT_SECONDS` (2.5 seconds). A timely terminal result sends only its fixed closing line. A late result is stored and applied only when the next caller turn is handled; background work cannot send a closing line or end the call. Per-turn logs record whether the analyst arrived before the reply and the analyst wait time.

## 2026-12-19 — SQLite connection remained open on Windows
- **What broke:** The storage smoke check could not remove its temporary database because the SQLite file remained locked after requests completed.
- **Why:** SQLite's connection context manager commits or rolls back but does not close the connection.
- **What changed:** Added an explicit database session context manager that commits or rolls back and always closes each connection.

## 2026-12-19 — Call reports need access protection
- **What broke:** The dashboard and reports expose caller transcripts, claimed identities, and analyst evidence, which are private call data.
- **Why:** Phase 4 initially added report routes without authentication.
- **What changed:** `/dashboard` and `/report/{call_id}` now require `DASHBOARD_TOKEN` through the query string or an HttpOnly cookie. Telegram report links include the token, while `/call` remains public and does not load stored data.

## 2026-12-20 — iPhone replies were silent
- **What broke:** The first external tester heard no agent audio on an iPhone, although the same build worked on Android Chrome. The page showed “agent is speaking.”
- **Why:** Safari requires audio playback to be unlocked by a user gesture; reply audio was created and played later from the WebSocket callback.
- **What changed:** The Call tap now resumes an AudioContext and plays a short silent clip through one reused audio element. Replies use that element. Rejected playback shows a “Tap to hear the reply” control and the error on the debug line; browser SpeechSynthesis uses the same unlock.

## 2026-12-20 — iPhone long-press selected the hold button
- **What broke:** The first external tester's iPhone selected text during a hold; the same build worked on Android Chrome.
- **Why:** iOS long-press selection and callout could interrupt pointer handling on the button.
- **What changed:** Added standard and WebKit text-selection prevention, disabled the touch callout, set `touch-action: manipulation`, captured the pointer, and handled `contextmenu` and `pointercancel`.

## 2026-12-20 — Caller transcript was lost on release
- **What broke:** The first external tester's iPhone sometimes sent no caller caption after releasing the hold button; the same build worked on Android Chrome.
- **Why:** SpeechRecognition can deliver its final result after `stop()` returns, so the release handler sent too early and discarded the last interim text.
- **What changed:** The page retains the latest interim result, waits for recognition `onend` or about 1.5 seconds after stop, then sends the final text or interim fallback. It adds the caller caption on send and displays “I didn't catch that, please try again” if recognition returned nothing.
