"""Short, safe spoken replies for the text-only call loop."""

import json
import re
import unicodedata
from pathlib import Path
from typing import Callable

from backend.config import Settings
from backend.guardrails import GuardrailDecision, OPENING_LINE
from backend.llm import RequestBudgetExceeded, groq_text
from backend.schemas import AnalysisResult

PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "talker.md"


def first_line() -> str:
    """Keep the AI disclosure deterministic and before any caller interaction."""
    return OPENING_LINE


def _spoken_only(text: str) -> str:
    text = re.sub(r"<(think|analysis)>.*?</\1>", " ", text, flags=re.IGNORECASE | re.DOTALL)
    text = text.translate(
        str.maketrans(
            {
                "\u2018": "'",
                "\u2019": "'",
                "\u201c": '"',
                "\u201d": '"',
                "\u2014": "-",
                "\u2013": "-",
            }
        )
    )
    text = re.sub(r"\[[^\]]*\]", " ", text)
    text = re.sub(r"(?m)^\s*(?:[-*•]|\d+[.)])\s+", "", text)
    text = text.replace("**", "").replace("__", "").replace("`", "")
    text = text.replace("#", "").replace("*", "").replace("_", "")
    text = " ".join(text.split())
    text = "".join(char for char in text if unicodedata.category(char) != "So")
    last_end = max(text.rfind("."), text.rfind("?"), text.rfind("!"), text.rfind("।"))
    if last_end >= 0:
        text = text[: last_end + 1]
    else:
        return "Sorry, could you repeat that?"
    sentences = re.split(r"(?<=[.!?。！？])\s+", text.strip())
    return " ".join(sentence for sentence in sentences[:2] if sentence).strip()


def reply(
    settings: Settings,
    conversation: list[dict[str, str]],
    analysis: AnalysisResult,
    decision: GuardrailDecision,
    before_request: Callable[[], None] | None = None,
) -> str:
    """Generate a short reply; code-owned closure lines bypass free generation."""
    if decision.action == "continue_probing":
        return _spoken_only(decision.probe_prompt or "What official number or website can we use to verify this?")
    if decision.message_prompt:
        return decision.message_prompt
    if decision.closing_line:
        # Fixed safety language must never be paraphrased by a model.
        return decision.closing_line

    instructions = PROMPT_PATH.read_text(encoding="utf-8")
    context = {
        "conversation": conversation,
        "latest_caller_turn": next(
            (turn["text"] for turn in reversed(conversation) if turn["role"] == "caller"), ""
        ),
        "latest_analysis": analysis.model_dump(mode="json"),
        "guardrail_action": decision.action,
        "guardrail_reason_for_internal_use_only": decision.reason,
        "exact_code_closing_line": None,
    }
    prompt = (
        f"{instructions}\n\nApply these turn details and return only the spoken reply:\n"
        f"{json.dumps(context, ensure_ascii=False)}"
    )
    try:
        if before_request:
            before_request()
        generated = groq_text(settings, prompt, max_completion_tokens=128)
        return _spoken_only(generated) or "Sorry, could you repeat that?"
    except RequestBudgetExceeded:
        raise
    except Exception:
        # Keep a usable reply if the provider is briefly unavailable; never expose its error.
        return "Sorry, I'm having trouble responding. Could you repeat that?"
