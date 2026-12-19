"""Small server-rendered HTML pages for call reports and the call dashboard."""

from datetime import datetime
from html import escape


STYLE = """
<style>
body{margin:0;padding:24px;background:#f3f6f8;color:#1c2733;font:16px system-ui,sans-serif}
main{max-width:1050px;margin:auto}h1,h2{margin-bottom:8px}.muted{color:#5d6a78}
section,table{background:#fff;border:1px solid #dbe2e8;border-radius:9px;margin:16px 0;padding:16px}
table{width:100%;border-collapse:collapse;padding:0}th,td{text-align:left;padding:11px;border-bottom:1px solid #e4e9ed;vertical-align:top}
th{background:#f8fafb}pre{white-space:pre-wrap;overflow-wrap:anywhere;font:inherit;margin:5px 0}
.turn{border-left:4px solid #6793b6}.tag{font-family:ui-monospace,monospace}a{color:#145c9e}
</style>
"""


def _e(value) -> str:
    return escape("" if value is None else str(value))


def _date(value: str | None) -> str:
    if not value:
        return "In progress"
    try:
        return datetime.fromisoformat(value).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    except ValueError:
        return value


def _latencies(values: dict) -> str:
    if not values:
        return "Not recorded"
    rendered = []
    for key, value in values.items():
        rendered.append(f"{_e(key)}: {_e(value)}")
    return "; ".join(rendered)


def report_html(call: dict) -> str:
    turns = []
    for turn in call["turns"]:
        analyst = turn.get("analyst") or {}
        verdict = analyst.get("verdict") or "pending / not recorded"
        signals = analyst.get("signals") or {}
        active_signals = [name for name, value in signals.items() if value is True or (name == "authority_claim" and value)]
        turns.append(
            "<section class='turn'>"
            f"<h2>Turn {_e(turn['turn_number'])}</h2>"
            f"<p class='muted'>{_e(_date(turn.get('timestamp')))}</p>"
            f"<p><strong>Verdict:</strong> {_e(verdict)}"
            f" &nbsp; <strong>Risk:</strong> {_e(analyst.get('risk', 'not recorded'))}"
            f" &nbsp; <strong>Action:</strong> {_e(turn.get('action'))}</p>"
            f"<p><strong>Caller:</strong></p><pre>{_e(turn.get('transcript'))}</pre>"
            f"<p><strong>Assistant:</strong></p><pre>{_e(turn.get('reply'))}</pre>"
            f"<p><strong>Signals:</strong> {_e(', '.join(active_signals) if active_signals else 'none reported')}</p>"
            f"<p><strong>Latency:</strong> {_latencies(turn.get('latency_ms') or {})}</p>"
            f"<p><strong>Analyst before reply:</strong> {_e(turn.get('analyst_arrived_before_reply'))}"
            f" &nbsp; <strong>Wait:</strong> {_e(turn.get('analyst_wait_ms'))} ms</p>"
            "</section>"
        )
    quotes = call.get("evidence_quotes") or []
    evidence = "".join(f"<li><q>{_e(quote)}</q></li>" for quote in quotes) or "<li>No evidence quotes recorded.</li>"
    turns_html = "".join(turns) or "<p>No caller turns recorded.</p>"
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>ScamShield call report</title>{STYLE}</head>
<body><main><p><a href="/dashboard">← Dashboard</a></p><h1>Call report</h1>
<p class="muted">Call {_e(call['call_id'])} · {_e(_date(call.get('started_at')))}</p>
<section><h2>Final assessment</h2>
<p><strong>Verdict:</strong> <span class="tag">{_e(call.get('final_verdict'))}</span>
&nbsp; <strong>Scam type:</strong> <span class="tag">{_e(call.get('scam_type'))}</span>
&nbsp; <strong>Action:</strong> <span class="tag">{_e(call.get('final_action'))}</span></p>
<p><strong>Claimed identity:</strong> {_e(call.get('claimed_identity') or 'Not stated')}</p>
<h3>Quoted evidence</h3><ul>{evidence}</ul>
<h3>Caller transcript</h3><pre>{_e(call.get('caller_transcript')) or 'No caller transcript recorded.'}</pre></section>
<h2>Turn-by-turn timeline</h2>{turns_html}
<section><h2>How to report</h2><p>India's cybercrime reporting portal: <a href="https://cybercrime.gov.in/" rel="noopener noreferrer">cybercrime.gov.in</a>.</p>
<p>Cybercrime helpline: <strong>1930</strong>.</p><p class="muted">Verify these contact details are current before using them.</p></section>
</main></body></html>"""


def dashboard_html(calls: list[dict]) -> str:
    rows = []
    for call in calls:
        turns = call.get("turns_count", 0)
        rows.append(
            "<tr>"
            f"<td><a href='/report/{_e(call['call_id'])}'>{_e(_date(call.get('started_at')))}</a></td>"
            f"<td>{_e(call.get('final_verdict'))}</td><td>{_e(call.get('scam_type'))}</td>"
            f"<td>{_e(call.get('final_action'))}</td><td>{turns}</td></tr>"
        )
    content = "".join(rows) or "<tr><td colspan='5'>No calls recorded yet.</td></tr>"
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>ScamShield dashboard</title>{STYLE}</head>
<body><main><h1>ScamShield call dashboard</h1><p><a href="/call">Start a call</a></p>
<table><thead><tr><th>Time</th><th>Verdict</th><th>Scam type</th><th>Action</th><th>Turns</th></tr></thead><tbody>{content}</tbody></table>
</main></body></html>"""
