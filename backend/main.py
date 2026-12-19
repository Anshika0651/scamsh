"""ScamShield health endpoint and Step 3A browser push-to-talk loop."""

import asyncio
import base64
import json
import logging
import secrets
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode

import httpx
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

from backend.analyst import analyze_transcript
from backend.config import Settings, get_settings
from backend.guardrails import decide_action, OPENING_LINE
from backend.llm import gemini_text, groq_text, provider_check
from backend.report_pages import dashboard_html, report_html
from backend.schemas import AnalysisResult, unsure_result
from backend import storage
from backend.talker import reply
from backend.telegram_alerts import send_family_alert
from backend.text_loop import _unclear_reply
from backend.tts import synthesize_speech

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
CALL_LOG = ROOT / "logs" / "calls.jsonl"
CALL_DB = ROOT / "data" / "calls.db"
CALL_HTML = ROOT / "frontend" / "call.html"
CALL_CONFIG = {
    "ANALYST_WAIT_SECONDS": 2.5,
}

app = FastAPI(title="ScamShield", version="0.4.0")


@app.middleware("http")
async def redact_dashboard_token_from_access_log(request: Request, call_next):
    if request.url.path == "/dashboard" or request.url.path.startswith("/report/"):
        params = parse_qs(request.scope.get("query_string", b"").decode("utf-8"), keep_blank_values=True)
        supplied = params.pop("token", [])
        request.scope.setdefault("state", {})["dashboard_query_token"] = supplied[0] if supplied else None
        request.scope["query_string"] = urlencode(params, doseq=True).encode("utf-8")
    return await call_next(request)


@dataclass
class CallSession:
    call_id: str
    language: str
    conversation: list[dict[str, str]] = field(default_factory=list)
    latest_analysis: AnalysisResult | None = None
    caller_turn_count: int = 0
    pending_analysis_task: asyncio.Task | None = None
    pending_analysis_diagnostics: dict = field(default_factory=dict)
    pending_analysis_turn: int | None = None


@app.get("/call")
def call_page() -> FileResponse:
    return FileResponse(CALL_HTML, media_type="text/html; charset=utf-8")


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard_page(request: Request):
    auth_response = _authorize_dashboard(request)
    if auth_response is not None:
        return auth_response
    calls = storage.list_calls(CALL_DB, legacy_jsonl_path=CALL_LOG)
    return HTMLResponse(dashboard_html(calls), headers={"Cache-Control": "no-store, private", "Referrer-Policy": "no-referrer"})


@app.get("/report/{call_id}", response_class=HTMLResponse)
def report_page(call_id: str, request: Request):
    auth_response = _authorize_dashboard(request)
    if auth_response is not None:
        return auth_response
    call = storage.get_call(CALL_DB, call_id, legacy_jsonl_path=CALL_LOG)
    if call is None:
        raise HTTPException(status_code=404, detail="Call report not found")
    return HTMLResponse(report_html(call), headers={"Cache-Control": "no-store, private", "Referrer-Policy": "no-referrer"})


def _authorize_dashboard(request: Request):
    expected = get_settings().dashboard_token
    if not expected:
        raise HTTPException(status_code=403, detail="Dashboard access is not configured")
    query_token = getattr(request.state, "dashboard_query_token", None)
    valid_cookie = secrets.compare_digest(request.cookies.get("scamshield_dashboard", ""), expected)
    valid_query = bool(query_token) and secrets.compare_digest(query_token, expected)
    if valid_cookie:
        if query_token is not None:
            return RedirectResponse(request.url.path, status_code=303, headers={"Referrer-Policy": "no-referrer"})
        return None
    if not valid_query:
        raise HTTPException(status_code=403, detail="A valid dashboard token is required")
    response = RedirectResponse(request.url.path, status_code=303, headers={"Referrer-Policy": "no-referrer"})
    response.set_cookie(
        "scamshield_dashboard",
        expected,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="lax",
        max_age=12 * 60 * 60,
        path="/",
    )
    return response


@app.get("/health")
def health(telegram: bool = Query(default=False)) -> dict:
    """Check both model providers; Telegram sends only on explicit opt-in."""
    settings = get_settings()
    checks = {
        "groq": provider_check("Groq", lambda: groq_text(settings, "Reply with exactly: OK")),
        "gemini": provider_check("Gemini", lambda: gemini_text(settings, "Reply with exactly: OK")),
    }

    if telegram:
        checks["telegram"] = _telegram_test(settings)
    else:
        checks["telegram"] = {"tested": False, "message": "Use ?telegram=true to send a test."}

    return {"status": "ok" if all(item.get("ok", True) for item in checks.values()) else "degraded", "checks": checks}


