# version: 0.1.0
"""SQLite storage. Schema and status changes: newser.md, "Database".

Outside `transaction()` every statement is committed at once. All times are stored as
UTC ISO 8601 with whole seconds (`to_iso`), so they also compare correctly as strings.
JSON columns (msg_ids, note_links, post_ids, meta, added, removed) are read and written
by the caller with `json`.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS delivery_state (
  singleton  INTEGER PRIMARY KEY CHECK (singleton = 1),
  chat_id    INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS sources (
  chat_id         INTEGER PRIMARY KEY,
  title           TEXT NOT NULL,
  is_group        INTEGER NOT NULL,
  last_fetched_id INTEGER NOT NULL,
  last_fetch_at   TEXT,
  read_marked_id  INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS items (
  id            INTEGER PRIMARY KEY,
  topic         TEXT NOT NULL,
  group_chat_id INTEGER,
  created_at    TEXT NOT NULL,
  verdict       TEXT,
  note          TEXT,
  note_links    TEXT,
  summary       TEXT,
  status        TEXT NOT NULL DEFAULT 'open',
  post_ids      TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS messages (
  id          INTEGER PRIMARY KEY,
  chat_id     INTEGER NOT NULL REFERENCES sources(chat_id),
  msg_id      INTEGER NOT NULL,
  last_msg_id INTEGER NOT NULL,
  msg_ids     TEXT NOT NULL,
  posted_at   TEXT NOT NULL,
  expires_at  TEXT,
  deleted_at  TEXT,
  author      TEXT,
  text        TEXT NOT NULL,
  context     TEXT,
  link        TEXT,
  status      TEXT NOT NULL DEFAULT 'new',
  item_id     INTEGER REFERENCES items(id),
  post_msg_id INTEGER,
  UNIQUE (chat_id, msg_id)
);
CREATE TABLE IF NOT EXISTS media (
  id         INTEGER PRIMARY KEY,
  message_id INTEGER NOT NULL REFERENCES messages(id),
  msg_id     INTEGER NOT NULL,
  file_id    INTEGER NOT NULL,
  kind       TEXT NOT NULL,
  meta       TEXT NOT NULL,
  path       TEXT,
  removed    INTEGER NOT NULL DEFAULT 0,
  attempts   INTEGER NOT NULL DEFAULT 0,
  state      TEXT NOT NULL DEFAULT 'new'
);
CREATE TABLE IF NOT EXISTS changes (
  id          INTEGER PRIMARY KEY,
  message_id  INTEGER NOT NULL REFERENCES messages(id),
  kind        TEXT NOT NULL,
  old_text    TEXT NOT NULL,
  new_text    TEXT,
  added       TEXT NOT NULL DEFAULT '[]',
  removed     TEXT NOT NULL DEFAULT '[]',
  detected_at TEXT NOT NULL,
  status      TEXT NOT NULL DEFAULT 'new',
  description TEXT,
  verdict     TEXT,
  note        TEXT,
  note_links  TEXT
);
CREATE INDEX IF NOT EXISTS messages_item ON messages(item_id);
CREATE INDEX IF NOT EXISTS media_message ON media(message_id);
CREATE INDEX IF NOT EXISTS changes_status ON changes(status);
"""


def utcnow() -> datetime:
    return datetime.now(UTC)


def to_iso(moment: datetime) -> str:
    return moment.astimezone(UTC).replace(microsecond=0).isoformat()


def from_iso(text: str) -> datetime:
    return datetime.fromisoformat(text)


class Database:
    """One connection, used from the event loop thread only. Rows allow row["column"]."""

    def __init__(self, path: Path | str):
        self.connection = sqlite3.connect(path, isolation_level=None)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.executescript(SCHEMA)

    def execute(self, sql: str, params: Sequence | dict = ()) -> sqlite3.Cursor:
        return self.connection.execute(sql, params)

    def bind_delivery_chat(self, chat_id: int) -> bool:
        """Keep stored report message IDs scoped to the group that issued them."""
        self.execute("INSERT OR IGNORE INTO delivery_state VALUES (1, ?)", (chat_id,))
        return self.one("SELECT chat_id FROM delivery_state WHERE singleton = 1")["chat_id"] == chat_id

    def one(self, sql: str, params: Sequence | dict = ()) -> sqlite3.Row | None:
        return self.execute(sql, params).fetchone()

    def all(self, sql: str, params: Sequence | dict = ()) -> list[sqlite3.Row]:
        return self.execute(sql, params).fetchall()

    def insert(self, table: str, **values: object) -> int:
        """Insert a row and return its id. Table and column names must come from the code."""
        columns = ", ".join(values)
        marks = ", ".join("?" * len(values))
        cursor = self.execute(f"INSERT INTO {table} ({columns}) VALUES ({marks})", tuple(values.values()))
        return cursor.lastrowid

    def update(self, table: str, key: int, **values: object) -> None:
        """Update the row with primary key `key` (sources: chat_id; other tables: id)."""
        primary = "chat_id" if table == "sources" else "id"
        assignments = ", ".join(f"{column} = ?" for column in values)
        self.execute(f"UPDATE {table} SET {assignments} WHERE {primary} = ?", (*values.values(), key))

    @contextmanager
    def transaction(self) -> Iterator[Database]:
        """Commit all statements in the block, or none. Do not await inside the block.

        A nested use is part of the outer transaction.
        """
        if self.connection.in_transaction:
            yield self
            return
        self.execute("BEGIN")
        try:
            yield self
        except BaseException:
            if self.connection.in_transaction:
                self.execute("ROLLBACK")
            raise
        else:
            self.execute("COMMIT")

    def close(self) -> None:
        self.connection.close()
