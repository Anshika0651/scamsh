"""SQLite persistence for call summaries and transcript-only turn records."""

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(db_path, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


@contextmanager
def _session(db_path: Path):
    connection = _connect(db_path)
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _init_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS calls (
            call_id TEXT PRIMARY KEY,
            started_at TEXT NOT NULL,
            ended_at TEXT,
            language TEXT,
            claimed_identity TEXT,
            scam_type TEXT NOT NULL DEFAULT 'none',
            final_verdict TEXT NOT NULL DEFAULT 'unsure',
            final_action TEXT NOT NULL DEFAULT 'in_progress',
            caller_transcript TEXT NOT NULL DEFAULT '',
            evidence_quotes_json TEXT NOT NULL DEFAULT '[]'
        );
        CREATE TABLE IF NOT EXISTS turns (
            call_id TEXT NOT NULL REFERENCES calls(call_id) ON DELETE CASCADE,
            turn_number INTEGER NOT NULL,
            timestamp TEXT NOT NULL,
            transcript TEXT NOT NULL DEFAULT '',
            reply TEXT NOT NULL DEFAULT '',
            analyst_json TEXT,
            verdict TEXT,
            risk REAL,
            scam_type TEXT,
            action TEXT,
            fallback_used INTEGER NOT NULL DEFAULT 0,
            latency_json TEXT NOT NULL DEFAULT '{}',
            analyst_arrived_before_reply INTEGER,
            analyst_wait_ms REAL,
            late_result_for_turn INTEGER,
            PRIMARY KEY (call_id, turn_number)
        );
        CREATE TABLE IF NOT EXISTS metadata (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_calls_started_at ON calls(started_at DESC);
        """
    )


def _insert_turn(connection: sqlite3.Connection, record: dict) -> None:
    call_id = str(record["call_id"])
    turn_number = int(record.get("turn", 0))
    analyst = record.get("analyst")
    if isinstance(analyst, str):
        try:
            analyst = json.loads(analyst)
        except json.JSONDecodeError:
            analyst = None
    analyst = analyst if isinstance(analyst, dict) else None
    transcript = str(record.get("transcript") or "")
    caller_message = str(record.get("caller_message") or "")
    if caller_message:
        transcript = f"{transcript}\n{caller_message}" if transcript else caller_message
    connection.execute(
        """
        INSERT OR REPLACE INTO turns (
            call_id, turn_number, timestamp, transcript, reply, analyst_json,
            verdict, risk, scam_type, action, fallback_used, latency_json,
            analyst_arrived_before_reply, analyst_wait_ms, late_result_for_turn
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            call_id,
            turn_number,
            str(record.get("timestamp") or datetime.now(timezone.utc).isoformat()),
            transcript,
            str(record.get("reply") or ""),
            json.dumps(analyst, ensure_ascii=False) if analyst else None,
            analyst.get("verdict") if analyst else None,
            analyst.get("risk") if analyst else None,
            analyst.get("scam_type") if analyst else None,
            record.get("action"),
            int(bool(record.get("fallback_used", False))),
            json.dumps(record.get("latency_ms") or {}, ensure_ascii=False),
            None
            if record.get("analyst_arrived_before_reply") is None
            else int(bool(record["analyst_arrived_before_reply"])),
            record.get("analyst_wait_ms"),
            record.get("late_result_for_turn"),
        ),
    )
    if turn_number == 0:
        return

    callers = connection.execute(
        "SELECT transcript FROM turns WHERE call_id = ? AND turn_number > 0 ORDER BY turn_number",
        (call_id,),
    ).fetchall()
    caller_transcript = "\n".join(row["transcript"] for row in callers if row["transcript"])
    claimed_identity = analyst.get("claimed_identity") if analyst else None
    scam_type = analyst.get("scam_type") if analyst else None
    verdict = analyst.get("verdict") if analyst else None
    quotes = analyst.get("evidence_quotes") if analyst else None
    connection.execute(
        """
        UPDATE calls SET
            claimed_identity = COALESCE(?, claimed_identity),
            scam_type = COALESCE(?, scam_type),
            final_verdict = COALESCE(?, final_verdict),
            final_action = COALESCE(?, final_action),
            caller_transcript = ?,
            evidence_quotes_json = COALESCE(?, evidence_quotes_json),
            ended_at = CASE WHEN ? THEN ? ELSE ended_at END
        WHERE call_id = ?
        """,
        (
            claimed_identity,
            scam_type,
            verdict,
            record.get("action"),
            caller_transcript,
            json.dumps(quotes, ensure_ascii=False) if quotes is not None else None,
            int(bool(record.get("call_ended"))),
            record.get("timestamp"),
            call_id,
        ),
    )


def initialize(db_path: Path, legacy_jsonl_path: Path | None = None) -> None:
    with _session(db_path) as connection:
        _init_schema(connection)
        already_imported = connection.execute(
            "SELECT value FROM metadata WHERE key = 'jsonl_imported'"
        ).fetchone()
        if already_imported:
            return
        if legacy_jsonl_path and legacy_jsonl_path.exists():
            grouped: dict[str, list[dict]] = {}
            with legacy_jsonl_path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    try:
                        record = json.loads(line)
                        if record.get("call_id"):
                            grouped.setdefault(str(record["call_id"]), []).append(record)
                    except (json.JSONDecodeError, AttributeError):
                        continue
            for call_id, records in grouped.items():
                first_time = min(str(item.get("timestamp", "")) for item in records)
                last = max(records, key=lambda item: (int(item.get("turn", 0)), str(item.get("timestamp", ""))))
                connection.execute(
                    "INSERT OR IGNORE INTO calls (call_id, started_at) VALUES (?, ?)",
                    (call_id, first_time or datetime.now(timezone.utc).isoformat()),
                )
                for record in records:
                    _insert_turn(connection, record)
                if last.get("action") in {"route", "take_message", "block_and_alert"}:
                    connection.execute(
                        "UPDATE calls SET ended_at = COALESCE(ended_at, ?) WHERE call_id = ?",
                        (last.get("timestamp"), call_id),
                    )
        connection.execute(
            "INSERT OR REPLACE INTO metadata (key, value) VALUES ('jsonl_imported', 'true')"
        )


def create_call(
    db_path: Path,
    call_id: str,
    started_at: str,
    language: str,
    legacy_jsonl_path: Path | None = None,
) -> None:
    initialize(db_path, legacy_jsonl_path)
    with _session(db_path) as connection:
        connection.execute(
            "INSERT OR IGNORE INTO calls (call_id, started_at, language) VALUES (?, ?, ?)",
            (call_id, started_at, language),
        )


def save_turn(db_path: Path, record: dict, legacy_jsonl_path: Path | None = None) -> None:
    initialize(db_path, legacy_jsonl_path)
    with _session(db_path) as connection:
        _insert_turn(connection, record)


def finish_call(
    db_path: Path,
    call_id: str,
    ended_at: str,
    action: str,
    legacy_jsonl_path: Path | None = None,
) -> None:
    initialize(db_path, legacy_jsonl_path)
    with _session(db_path) as connection:
        connection.execute(
            "UPDATE calls SET ended_at = ?, final_action = ? WHERE call_id = ?",
            (ended_at, action, call_id),
        )


def get_call(db_path: Path, call_id: str, legacy_jsonl_path: Path | None = None) -> dict | None:
    initialize(db_path, legacy_jsonl_path)
    with _session(db_path) as connection:
        call = connection.execute("SELECT * FROM calls WHERE call_id = ?", (call_id,)).fetchone()
        if call is None:
            return None
        result = dict(call)
        result["evidence_quotes"] = json.loads(result.pop("evidence_quotes_json") or "[]")
        result["turns"] = []
        for row in connection.execute(
            "SELECT * FROM turns WHERE call_id = ? ORDER BY turn_number", (call_id,)
        ):
            turn = dict(row)
            turn["analyst"] = json.loads(turn.pop("analyst_json")) if turn.get("analyst_json") else None
            turn["latency_ms"] = json.loads(turn.pop("latency_json") or "{}")
            result["turns"].append(turn)
        return result


def list_calls(db_path: Path, limit: int = 250, legacy_jsonl_path: Path | None = None) -> list[dict]:
    initialize(db_path, legacy_jsonl_path)
    with _session(db_path) as connection:
        rows = connection.execute(
            """
            SELECT calls.*,
                (SELECT COUNT(*) FROM turns WHERE turns.call_id = calls.call_id AND turn_number > 0) AS turns_count
            FROM calls ORDER BY started_at DESC LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(row) for row in rows]