async def _prepare_audio(text: str, language: str) -> tuple[str | None, float, str]:
    started = time.perf_counter()
    try:
        audio = await synthesize_speech(text, language)
        return base64.b64encode(audio).decode("ascii"), (time.perf_counter() - started) * 1000, "edge-tts"
    except Exception as exc:
        # Provider exceptions can contain request details; keep only the exception class.
        logger.warning("edge-tts failed (%s); using browser speech synthesis", type(exc).__name__)
        return None, (time.perf_counter() - started) * 1000, "browser-speech-synthesis"


async def _send_speech(
    websocket: WebSocket,
    *,
    text: str,
    language: str,
    call_id: str,
    turn: int,
    action: str,
    analysis: AnalysisResult | None,
    final: bool = False,
    awaiting_message_after: bool = False,
) -> tuple[float, str]:
    audio_b64, latency_ms, tts_provider = await _prepare_audio(text, language)
    await websocket.send_json(
        {
            "type": "speech",
            "call_id": call_id,
            "turn": turn,
            "reply_text": text,
            "analysis": analysis.model_dump(mode="json") if analysis else None,
            "action": action,
            "language": language,
            "audio_base64": audio_b64,
            "audio_mime": "audio/mpeg" if audio_b64 else None,
            "tts_provider": tts_provider,
            "is_final": final,
            "awaiting_message_after": awaiting_message_after,
        }
    )
    return latency_ms, tts_provider


async def _wait_playback_done(websocket: WebSocket) -> dict:
    while True:
        event = await asyncio.wait_for(websocket.receive_json(), timeout=120)
        if event.get("type") == "playback_done":
            return event
        if event.get("type") == "hangup":
            raise WebSocketDisconnect(code=1000)


async def _receive_message(websocket: WebSocket) -> tuple[str, float]:
    await websocket.send_json({"type": "awaiting_message"})
    try:
        event = await asyncio.wait_for(websocket.receive_json(), timeout=45)
    except asyncio.TimeoutError:
        return "", 0.0
    if event.get("type") == "transcript":
        return str(event.get("text", "")).strip(), float(event.get("stt_to_send_ms", 0))
    return "", 0.0


def _append_call_log(record: dict) -> None:
    CALL_LOG.parent.mkdir(parents=True, exist_ok=True)
    with CALL_LOG.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


async def _log_turn(record: dict) -> None:
    # Persist text only to JSONL and SQLite; audio remains in memory and is discarded.
    await asyncio.to_thread(_append_call_log, record)
    try:
        await asyncio.to_thread(storage.save_turn, CALL_DB, record, CALL_LOG)
    except Exception as exc:
        logger.error("SQLite call logging failed (%s); JSONL backup was retained", type(exc).__name__)


def _caller_transcript(conversation: list[dict[str, str]]) -> str:
    return "\n".join(turn["text"] for turn in conversation if turn.get("role") == "caller")


def _report_url(settings: Settings, call_id: str) -> str:
    base = settings.public_base_url.strip().rstrip("/") or "http://127.0.0.1:8000"
    token = settings.dashboard_token
    token_query = f"?token={quote(token, safe='')}" if token else ""
    return f"{base}/report/{call_id}{token_query}"


async def _mark_call_ended(call_id: str, action: str) -> None:
    try:
        await asyncio.to_thread(
            storage.finish_call,
            CALL_DB,
            call_id,
            datetime.now(timezone.utc).isoformat(),
            action,
            CALL_LOG,
        )
    except Exception as exc:
        logger.error("SQLite call finalization failed (%s)", type(exc).__name__)


def _analyze_timed(
    settings: Settings,
    conversation: list[dict[str, str]],
    previous: AnalysisResult | None,
    diagnostics: dict,
) -> tuple[AnalysisResult, float]:
    started = time.perf_counter()
    result = analyze_transcript(settings, conversation, previous, diagnostics=diagnostics)
    return result, (time.perf_counter() - started) * 1000


def _reply_timed(settings, conversation, analysis, decision) -> tuple[str, float]:
    started = time.perf_counter()
    spoken = reply(settings, conversation, analysis, decision)
    return spoken, (time.perf_counter() - started) * 1000


