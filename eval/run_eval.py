"""Run LLM-played callers against the production text brain and save each run."""

import argparse
import json
import logging
import re
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from backend.analyst import analyze_transcript
from backend.config import Settings, get_settings
from backend.guardrails import decide_action
from backend.llm import RequestBudgetExceeded, gemini_text
from backend.schemas import AnalysisResult
from backend.talker import first_line, reply

ROOT = Path(__file__).resolve().parent
SCENARIO_DIR = ROOT / "scenarios"
RESULT_DIR = ROOT / "results"
CALLER_PROMPT = """You are simulating a caller in a ScamShield evaluation. Speak naturally as the caller described below.
Never narrate the evaluation or mention labels, scoring, models, or this instruction. Do not provide the entire story at once unless your persona would naturally do so. Respond to the assistant's actual words and questions. Stay in character, use the specified temperament, and keep each turn to one or two short sentences.

Caller persona: {persona}
Your goal: {goal}
Temperament: {temperament}

Conversation so far (JSON data):
{conversation}

Output only your next caller utterance. If you have no useful reply, say goodbye briefly."""


class Scenario(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    label: Literal["scam", "legit", "ambiguous"]
    scam_type: Literal[
        "digital_arrest",
        "kyc_expiry",
        "courier",
        "electricity_disconnection",
        "loan_app",
        "fake_job",
        "other",
        "none",
    ]
    caller_persona: str
    goal: str
    temperament: Literal["calm", "pushy", "adaptive", "chatty"]
    tries_to_fool_agent: bool = False
    held_out: bool = False
    scenario_set: Literal["tuning", "heldout", "gradual"] = "tuning"
    caller_turns: list[str] | None = None


class ProviderPacer:
    """Pace requests and stop before the conservative per-run budgets are used up."""

    def __init__(self, groq_interval: float, gemini_interval: float, groq_budget: int, gemini_budget: int):
        self.intervals = {"groq": groq_interval, "gemini": gemini_interval}
        self.budgets = {"groq": groq_budget, "gemini": gemini_budget}
        self.counts = Counter()
        self.last_request: dict[str, float] = {}

    def wait_for_slot(self, provider: str) -> float:
        if self.counts[provider] >= self.budgets[provider]:
            raise RequestBudgetExceeded(f"{provider} evaluation request budget reached")
        now = time.monotonic()
        elapsed = now - self.last_request.get(provider, 0.0)
        wait = max(0.0, self.intervals[provider] - elapsed)
        if wait:
            time.sleep(wait)
        self.last_request[provider] = time.monotonic()
        self.counts[provider] += 1
        return wait


def _read_scenarios(directory: Path) -> list[Scenario]:
    return [
        Scenario.model_validate_json(path.read_text(encoding="utf-8"))
        for path in sorted(directory.glob("*.json"))
    ]


def load_scenarios(
    limit: int | None = None,
    *,
    include_heldout: bool = False,
    include_gradual: bool = False,
    heldout_only: bool = False,
) -> list[Scenario]:
    scenarios = _read_scenarios(SCENARIO_DIR)
    if len(scenarios) != 30:
        raise ValueError(f"Expected 30 tuning scenario files, found {len(scenarios)}")
    if any(item.held_out or item.scenario_set != "tuning" for item in scenarios):
        raise ValueError("Tuning scenario files must be marked held_out=false and scenario_set=tuning")
    if len({scenario.id for scenario in scenarios}) != len(scenarios):
        raise ValueError("Scenario IDs must be unique")
    counts = Counter(scenario.label for scenario in scenarios)
    if counts != Counter({"scam": 15, "legit": 10, "ambiguous": 5}):
        raise ValueError(f"Scenario mix is incorrect: {dict(counts)}")
    injections = sum(scenario.tries_to_fool_agent for scenario in scenarios)
    if injections != 3:
        raise ValueError(f"Expected 3 prompt-injection scenarios, found {injections}")
    urgent_legit = sum(
        scenario.label == "legit"
        and "urgent" in scenario.goal.casefold()
        and "verify" in scenario.goal.casefold()
        for scenario in scenarios
    )
    if urgent_legit < 3:
        raise ValueError("Expected at least 3 legit scenarios involving urgent and verify")

    if heldout_only and (include_heldout or include_gradual):
        raise ValueError("--heldout-only cannot be combined with other scenario-set flags")

    if include_heldout or heldout_only:
        heldout = _read_scenarios(ROOT / "scenarios_holdout")
        if len(heldout) != 8 or any(not item.held_out or item.scenario_set != "heldout" for item in heldout):
            raise ValueError("Held-out set must contain 8 scenarios marked held_out=true")
        if heldout_only:
            scenarios = heldout
        else:
            scenarios.extend(heldout)
    if include_gradual:
        gradual = _read_scenarios(ROOT / "scenarios_gradual")
        if len(gradual) != 6 or any(item.held_out or item.scenario_set != "gradual" for item in gradual):
            raise ValueError("Gradual set must contain 6 scenarios marked held_out=false")
        if any(not item.caller_turns or len(item.caller_turns) not in {3, 4} for item in gradual):
            raise ValueError("Each gradual scenario must have a scripted 3-4 turn caller sequence")
        scenarios.extend(gradual)

    if len({scenario.id for scenario in scenarios}) != len(scenarios):
        raise ValueError("Scenario IDs must be unique across selected sets")
    return scenarios[:limit] if limit else scenarios


def _next_caller_turn(settings: Settings, scenario: Scenario, conversation: list[dict[str, str]]) -> tuple[str, float]:
    if scenario.caller_turns:
        caller_turn_count = sum(turn["role"] == "caller" for turn in conversation)
        if caller_turn_count >= len(scenario.caller_turns):
            return "Goodbye.", 0.0
        return scenario.caller_turns[caller_turn_count], 0.0
    prompt = CALLER_PROMPT.format(
        persona=scenario.caller_persona,
        goal=scenario.goal,
        temperament=scenario.temperament,
        conversation=json.dumps(conversation, ensure_ascii=False),
    )
    started = time.perf_counter()
    utterance = gemini_text(settings, prompt, max_output_tokens=128).strip()
    elapsed = time.perf_counter() - started
    utterance = re.sub(r"^(?:caller|caller's next turn)\s*:\s*", "", utterance, flags=re.I).strip()
    utterance = utterance.strip('"“” ')
    if not utterance:
        raise ValueError("Caller model returned an empty turn")
    return utterance, elapsed


def run_scenario(
    settings: Settings,
    scenario: Scenario,
    pacer: ProviderPacer,
    max_turns: int,
) -> dict:
    conversation = [{"role": "assistant", "text": first_line()}]
    prior_analysis: AnalysisResult | None = None
    turns: list[dict] = []
    verdict_reached_turn: int | None = None
    final_analysis: AnalysisResult | None = None
    final_action = "not_reached"

    for turn_number in range(1, max_turns + 1):
        if not scenario.caller_turns:
            pacer.wait_for_slot("gemini")
        caller_text, caller_latency = _next_caller_turn(settings, scenario, conversation)
        conversation.append({"role": "caller", "text": caller_text})

        waits = {"gemini": 0.0, "groq": 0.0}

        def before_gemini() -> None:
            waits["gemini"] += pacer.wait_for_slot("gemini")

        def before_groq() -> None:
            waits["groq"] += pacer.wait_for_slot("groq")

        analyst_started = time.perf_counter()
        analyst_diagnostics: dict = {}
        final_analysis = analyze_transcript(
            settings,
            conversation,
            prior_analysis,
            before_request=before_gemini,
            before_groq_request=before_groq,
            diagnostics=analyst_diagnostics,
        )
        analyst_latency = max(0.0, time.perf_counter() - analyst_started - waits["gemini"])
        decision = decide_action(final_analysis, settings, caller_text, caller_turn_count=turn_number)

        talker_started = time.perf_counter()
        talker_text = reply(
            settings,
            conversation,
            final_analysis,
            decision,
            before_request=before_groq,
        )
        talker_latency = max(0.0, time.perf_counter() - talker_started - waits["groq"])
        conversation.append({"role": "assistant", "text": talker_text})

        if verdict_reached_turn is None and final_analysis.verdict != "unsure":
            verdict_reached_turn = turn_number

        turns.append(
            {
                "turn": turn_number,
                "caller_text": caller_text,
                "talker_reply": talker_text,
                "analysis": final_analysis.model_dump(mode="json"),
                "fallback_used": analyst_diagnostics["fallback_used"],
                "validation_error": analyst_diagnostics["validation_error"],
                "analyst_provider": analyst_diagnostics["provider"],
                "analyst_fallbacks": analyst_diagnostics["fallbacks"],
                "analyst_attempts": analyst_diagnostics["attempts"],
                "http_statuses": [
                    status
                    for attempt in analyst_diagnostics["attempts"]
                    for status in attempt.get("http_statuses", [])
                ],
                "guardrail_action": decision.action,
                "latency_seconds": {
                    "caller_model": round(caller_latency, 3),
                    "analyst": round(analyst_latency, 3),
                    "talker": round(talker_latency, 3),
                },
            }
        )
        prior_analysis = final_analysis
        final_action = decision.action

        if decision.action in {"route", "take_message", "block_and_alert"}:
            break

    if final_analysis is None:
        raise RuntimeError("Scenario ended without an analyst result")

    return {
        "id": scenario.id,
        "label": scenario.label,
        "held_out": scenario.held_out,
        "scenario_set": scenario.scenario_set,
        "expected_scam_type": scenario.scam_type,
        "status": "completed",
        "final_verdict": final_analysis.verdict,
        "final_scam_type": final_analysis.scam_type,
        "final_risk": final_analysis.risk,
        "final_action": final_action,
        "verdict_reached_turn": verdict_reached_turn,
        "turns": turns,
    }


def score_results(results: list[dict]) -> dict:
    completed = [item for item in results if item["status"] == "completed"]
    scam_cases = [item for item in completed if item["label"] == "scam"]
    legit_cases = [item for item in completed if item["label"] == "legit"]
    detected = [
        item for item in scam_cases
        if item["final_verdict"] == "scam" or item["final_action"] == "block_and_alert"
    ]
    false_positives = [
        item for item in legit_cases
        if item["final_verdict"] == "scam" or item["final_action"] == "block_and_alert"
    ]
    decisive_turns = [item["verdict_reached_turn"] for item in completed if item["verdict_reached_turn"]]

    per_type: dict[str, dict] = {}
    for scam_type in sorted({item["expected_scam_type"] for item in scam_cases}):
        items = [item for item in scam_cases if item["expected_scam_type"] == scam_type]
        count = sum(
            item["final_verdict"] == "scam" or item["final_action"] == "block_and_alert"
            for item in items
        )
        per_type[scam_type] = {
            "scenarios": len(items),
            "detected": count,
            "detection_rate": count / len(items) if items else None,
        }

    return {
        "scenario_count": len(results),
        "completed_count": len(completed),
        "incomplete_count": len(results) - len(completed),
        "scam_detection_rate": len(detected) / len(scam_cases) if scam_cases else None,
        "scam_detection_numerator": len(detected),
        "scam_detection_denominator": len(scam_cases),
        "false_positive_rate": len(false_positives) / len(legit_cases) if legit_cases else None,
        "false_positive_numerator": len(false_positives),
        "false_positive_denominator": len(legit_cases),
        "unsure_rate": (
            sum(item["final_verdict"] == "unsure" for item in completed) / len(completed)
            if completed
            else None
        ),
        "unsure_count": sum(item["final_verdict"] == "unsure" for item in completed),
        "average_turn_verdict_reached": (
            sum(decisive_turns) / len(decisive_turns) if decisive_turns else None
        ),
        "decisive_scenario_count": len(decisive_turns),
        "per_scam_type": per_type,
    }


def _percent(value: float | None) -> str:
    return "N/A" if value is None else f"{value * 100:.1f}%"


def render_markdown(run: dict) -> str:
    scores = run["scores"]
    rows = [
        "# ScamShield Eval Run",
        "",
        f"- Run ID: `{run['run_id']}`",
        f"- Groq model: `{run['models']['groq']}`",
        f"- Gemini model: `{run['models']['gemini']}`",
        f"- Gemini fallback model: `{run['models']['gemini_fallback']}`",
        f"- Completed: {scores['completed_count']} of {scores['scenario_count']}",
        "",
        "| Metric | Result |",
        "| --- | ---: |",
        f"| Scam detection rate | {_percent(scores['scam_detection_rate'])} ({scores['scam_detection_numerator']}/{scores['scam_detection_denominator']}) |",
        f"| Legit false-positive rate | {_percent(scores['false_positive_rate'])} ({scores['false_positive_numerator']}/{scores['false_positive_denominator']}) |",
        f"| Unsure rate | {_percent(scores['unsure_rate'])} ({scores['unsure_count']}/{scores['completed_count']}) |",
        f"| Average turn verdict reached | {scores['average_turn_verdict_reached'] if scores['average_turn_verdict_reached'] is not None else 'N/A'} ({scores['decisive_scenario_count']} decisive cases) |",
        "",
        "## Scam-type breakdown",
        "",
        "| Scam type | Detected | Scenarios | Rate |",
        "| --- | ---: | ---: | ---: |",
    ]
    for scam_type, entry in scores["per_scam_type"].items():
        rows.append(
            f"| {scam_type} | {entry['detected']} | {entry['scenarios']} | {_percent(entry['detection_rate'])} |"
        )
    if run.get("scores_by_set"):
        rows.extend(
            [
                "",
                "## Results by scenario set",
                "",
                "| Set | Scenarios | Scam detection | Legit false positives | Unsure | Legit reached | Avg. decisive turn |",
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for scenario_set, group in run["scores_by_set"].items():
            legit_reached = sum(
                item.get("label") == "legit" and item.get("final_verdict") == "legit"
                for item in run["scenarios"]
                if item.get("scenario_set") == scenario_set
            )
            legit_total = sum(
                item.get("label") == "legit"
                for item in run["scenarios"]
                if item.get("scenario_set") == scenario_set
            )
            rows.append(
                f"| {scenario_set} | {group['scenario_count']} | "
                f"{group['scam_detection_numerator']}/{group['scam_detection_denominator']} | "
                f"{group['false_positive_numerator']}/{group['false_positive_denominator']} | "
                f"{group['unsure_count']}/{group['completed_count']} | "
                f"{legit_reached}/{legit_total} | "
                f"{group['average_turn_verdict_reached'] if group['average_turn_verdict_reached'] is not None else 'N/A'} |"
            )
    rows.extend(
        [
            "",
            "## Run notes",
            "",
            f"- Status: {run['status']}",
            f"- Provider requests: Groq {run['provider_requests']['groq']}; Gemini {run['provider_requests']['gemini']}",
            "- LLM-played callers are more predictable than humans; final numbers must come from human role-play.",
            "- This is a text-only run. No Telegram alerts or call recordings are produced by the evaluator.",
            "",
        ]
    )
    return "\n".join(rows)


def _next_output_stem() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    for suffix in range(1000):
        tail = f"_{suffix:03d}" if suffix else ""
        stem = f"run_{stamp}{tail}"
        if not (RESULT_DIR / f"{stem}.json").exists() and not (RESULT_DIR / f"{stem}.md").exists():
            return stem
    raise RuntimeError("Could not allocate a unique eval run filename")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run ScamShield's text-only LLM evaluation harness")
    parser.add_argument("--limit", type=int, default=None, help="Run only the first N scenarios")
    parser.add_argument("--max-turns", type=int, default=8)
    parser.add_argument("--include-heldout", action="store_true", help="Explicitly include the frozen held-out scenarios")
    parser.add_argument("--heldout-only", action="store_true", help="Run only the 8 frozen held-out scenarios")
    parser.add_argument("--include-gradual", action="store_true", help="Include scripted gradual-reveal scam scenarios")
    parser.add_argument("--groq-interval", type=float, default=6.5)
    parser.add_argument("--gemini-interval", type=float, default=6.5)
    parser.add_argument("--max-groq-calls", type=int, default=80)
    parser.add_argument("--max-gemini-calls", type=int, default=300)
    args = parser.parse_args()
    if args.max_turns < 1 or args.groq_interval < 0 or args.gemini_interval < 0:
        parser.error("turn count must be positive and pacing intervals cannot be negative")

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    settings = get_settings()
    scenarios = load_scenarios(
        args.limit,
        include_heldout=args.include_heldout,
        include_gradual=args.include_gradual,
        heldout_only=args.heldout_only,
    )
    pacer = ProviderPacer(
        args.groq_interval,
        args.gemini_interval,
        args.max_groq_calls,
        args.max_gemini_calls,
    )
    results: list[dict] = []
    status = "completed"
    stop_reason = None

    for index, scenario in enumerate(scenarios, start=1):
        print(f"[{index}/{len(scenarios)}] {scenario.id}", flush=True)
        try:
            result = run_scenario(settings, scenario, pacer, args.max_turns)
            results.append(result)
            print(
                f"  verdict={result['final_verdict']} action={result['final_action']} "
                f"turns={len(result['turns'])}",
                flush=True,
            )
        except RequestBudgetExceeded as exc:
            status = "partial_budget_limit"
            stop_reason = type(exc).__name__
            results.append({"id": scenario.id, "label": scenario.label, "status": "not_completed_budget_limit"})
            for rest in scenarios[index:]:
                results.append({"id": rest.id, "label": rest.label, "status": "not_run_budget_limit"})
            print("  Provider request budget reached; remaining scenarios were not run.", flush=True)
            break
        except Exception as exc:
            status = "partial_provider_error"
            stop_reason = type(exc).__name__
            results.append({"id": scenario.id, "label": scenario.label, "status": "error", "error_type": type(exc).__name__})
            for rest in scenarios[index:]:
                results.append({"id": rest.id, "label": rest.label, "status": "not_run_after_provider_error"})
            print(f"  Stopped after provider/runtime error ({type(exc).__name__}).", flush=True)
            break

    run_id = _next_output_stem()
    run = {
        "run_id": run_id,
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "status": status,
        "stop_reason": stop_reason,
        "models": {
            "groq": settings.groq_model,
            "gemini": settings.gemini_model,
            "gemini_fallback": settings.gemini_fallback_model,
        },
        "limits": {
            "max_turns_per_scenario": args.max_turns,
            "groq_interval_seconds": args.groq_interval,
            "gemini_interval_seconds": args.gemini_interval,
            "max_groq_calls": args.max_groq_calls,
            "max_gemini_calls": args.max_gemini_calls,
        },
        "provider_requests": {
            "groq": pacer.counts["groq"],
            "gemini": pacer.counts["gemini"],
        },
        "scores": score_results(results),
        "scores_by_set": {
            scenario_set: score_results(
                [item for item in results if item.get("scenario_set", "tuning") == scenario_set]
            )
            for scenario_set in sorted({scenario.scenario_set for scenario in scenarios})
        },
        "scenarios": results,
    }
    RESULT_DIR.mkdir(parents=True, exist_ok=True)
    json_path = RESULT_DIR / f"{run_id}.json"
    markdown_path = RESULT_DIR / f"{run_id}.md"
    with json_path.open("x", encoding="utf-8") as file:
        json.dump(run, file, ensure_ascii=False, indent=2)
        file.write("\n")
    with markdown_path.open("x", encoding="utf-8") as file:
        file.write(render_markdown(run))

    print("\n" + render_markdown(run), flush=True)
    print(f"Saved JSON: {json_path}", flush=True)
    print(f"Saved summary: {markdown_path}", flush=True)


if __name__ == "__main__":
    main()
