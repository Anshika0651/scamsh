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