def _terminal_action(action: str) -> bool:
    return action in {"route", "take_message", "block_and_alert"}


@app.websocket("/ws/call")
async def call_socket(websocket: WebSocket) -> None:
    await websocket.accept()
    try:
        start = await websocket.receive_json()
        if start.get("type") != "start":
            await websocket.send_json({"type": "error", "message": "Start a call session first."})
            await websocket.close(code=1008)
            return

        language = start.get("language")
        language = language if language in {"en-IN", "ta-IN"} else "en-IN"
        session = CallSession(
            call_id=str(uuid.uuid4()),
            language=language,
            conversation=[{"role": "assistant", "text": OPENING_LINE}],
        )
        await asyncio.to_thread(
            storage.create_call,
            CALL_DB,
            session.call_id,
            datetime.now(timezone.utc).isoformat(),
            language,
            CALL_LOG,
        )
        await _send_speech(
            websocket,
            text=OPENING_LINE,
            language=session.language,
            call_id=session.call_id,
            turn=0,
            action="session_started",
            analysis=None,
        )
        await _wait_playback_done(websocket)
        settings = get_settings()

        while True:
            incoming = await websocket.receive_json()
            if incoming.get("type") == "hangup":
                await _mark_call_ended(session.call_id, "hangup")
                await websocket.send_json({"type": "ended", "call_id": session.call_id})
                return
            if incoming.get("type") != "transcript":
                continue

            caller_text = str(incoming.get("text", "")).strip()
            stt_to_send_ms = max(0.0, float(incoming.get("stt_to_send_ms", 0)))
            if not caller_text:
                continue

            session.caller_turn_count += 1
            session.conversation.append({"role": "caller", "text": caller_text})
            turn = session.caller_turn_count
            diagnostics: dict = {}
            analyst_ms = 0.0
            analyst_wait_ms = 0.0
            analyst_arrived_before_reply = False
            late_result_for_turn = None
            current_analysis: AnalysisResult | None = None
            caller_message = ""

            # A timed-out result is consumed only after the caller starts another turn.
            if session.pending_analysis_task is not None:
                wait_started = time.perf_counter()
                pending_result, analyst_ms = await session.pending_analysis_task
                analyst_wait_ms += (time.perf_counter() - wait_started) * 1000
                current_analysis = pending_result
                diagnostics = session.pending_analysis_diagnostics
                late_result_for_turn = session.pending_analysis_turn
                session.latest_analysis = pending_result
                session.pending_analysis_task = None
                session.pending_analysis_diagnostics = {}
                session.pending_analysis_turn = None
                pending_decision = decide_action(
                    pending_result,
                    settings,
                    caller_text,
                    caller_turn_count=turn,
                )
                if _terminal_action(pending_decision.action):
                    current_decision = pending_decision
                    action = current_decision.action
                    closing = current_decision.closing_line or "Thank you. This conversation will end now."
                    tts_ms, tts_provider = await _send_speech(
                        websocket,
                        text=closing,
                        language=session.language,
                        call_id=session.call_id,
                        turn=turn,
                        action=action,
                        analysis=current_analysis,
                        final=True,
                    )
                    session.conversation.append({"role": "assistant", "text": closing})
                    playback = await _wait_playback_done(websocket)
                    await _log_turn(
                        {
                            "timestamp": datetime.now(timezone.utc).isoformat(),
                            "call_id": session.call_id,
                            "turn": turn,
                            "transcript": caller_text,
                            "reply": closing,
                            "analyst": current_analysis.model_dump(mode="json"),
                            "fallback_used": bool(diagnostics.get("fallback_used", False)),
                            "analyst_provider": diagnostics.get("provider"),
                            "analyst_fallbacks": diagnostics.get("fallbacks", []),
                            "late_result_for_turn": late_result_for_turn,
                            "analyst_arrived_before_reply": True,
                            "analyst_wait_ms": analyst_wait_ms,
                            "action": action,
                            "call_ended": True,
                            "latency_ms": {
                                "stt_to_send": stt_to_send_ms,
                                "talker": 0.0,
                                "analyst": analyst_ms,
                                "tts_generation": tts_ms,
                                "tts_playback": float(playback.get("playback_ms", 0)),
                                "tts_provider": tts_provider,
                            },
                        }
                    )
                    if action in {"take_message", "block_and_alert"}:
                        await asyncio.to_thread(
                            send_family_alert,
                            settings,
                            current_analysis,
                            current_decision,
                            caller_transcript=_caller_transcript(session.conversation),
                            report_url=_report_url(settings, session.call_id),
                        )
                    await websocket.send_json({"type": "ended", "call_id": session.call_id})
                    await websocket.close(code=1000)
                    return

            unclear = _unclear_reply(caller_text)
            if unclear:
                talker_ms = 0.0
                spoken = unclear
                analyst_arrived_before_reply = current_analysis is not None
                current_decision = decide_action(
                    session.latest_analysis or unsure_result(),
                    settings,
                    caller_text,
                    caller_turn_count=turn,
                )
                # Unclear speech cannot trigger an end-call decision from a late result.
                tts_ms, tts_provider = await _send_speech(
                    websocket,
                    text=spoken,
                    language=session.language,
                    call_id=session.call_id,
                    turn=turn,
                    action="continue_probing",
                    analysis=session.latest_analysis,
                )
                session.conversation.append({"role": "assistant", "text": spoken})
                playback = await _wait_playback_done(websocket)
                await _log_turn(
                    {
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        "call_id": session.call_id,
                        "turn": turn,
                        "transcript": caller_text,
                        "reply": spoken,
                        "analyst": current_analysis.model_dump(mode="json") if current_analysis else None,
                        "fallback_used": bool(diagnostics.get("fallback_used", False)),
                        "action": "continue_probing",
                        "late_result_for_turn": late_result_for_turn,
                        "analyst_arrived_before_reply": analyst_arrived_before_reply,
                        "analyst_wait_ms": analyst_wait_ms,
                        "latency_ms": {
                            "stt_to_send": stt_to_send_ms,
                            "talker": talker_ms,
                            "analyst": analyst_ms,
                            "tts_generation": tts_ms,
                            "tts_playback": float(playback.get("playback_ms", 0)),
                            "tts_provider": tts_provider,
                        },
                    }
                )
                continue

            analysis_transcript = [dict(item) for item in session.conversation]
            previous_analysis = session.latest_analysis
            provisional_analysis = previous_analysis or unsure_result()
            provisional_decision = decide_action(
                provisional_analysis,
                settings,
                caller_text,
                caller_turn_count=turn,
            )
            current_decision = provisional_decision
            current_analysis = None

            turn_diagnostics: dict = {}
            talker_ms = 0.0
            if _terminal_action(provisional_decision.action):
                # A prior analyst result already requires a safe end at this turn limit.
                current_analysis = provisional_analysis
                analyst_arrived_before_reply = True
                selected_reply = provisional_decision.closing_line or "Thank you. This conversation will end now."
            else:
                analyst_task = asyncio.create_task(
                    asyncio.to_thread(
                        _analyze_timed,
                        settings,
                        analysis_transcript,
                        previous_analysis,
                        turn_diagnostics,
                    )
                )
                provisional_talker_task = asyncio.create_task(
                    asyncio.to_thread(
                        _reply_timed,
                        settings,
                        session.conversation,
                        provisional_analysis,
                        provisional_decision,
                    )
                )
                analyst_wait_started = time.perf_counter()
                done, _ = await asyncio.wait(
                    {analyst_task}, timeout=CALL_CONFIG["ANALYST_WAIT_SECONDS"]
                )
                analyst_wait_ms += (time.perf_counter() - analyst_wait_started) * 1000
                analyst_arrived_before_reply = analyst_task in done

                if analyst_arrived_before_reply:
                    current_analysis, analyst_ms = await analyst_task
                    diagnostics = turn_diagnostics
                    session.latest_analysis = current_analysis
                    current_decision = decide_action(
                        current_analysis,
                        settings,
                        caller_text,
                        caller_turn_count=turn,
                    )
                    if _terminal_action(current_decision.action):
                        selected_reply = current_decision.closing_line or "Thank you. This conversation will end now."
                    else:
                        if not provisional_talker_task.done():
                            provisional_talker_task.cancel()
                        selected_reply, talker_ms = await asyncio.to_thread(
                            _reply_timed,
                            settings,
                            session.conversation,
                            current_analysis,
                            current_decision,
                        )
                else:
                    selected_reply, talker_ms = await provisional_talker_task
                    diagnostics = turn_diagnostics
                    session.pending_analysis_task = analyst_task
                    session.pending_analysis_diagnostics = turn_diagnostics
                    session.pending_analysis_turn = turn

            if current_analysis is None and not analyst_arrived_before_reply:
                current_decision = provisional_decision

            tts_ms, tts_provider = await _send_speech(
                websocket,
                text=selected_reply,
                language=session.language,
                call_id=session.call_id,
                turn=turn,
                action=current_decision.action,
                analysis=current_analysis or previous_analysis,
                final=_terminal_action(current_decision.action),
            )
            session.conversation.append({"role": "assistant", "text": selected_reply})
            playback = await _wait_playback_done(websocket)

            if _terminal_action(current_decision.action):
                await _log_turn(
                    {
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        "call_id": session.call_id,
                        "turn": turn,
                        "transcript": caller_text,
                        "reply": selected_reply,
                        "analyst": current_analysis.model_dump(mode="json") if current_analysis else None,
                        "fallback_used": bool(diagnostics.get("fallback_used", False)),
                        "analyst_provider": diagnostics.get("provider"),
                        "analyst_fallbacks": diagnostics.get("fallbacks", []),
                        "analyst_arrived_before_reply": analyst_arrived_before_reply,
                        "analyst_wait_ms": analyst_wait_ms,
                        "action": current_decision.action,
                        "call_ended": True,
                        "latency_ms": {
                            "stt_to_send": stt_to_send_ms,
                            "talker": talker_ms,
                            "analyst": analyst_ms,
                            "tts_generation": tts_ms,
                            "tts_playback": float(playback.get("playback_ms", 0)),
                            "tts_provider": tts_provider,
                        },
                    }
                )
                if current_decision.action in {"take_message", "block_and_alert"}:
                    await asyncio.to_thread(
                        send_family_alert,
                        settings,
                        current_analysis,
                        current_decision,
                        caller_transcript=_caller_transcript(session.conversation),
                        report_url=_report_url(settings, session.call_id),
                    )
                await websocket.send_json({"type": "ended", "call_id": session.call_id})
                await websocket.close(code=1000)
                return

            session.latest_analysis = current_analysis or session.latest_analysis
            await _log_turn(
                {
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "call_id": session.call_id,
                    "turn": turn,
                    "transcript": caller_text,
                    "reply": selected_reply,
                    "analyst": current_analysis.model_dump(mode="json") if current_analysis else None,
                    "fallback_used": bool(diagnostics.get("fallback_used", False)),
                    "analyst_provider": diagnostics.get("provider"),
                    "analyst_fallbacks": diagnostics.get("fallbacks", []),
                    "analyst_arrived_before_reply": analyst_arrived_before_reply,
                    "analyst_wait_ms": analyst_wait_ms,
                    "late_result_for_turn": late_result_for_turn,
                    "action": current_decision.action,
                    "latency_ms": {
                        "stt_to_send": stt_to_send_ms,
                        "talker": talker_ms,
                        "analyst": analyst_ms,
                        "tts_generation": tts_ms,
                        "tts_playback": float(playback.get("playback_ms", 0)),
                        "tts_provider": tts_provider,
                    },
                }
            )
    except WebSocketDisconnect:
        return
    except Exception as exc:
        logger.warning("Call WebSocket ended after error (%s)", type(exc).__name__)
        try:
            await websocket.send_json({"type": "error", "message": "The call ended because of a server error."})
            await websocket.close(code=1011)
        except Exception:
            pass


def _telegram_test(settings: Settings) -> dict:
    """Send one explicit test message to each configured chat ID."""
    if not settings.telegram_bot_token or not settings.telegram_chats:
        return {"tested": True, "ok": False, "error": "missing_configuration"}

    url = f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage"
    delivered = 0
    try:
        with httpx.Client(timeout=settings.http_timeout_seconds) as client:
            for chat_id in settings.telegram_chats:
                response = client.post(
                    url,
                    json={"chat_id": chat_id, "text": "ScamShield Phase 0 Telegram test."},
                )
                response.raise_for_status()
                if not response.json().get("ok"):
                    raise httpx.HTTPStatusError(
                        "Telegram rejected the message", request=response.request, response=response
                    )
                delivered += 1
    except Exception as exc:
        # Do not include the URL, response body, or exception string: the URL carries the bot token.
        logger.warning("Telegram health check failed (%s)", type(exc).__name__)
        return {"tested": True, "ok": False, "error": "telegram_request_failed", "delivered": delivered}

    return {"tested": True, "ok": True, "delivered": delivered}
