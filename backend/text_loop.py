"""Phase 1 terminal conversation loop; no audio or persistent storage."""

import time
from backend.analyst import analyze_transcript
from backend.config import Settings, get_settings
from backend.guardrails import decide_action
from backend.schemas import AnalysisResult
from backend.talker import first_line, reply
from backend.telegram_alerts import send_family_alert


def _unclear_reply(text: str) -> str | None:
    cleaned = text.strip()
    if len(cleaned) < 3 or not any(char.isalpha() or char.isdigit() for char in cleaned):
        has_tamil = any("\u0b80" <= char <= "\u0bff" for char in cleaned)
        has_hindi = any("\u0900" <= char <= "\u097f" for char in cleaned)
        if has_tamil:
            return "மன்னிக்கவும், புரியவில்லை. மீண்டும் சொல்ல முடியுமா?"
        if has_hindi:
            return "माफ़ कीजिए, मुझे समझ नहीं आया। क्या आप फिर से कहेंगे?"
        return "Sorry, I didn't catch that, could you repeat?"
    return None


def run_text_loop(settings: Settings | None = None) -> None:
    settings = settings or get_settings()
    conversation: list[dict[str, str]] = [
        {"role": "assistant", "text": first_line()},
    ]
    latest_analysis: AnalysisResult | None = None

    print(f"Assistant: {conversation[0]['text']}")
    print("Type /quit to end the demo. The conversation stays in memory only.\n")

    while True:
        try:
            caller_text = input("Caller: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nCall ended.")
            return

        if caller_text.casefold() in {"/quit", "/exit"}:
            print("Call ended.")
            return

        unclear = _unclear_reply(caller_text)
        if unclear:
            print(f"Assistant: {unclear}")
            continue

        conversation.append({"role": "caller", "text": caller_text})
        latest_analysis = analyze_transcript(settings, conversation, latest_analysis)
        caller_turn_count = sum(turn["role"] == "caller" for turn in conversation)
        decision = decide_action(
            latest_analysis,
            settings,
            caller_text,
            caller_turn_count=caller_turn_count,
        )

        start = time.perf_counter()
        spoken_reply = reply(settings, conversation, latest_analysis, decision)
        latency_ms = (time.perf_counter() - start) * 1000

        print(f"Assistant: {spoken_reply}")
        print(f"Talker latency: {latency_ms:.0f} ms")
        print(
            "Analyst (terminal only): "
            f"verdict={latest_analysis.verdict}, risk={latest_analysis.risk:.2f}, "
            f"scam_type={latest_analysis.scam_type}"
        )
        print(f"Guardrails (terminal only): {decision.action} ({decision.reason})")

        conversation.append({"role": "assistant", "text": spoken_reply})

        if decision.action == "take_message":
            try:
                caller_message = input("Short caller message (press Enter to skip): ").strip()
            except (EOFError, KeyboardInterrupt):
                caller_message = ""
            if caller_message:
                conversation.append({"role": "caller", "text": caller_message})
            if decision.closing_line:
                print(f"Assistant: {decision.closing_line}")
            if decision.alert_family:
                send_family_alert(settings, latest_analysis, decision, caller_message)
            print("Call ended.")
            return

        if decision.action == "block_and_alert":
            if decision.alert_family:
                send_family_alert(settings, latest_analysis, decision)
            print("Call ended.")
            return

        if decision.action == "route":
            print("Routing is allowed by policy. This text-only demo does not transfer calls.")
            return


def main() -> None:
    run_text_loop()


if __name__ == "__main__":
    main()
