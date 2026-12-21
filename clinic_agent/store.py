"""Calls, handoffs and callbacks, in SQLite.

Transcripts and summaries are health information, so they live here and nowhere
else: log lines carry ids and event names only (tests/test_privacy.py checks).
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

SCHEMA = """
create table if not exists calls (id text primary key, clinic text, caller text, started text, ended text, outcome text);
create table if not exists turns (call_id text, n integer, who text, text text, at text);
create table if not exists changes (call_id text, kind text, appointment_id text, at text);
create table if not exists handoffs (
  id integer primary key autoincrement, call_id text, clinic text, reason text, urgency text, summary text, quote text,
  decided_by text, patient text, caller text, status text, answered_by text, created text);
create table if not exists attempts (handoff_id integer, n integer, label text, number text, result text, at text);
create table if not exists callbacks (
  id integer primary key autoincrement, call_id text, clinic text, handoff_id integer, phone text, about text, urgency text,
  best_time text, promised text, status text, created text);
"""


@dataclass(frozen=True)
class Handoff:
    id: int
    call_id: str
    clinic: str
    reason: str
    urgency: str
    summary: str
    quote: str
    decided_by: str  # model | safety_net | system
    patient: str  # "Maria Lopez (identity checked)" or ""
    caller: str
    status: str  # ringing | connected | unanswered
    answered_by: str
    created: str


@dataclass(frozen=True)
class Callback:
    id: int
    call_id: str
    clinic: str
    handoff_id: int | None
    phone: str
    about: str
    urgency: str
    best_time: str
    promised: str
    status: str
    created: str


class Store:
    def __init__(self, path: str | Path = ":memory:"):
        if str(path) != ":memory:":
            Path(path).touch(mode=0o600)  # transcripts inside: readable by the owner only
        # One connection, used only from the event loop. Tests drive the app from another thread, one request at a time.
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def _insert(self, table: str, **values) -> int:
        cols = ", ".join(values)
        cur = self.db.execute(f"insert into {table} ({cols}) values ({', '.join('?' * len(values))})", tuple(values.values()))
        return cur.lastrowid or 0

    # Calls

    def start_call(self, call_id: str, clinic: str, caller: str, at: datetime) -> None:
        self._insert("calls", id=call_id, clinic=clinic, caller=caller, started=at.isoformat())

    def end_call(self, call_id: str, outcome: str, at: datetime) -> None:
        self.db.execute("update calls set ended = ?, outcome = ? where id = ? and ended is null", (at.isoformat(), outcome, call_id))

    def add_turn(self, call_id: str, who: str, text: str, at: datetime) -> None:
        n = self.db.execute("select count(*) from turns where call_id = ?", (call_id,)).fetchone()[0]
        self._insert("turns", call_id=call_id, n=n + 1, who=who, text=text, at=at.isoformat())

    def transcript(self, call_id: str) -> list[tuple[str, str]]:
        return [(r["who"], r["text"]) for r in self.db.execute("select who, text from turns where call_id = ? order by n", (call_id,))]

    def outcome(self, call_id: str) -> str | None:
        row = self.db.execute("select outcome from calls where id = ?", (call_id,)).fetchone()
        return row["outcome"] if row else None

    def add_change(self, call_id: str, kind: str, appointment_id: str, at: datetime) -> None:
        self._insert("changes", call_id=call_id, kind=kind, appointment_id=appointment_id, at=at.isoformat())

    def changes(self, call_id: str) -> list[tuple[str, str]]:
        return [(r["kind"], r["appointment_id"]) for r in self.db.execute("select * from changes where call_id = ?", (call_id,))]

    # Handoffs

    def add_handoff(self, **values) -> Handoff:
        return self.handoff(self._insert("handoffs", status="ringing", answered_by="", **values))

    def handoff(self, handoff_id: int) -> Handoff:
        return Handoff(**self.db.execute("select * from handoffs where id = ?", (handoff_id,)).fetchone())

    def handoffs(self, *, call_id: str | None = None) -> list[Handoff]:
        where, args = ("where call_id = ?", (call_id,)) if call_id else ("", ())
        return [Handoff(**r) for r in self.db.execute(f"select * from handoffs {where} order by id", args)]

    def close_handoff(self, handoff_id: int, status: str, answered_by: str = "") -> bool:
        """True if this changed it. Only a ringing handoff can be closed, so a late webhook can't undo an answer."""
        cur = self.db.execute("update handoffs set status = ?, answered_by = ? where id = ? and status = 'ringing'",
                              (status, answered_by, handoff_id))
        return cur.rowcount == 1

    def add_attempt(self, handoff_id: int, label: str, number: str, result: str, at: datetime) -> None:
        self._insert("attempts", handoff_id=handoff_id, n=len(self.attempts(handoff_id)) + 1, label=label, number=number,
                     result=result, at=at.isoformat())

    def attempts(self, handoff_id: int) -> list[tuple[str, str]]:
        return [(r["number"], r["result"]) for r in self.db.execute("select * from attempts where handoff_id = ? order by n", (handoff_id,))]

    # Callbacks

    def add_callback(self, **values) -> Callback:
        row_id = self._insert("callbacks", status="open", **values)
        return Callback(**self.db.execute("select * from callbacks where id = ?", (row_id,)).fetchone())

    def callback_for(self, call_id: str) -> Callback | None:
        row = self.db.execute("select * from callbacks where call_id = ? order by id desc limit 1", (call_id,)).fetchone()
        return Callback(**row) if row else None

    def update_callback(self, callback_id: int, *, phone: str, best_time: str, about: str) -> None:
        self.db.execute("update callbacks set phone = ?, best_time = ?, about = ? where id = ?", (phone, best_time, about, callback_id))

    def open_callbacks(self) -> list[Callback]:
        order = "case urgency when 'emergency' then 0 when 'urgent' then 1 else 2 end, id"
        return [Callback(**r) for r in self.db.execute(f"select * from callbacks where status = 'open' order by {order}")]

    def widen_callback(self, callback_id: int, *, handoff_id: int, about: str, urgency: str, promised: str) -> None:
        """A second handoff on the same call also went unanswered: one callback covers both."""
        self.db.execute("update callbacks set handoff_id = ?, about = ?, urgency = ?, promised = ? where id = ?",
                        (handoff_id, about, urgency, promised, callback_id))

    def finish_callback(self, callback_id: int) -> None:
        self.db.execute("update callbacks set status = 'done' where id = ?", (callback_id,))
