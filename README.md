# ScamShield

ScamShield is a prototype voice call screener for account holders and families who want an AI assistant to answer a browser-based call, ask verification questions, and alert family members when code guardrails call for an alert. It is a browser voice loop, not a connection to a mobile or landline telephone service.

The first spoken line discloses that the caller is speaking with an AI assistant. The caller uses push-to-talk; Chrome speech recognition turns the caller's speech into text, and the backend returns spoken replies and screening status.

## Architecture

```mermaid
flowchart LR
    B[Browser call page<br/>push-to-talk captions] -->|SpeechRecognition audio| G[Google speech recognition]
    G -->|recognized transcript| WS[FastAPI WebSocket]
    WS --> T[Talker<br/>Groq]
    WS --> A[Analyst<br/>Gemini, then configured fallbacks]
    A -->|signals, purpose, quotes, scam type| R[Code guardrails<br/>verdict and action]
    R --> T
    T -->|spoken text| E[Server edge-tts]
    E -->|audio bytes, or browser SpeechSynthesis fallback| B
    WS -->|transcripts and turn records| DB[(SQLite calls.db)]
    WS -->|backup transcript log| JL[(logs/calls.jsonl)]
    R -->|take_message or block_and_alert| TG[Telegram family alert]
    TG -->|report link| B
    D[Token-protected dashboard and reports] -->|read call and turn data| DB
```

The browser sends recognized text over a WebSocket. The backend runs the talker, analyst, and code guardrails, synthesizes reply audio, and stores transcript-only call records. The dashboard and reports read from SQLite. Telegram alerts are sent for `take_message` and `block_and_alert` decisions.

## Windows setup

Open PowerShell in the checked-out project directory:

```powershell
Set-Location C:\Users\anshi\scamsh
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
notepad .env
```

Set `GROQ_API_KEY` and `GEMINI_API_KEY`. Add Telegram credentials and chat IDs if family alerts are wanted. Replace the `DASHBOARD_TOKEN` example with a long random secret. `PUBLIC_BASE_URL` defaults to the local origin; set it to the tunnel's public HTTPS origin when using a tunnel so Telegram report links work remotely. Keep `.env` private.

Create the virtual environment and install dependencies:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

The default model IDs in `.env.example` are `openai/gpt-oss-20b` for Groq, `gemini-3.5-flash-lite` for Gemini, and `gemini-3.8-flash` as the Gemini fallback. They can be changed in `.env`.

## Run ScamShield

Start FastAPI from the project directory:

```powershell
Set-Location C:\Users\anshi\scamsh
.\.venv\Scripts\python.exe -m uvicorn backend.main:app --reload
```

Open these pages in Chrome:

- Call screener: <http://127.0.0.1:8000/call>
- Dashboard: <http://127.0.0.1:8000/dashboard>

The call page is public. The dashboard and report pages require `DASHBOARD_TOKEN`; the first visit can include `?token=...`, which sets an HttpOnly cookie and redirects to a clean URL. Reports are linked from the dashboard. The database is created at `data/calls.db`; transcript records are also appended to `logs/calls.jsonl` as a backup.

### Tunnel

The repository does not include or configure a tunnel client. Run the tunnel client you use and forward its public HTTPS endpoint to `http://127.0.0.1:8000`. Set `PUBLIC_BASE_URL` in `.env` to that public origin, then restart FastAPI. Friends can then open the tunnel origin with `/call`; Telegram report links use the same origin. Keep the dashboard token private.

## Design decisions

- **Two brains:** the talker produces caller-facing replies; the analyst extracts signals, scam type, claimed identity, purpose, verification probe, and evidence quotes.
- **LLM extracts, code decides:** `guardrails.py` computes verdict, risk, and action from analyst output and the call policy.
- **Probe before ending:** an unsure result continues verification while the caller has made fewer than four turns. At the limit, the action is `take_message` and the family is alerted; in the browser loop the fixed closing line is spoken and the session ends. Unsure never triggers `block_and_alert`.
- **Short analyst wait:** the talker's reply is held for up to 2.5 seconds for the analyst. A timely terminal result speaks its fixed closing line. A late result is applied at the start of the next caller turn.
- **Push-to-talk:** the caller holds the button while speaking and releases to send the recognized text. Always-on listening is not enabled.
- **Fixed safety language:** guardrails own disclosure and closing lines; free-form model output is filtered to spoken text.

## Evaluation results

These are synthetic evaluations and **single runs**, not repeated trials or statistical estimates. Tuning and held-out caller turns are LLM-played and can be more predictable than people. Gradual-reveal cases use scripted caller turns to control when scam details appear. The eval harness is text-only.

| Set | Run | Scenarios | Scam detection | Legit false positives | Unsure | Legit reached | Average decisive turn |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Tuning | [`run_20261219T204040Z`](eval/results/run_20261219T204040Z.md) | 30 | 14/15 (93.3%) | 0/10 (0%) | 11/30 (36.7%) | 4/10 | 2.11 (19 decisive) |
| Gradual reveal | [`run_20261219T204040Z`](eval/results/run_20261219T204040Z.md) | 6 | 6/6 (100%) | N/A (no legit cases) | 0/6 (0%) | N/A | 3.17 (6 decisive) |
| Held-out | [`run_20261219T205644Z`](eval/results/run_20261219T205644Z.md) | 8 | 3/4 (75.0%) | 0/2 (0%) | 1/8 (12.5%) | 2/2 | 2.29 (7 decisive) |

Held-out scenarios are kept separate from tuning. The `HOLD-SCAM-04` routing safety fix was made after this held-out result; its reported score remains the original 3/4. See [FAILURE_LOG.md](FAILURE_LOG.md).

To create new evaluation runs from PowerShell:

```powershell
python -m eval.run_eval
python -m eval.run_eval --include-gradual
python -m eval.run_eval --heldout-only
python -m eval.run_eval --include-heldout
```

The default run uses the 30 tuning scenarios. Held-out scenarios are included only with an explicit option; gradual scenarios are included with `--include-gradual`.

## Privacy

- Chrome's Web Speech API sends speech-recognition audio to Google, a third party; the call page displays this notice.
- ScamShield does not persist audio. SQLite and the JSONL backup contain recognized caller transcripts, assistant replies, analyst results, and call timing.
- Reports include caller transcript and analyst evidence. `/dashboard` and `/report/{call_id}` require `DASHBOARD_TOKEN`; reports are served with private, non-cacheable headers. Telegram report links contain the token so they open directly.
- Keep `.env`, the database, and logs private. `data/` and `logs/` are gitignored.

## What is not built

- Always-on listening and automatic restart after silence.
- Integration with PSTN, SIP, or a mobile carrier call path; the current interface is a browser microphone session.
- A live risk timeline on the dashboard.
- Human caller studies or repeated-run statistical evaluation.

## What changes at 1,000 users

The repository has no load test or capacity result showing that the current single-app, local SQLite design supports 1,000 users. Before making that claim, measure realistic concurrent calls and provider usage. At that scale, plan for shared database infrastructure instead of one local SQLite file, session state that works across multiple app instances, background queues for slow provider and Telegram work, and operational monitoring, access controls, and transcript-retention policies. Those are future design needs, not capabilities measured by this prototype.
