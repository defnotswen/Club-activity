from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Optional

import aiosqlite


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA busy_timeout = 5000;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS quiz_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    mode TEXT NOT NULL DEFAULT 'live',
    status TEXT NOT NULL DEFAULT 'waiting',
    current_q_index INTEGER NOT NULL DEFAULT -1,
    question_started_at REAL,
    paused_remaining_ms INTEGER,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS participants (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    session_nonce TEXT NOT NULL,
    score INTEGER NOT NULL DEFAULT 0,
    streak INTEGER NOT NULL DEFAULT 0,
    tab_blurs INTEGER NOT NULL DEFAULT 0,
    kicked INTEGER NOT NULL DEFAULT 0,
    current_q_index INTEGER NOT NULL DEFAULT 0,
    q_started_at REAL,
    created_at REAL NOT NULL,
    last_seen REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS option_orders (
    participant_id TEXT NOT NULL,
    question_id TEXT NOT NULL,
    order_json TEXT NOT NULL,
    PRIMARY KEY (participant_id, question_id),
    FOREIGN KEY (participant_id) REFERENCES participants(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS answers (
    participant_id TEXT NOT NULL,
    question_id TEXT NOT NULL,
    chosen_original_index INTEGER NOT NULL,
    is_correct INTEGER NOT NULL,
    points_earned INTEGER NOT NULL,
    time_taken_ms INTEGER NOT NULL,
    answered_at REAL NOT NULL,
    PRIMARY KEY (participant_id, question_id),
    FOREIGN KEY (participant_id) REFERENCES participants(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_participants_score ON participants(score DESC, last_seen ASC);
CREATE INDEX IF NOT EXISTS idx_answers_qid ON answers(question_id);
"""


class Database:
    """Async SQLite store with WAL mode for concurrent quiz persistence."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._conn: Optional[aiosqlite.Connection] = None

    async def connect(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.db_path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.executescript(SCHEMA_SQL)
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected.")
        return self._conn

    async def load_or_init_state(self, mode: str, now: float) -> dict[str, Any]:
        async with self.conn.execute("SELECT * FROM quiz_state WHERE id = 1") as cur:
            row = await cur.fetchone()
        if row is not None:
            return dict(row)
        await self.conn.execute(
            """
            INSERT INTO quiz_state (id, mode, status, current_q_index, question_started_at, paused_remaining_ms, updated_at)
            VALUES (1, ?, 'waiting', -1, NULL, NULL, ?)
            """,
            (mode, now),
        )
        await self.conn.commit()
        return {
            "id": 1,
            "mode": mode,
            "status": "waiting",
            "current_q_index": -1,
            "question_started_at": None,
            "paused_remaining_ms": None,
            "updated_at": now,
        }

    async def save_state(
        self,
        *,
        mode: str,
        status: str,
        current_q_index: int,
        question_started_at: Optional[float],
        paused_remaining_ms: Optional[int],
        updated_at: float,
    ) -> None:
        await self.conn.execute(
            """
            UPDATE quiz_state
            SET mode = ?, status = ?, current_q_index = ?,
                question_started_at = ?, paused_remaining_ms = ?, updated_at = ?
            WHERE id = 1
            """,
            (mode, status, current_q_index, question_started_at, paused_remaining_ms, updated_at),
        )
        await self.conn.commit()

    async def get_all_participants(self) -> list[dict[str, Any]]:
        async with self.conn.execute("SELECT * FROM participants") as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def get_all_option_orders(self) -> dict[tuple[str, str], list[int]]:
        async with self.conn.execute("SELECT participant_id, question_id, order_json FROM option_orders") as cur:
            rows = await cur.fetchall()
        return {
            (r["participant_id"], r["question_id"]): json.loads(r["order_json"])
            for r in rows
        }

    async def get_all_answers(self) -> list[dict[str, Any]]:
        async with self.conn.execute("SELECT * FROM answers") as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def create_participant(
        self,
        *,
        participant_id: str,
        name: str,
        session_nonce: str,
        now: float,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO participants (
                id, name, session_nonce, score, streak, tab_blurs, kicked,
                current_q_index, q_started_at, created_at, last_seen
            ) VALUES (?, ?, ?, 0, 0, 0, 0, 0, NULL, ?, ?)
            """,
            (participant_id, name, session_nonce, now, now),
        )
        await self.conn.commit()

    async def save_option_order(
        self, participant_id: str, question_id: str, order: list[int]
    ) -> None:
        await self.conn.execute(
            """
            INSERT OR IGNORE INTO option_orders (participant_id, question_id, order_json)
            VALUES (?, ?, ?)
            """,
            (participant_id, question_id, json.dumps(order)),
        )
        await self.conn.commit()

    async def record_answer(
        self,
        *,
        participant_id: str,
        question_id: str,
        chosen_original_index: int,
        is_correct: bool,
        points_earned: int,
        time_taken_ms: int,
        answered_at: float,
        new_score: int,
        new_streak: int,
        new_q_index: Optional[int] = None,
        clear_q_started: bool = False,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO answers (
                participant_id, question_id, chosen_original_index,
                is_correct, points_earned, time_taken_ms, answered_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                participant_id,
                question_id,
                chosen_original_index,
                1 if is_correct else 0,
                points_earned,
                time_taken_ms,
                answered_at,
            ),
        )
        if new_q_index is not None:
            await self.conn.execute(
                """
                UPDATE participants
                SET score = ?, streak = ?, current_q_index = ?,
                    q_started_at = CASE WHEN ? THEN NULL ELSE q_started_at END,
                    last_seen = ?
                WHERE id = ?
                """,
                (new_score, new_streak, new_q_index, 1 if clear_q_started else 0, answered_at, participant_id),
            )
        else:
            await self.conn.execute(
                """
                UPDATE participants
                SET score = ?, streak = ?, last_seen = ?
                WHERE id = ?
                """,
                (new_score, new_streak, answered_at, participant_id),
            )
        await self.conn.commit()

    async def update_participant_self_paced_start(
        self, participant_id: str, q_index: int, started_at: float
    ) -> None:
        await self.conn.execute(
            """
            UPDATE participants
            SET current_q_index = ?, q_started_at = ?, last_seen = ?
            WHERE id = ?
            """,
            (q_index, started_at, started_at, participant_id),
        )
        await self.conn.commit()

    async def increment_tab_blur(self, participant_id: str, now: float) -> None:
        await self.conn.execute(
            """
            UPDATE participants
            SET tab_blurs = tab_blurs + 1, last_seen = ?
            WHERE id = ?
            """,
            (now, participant_id),
        )
        await self.conn.commit()

    async def mark_kicked(self, participant_id: str, kicked: bool = True) -> None:
        await self.conn.execute(
            "UPDATE participants SET kicked = ? WHERE id = ?",
            (1 if kicked else 0, participant_id),
        )
        await self.conn.commit()

    async def touch_participant(self, participant_id: str, now: float) -> None:
        await self.conn.execute(
            "UPDATE participants SET last_seen = ? WHERE id = ?",
            (now, participant_id),
        )
        await self.conn.commit()

    async def reset_quiz_data(self, mode: str, now: float, keep_participants: bool = True) -> None:
        await self.conn.execute("DELETE FROM answers")
        await self.conn.execute("DELETE FROM option_orders")
        if keep_participants:
            await self.conn.execute(
                """
                UPDATE participants
                SET score = 0, streak = 0, tab_blurs = 0, current_q_index = 0, q_started_at = NULL
                WHERE kicked = 0
                """
            )
            await self.conn.execute("DELETE FROM participants WHERE kicked = 1")
        else:
            await self.conn.execute("DELETE FROM participants")
        await self.conn.execute(
            """
            UPDATE quiz_state
            SET mode = ?, status = 'waiting', current_q_index = -1,
                question_started_at = NULL, paused_remaining_ms = NULL, updated_at = ?
            WHERE id = 1
            """,
            (mode, now),
        )
        await self.conn.commit()
