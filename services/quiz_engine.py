from __future__ import annotations

import asyncio
import csv
import io
import random
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from fastapi import WebSocket

from models.database import Database
from models.schemas import AppConfig, QuestionRaw, QuizMode, QuizStatus
from services.config_loader import load_and_validate_questions
from services.security import SecurityManager


@dataclass
class ParticipantRecord:
    id: str
    name: str
    session_nonce: str
    score: int
    streak: int
    tab_blurs: int
    kicked: bool
    current_q_index: int
    q_started_at: Optional[float]
    created_at: float
    last_seen: float


@dataclass
class AnswerRecord:
    participant_id: str
    question_id: str
    chosen_original_index: int
    is_correct: bool
    points_earned: int
    time_taken_ms: int
    answered_at: float


class QuizEngine:
    """Thread-safe/async-safe in-memory + SQLite-backed quiz state & broadcast coordinator."""

    def __init__(
        self,
        *,
        config: AppConfig,
        db: Database,
        security: SecurityManager,
        questions_path: Path,
        media_dir: Path,
    ) -> None:
        self.config = config
        self.db = db
        self.security = security
        self.questions_path = questions_path
        self.media_dir = media_dir

        self._lock = asyncio.Lock()
        self.questions: list[QuestionRaw] = []
        self.question_by_id: dict[str, QuestionRaw] = {}
        self.media_token_to_qid: dict[str, str] = {}
        self.qid_to_media_token: dict[str, str] = {}

        self.participants: dict[str, ParticipantRecord] = {}
        self.name_to_pid: dict[str, str] = {}
        self.option_orders: dict[tuple[str, str], list[int]] = {}
        self.answers: dict[tuple[str, str], AnswerRecord] = {}

        self.status: QuizStatus = QuizStatus.WAITING
        self.current_q_index: int = -1
        self.question_started_at: Optional[float] = None
        self.paused_remaining_ms: Optional[int] = None

        self._timer_task: Optional[asyncio.Task[None]] = None
        self._timer_gen: int = 0

        self.player_sockets: dict[str, set[WebSocket]] = {}
        self.screen_sockets: set[WebSocket] = set()
        self.admin_sockets: set[WebSocket] = set()

    async def initialize(self) -> None:
        self._load_questions_internal()
        now = time.time()
        state_row = await self.db.load_or_init_state(self.config.mode.value, now)
        try:
            self.status = QuizStatus(state_row["status"])
        except ValueError:
            self.status = QuizStatus.WAITING
        self.current_q_index = int(state_row["current_q_index"])
        self.question_started_at = state_row["question_started_at"]
        self.paused_remaining_ms = state_row["paused_remaining_ms"]

        # Clamp current_q_index if questions changed on disk
        if self.current_q_index >= len(self.questions):
            self.current_q_index = len(self.questions) - 1 if self.questions else -1
            if self.status not in (QuizStatus.WAITING, QuizStatus.ENDED):
                self.status = QuizStatus.ENDED

        for row in await self.db.get_all_participants():
            rec = ParticipantRecord(
                id=row["id"],
                name=row["name"],
                session_nonce=row["session_nonce"],
                score=int(row["score"]),
                streak=int(row["streak"]),
                tab_blurs=int(row["tab_blurs"]),
                kicked=bool(row["kicked"]),
                current_q_index=int(row["current_q_index"]),
                q_started_at=row["q_started_at"],
                created_at=float(row["created_at"]),
                last_seen=float(row["last_seen"]),
            )
            self.participants[rec.id] = rec
            if not rec.kicked:
                self.name_to_pid[rec.name.lower()] = rec.id

        self.option_orders = await self.db.get_all_option_orders()

        for row in await self.db.get_all_answers():
            ans = AnswerRecord(
                participant_id=row["participant_id"],
                question_id=row["question_id"],
                chosen_original_index=int(row["chosen_original_index"]),
                is_correct=bool(row["is_correct"]),
                points_earned=int(row["points_earned"]),
                time_taken_ms=int(row["time_taken_ms"]),
                answered_at=float(row["answered_at"]),
            )
            self.answers[(ans.participant_id, ans.question_id)] = ans

        # Resume live timer if server restarted mid-question
        if (
            self.config.mode == QuizMode.LIVE
            and self.status == QuizStatus.QUESTION
            and 0 <= self.current_q_index < len(self.questions)
        ):
            rem = self._compute_live_remaining_ms()
            if rem <= 0:
                await self._close_current_question_locked()
            else:
                self._schedule_timer_locked(rem)

    async def shutdown(self) -> None:
        if self._timer_task and not self._timer_task.done():
            self._timer_task.cancel()
            try:
                await self._timer_task
            except asyncio.CancelledError:
                pass

    def _load_questions_internal(self) -> int:
        loaded = load_and_validate_questions(self.questions_path, self.media_dir)
        self.questions = loaded
        self.question_by_id = {q.id: q for q in loaded}
        self.security.rotate_media_salt()
        self.media_token_to_qid.clear()
        self.qid_to_media_token.clear()
        for q in loaded:
            if q.image:
                tok = self.security.media_token_for(q.id)
                self.media_token_to_qid[tok] = q.id
                self.qid_to_media_token[q.id] = tok
        return len(loaded)

    def _effective_time_limit(self, q: QuestionRaw) -> int:
        return q.time_limit if q.time_limit is not None else self.config.default_time_limit

    def _effective_points(self, q: QuestionRaw) -> int:
        return q.points if q.points is not None else self.config.default_points

    def _compute_live_remaining_ms(self) -> int:
        if not (0 <= self.current_q_index < len(self.questions)):
            return 0
        q = self.questions[self.current_q_index]
        limit_ms = self._effective_time_limit(q) * 1000
        if self.status == QuizStatus.PAUSED:
            return max(0, int(self.paused_remaining_ms or 0))
        if self.status in (QuizStatus.CLOSED, QuizStatus.REVEAL, QuizStatus.ENDED, QuizStatus.WAITING):
            return 0
        if self.question_started_at is None:
            return limit_ms
        elapsed_ms = int((time.time() - self.question_started_at) * 1000)
        return max(0, limit_ms - elapsed_ms)

    def _compute_self_paced_remaining_ms(self, p: ParticipantRecord, q: QuestionRaw) -> int:
        limit_ms = self._effective_time_limit(q) * 1000
        if p.q_started_at is None:
            return limit_ms
        elapsed_ms = int((time.time() - p.q_started_at) * 1000)
        return max(0, limit_ms - elapsed_ms)

    async def _get_or_create_option_order_locked(
        self, pid: str, q: QuestionRaw
    ) -> list[int]:
        key = (pid, q.id)
        existing = self.option_orders.get(key)
        if existing and len(existing) == len(q.options):
            return existing
        order = list(range(len(q.options)))
        if self.config.shuffle_options:
            random.shuffle(order)
        self.option_orders[key] = order
        await self.db.save_option_order(pid, q.id, order)
        return order

    def _schedule_timer_locked(self, delay_ms: int) -> None:
        if self._timer_task and not self._timer_task.done():
            self._timer_task.cancel()
        self._timer_gen += 1
        gen = self._timer_gen
        self._timer_task = asyncio.create_task(self._timer_worker(gen, delay_ms))

    def _cancel_timer_locked(self) -> None:
        self._timer_gen += 1
        if self._timer_task and not self._timer_task.done():
            self._timer_task.cancel()
            self._timer_task = None

    async def _timer_worker(self, gen: int, delay_ms: int) -> None:
        try:
            await asyncio.sleep(max(0.05, delay_ms / 1000.0))
        except asyncio.CancelledError:
            return

        to_broadcast = False
        async with self._lock:
            if gen != self._timer_gen:
                return
            if self.config.mode != QuizMode.LIVE or self.status != QuizStatus.QUESTION:
                return
            await self._close_current_question_locked()
            to_broadcast = True

        if to_broadcast:
            await self.broadcast_state_all()

    async def _close_current_question_locked(self) -> None:
        self._cancel_timer_locked()
        self.paused_remaining_ms = 0
        if self.config.auto_reveal_on_timeout and self.config.reveal_answer:
            self.status = QuizStatus.REVEAL
        else:
            self.status = QuizStatus.CLOSED
        await self.db.save_state(
            mode=self.config.mode.value,
            status=self.status.value,
            current_q_index=self.current_q_index,
            question_started_at=self.question_started_at,
            paused_remaining_ms=0,
            updated_at=time.time(),
        )

    def _leaderboard_locked(self, limit: Optional[int] = 10) -> list[dict[str, Any]]:
        active = [p for p in self.participants.values() if not p.kicked]
        # Higher score first; tiebreak earlier created_at
        active.sort(key=lambda p: (-p.score, -p.streak, p.created_at, p.name.lower()))
        rows = []
        for idx, p in enumerate(active):
            if limit is not None and idx >= limit:
                break
            rows.append(
                {
                    "rank": idx + 1,
                    "id": p.id,
                    "name": p.name,
                    "score": p.score,
                    "streak": p.streak,
                }
            )
        return rows

    def _rank_for_locked(self, pid: str) -> tuple[int, int]:
        active = [p for p in self.participants.values() if not p.kicked]
        active.sort(key=lambda p: (-p.score, -p.streak, p.created_at, p.name.lower()))
        for idx, p in enumerate(active):
            if p.id == pid:
                return idx + 1, len(active)
        return 0, len(active)

    def _distribution_for_locked(self, q: QuestionRaw) -> list[int]:
        counts = [0] * len(q.options)
        for (pid, qid), ans in self.answers.items():
            if qid != q.id:
                continue
            p = self.participants.get(pid)
            if p and p.kicked:
                continue
            if 0 <= ans.chosen_original_index < len(counts):
                counts[ans.chosen_original_index] += 1
        return counts

    def _answered_count_locked(self, qid: str) -> int:
        count = 0
        for (pid, ans_qid) in self.answers:
            if ans_qid == qid:
                p = self.participants.get(pid)
                if p and not p.kicked:
                    count += 1
        return count

    def _active_participant_count_locked(self) -> int:
        return sum(1 for p in self.participants.values() if not p.kicked)

    def _calculate_points(self, q: QuestionRaw, time_taken_ms: int, new_streak: int) -> int:
        base = self._effective_points(q)
        limit_ms = self._effective_time_limit(q) * 1000
        speed_bonus = 0
        if self.config.speed_bonus.enabled and limit_ms > 0:
            remaining_ratio = max(0.0, min(1.0, (limit_ms - time_taken_ms) / limit_ms))
            speed_bonus = round(self.config.speed_bonus.max_bonus * remaining_ratio)

        streak_bonus = 0
        if self.config.streak_bonus.enabled and new_streak > 1:
            streak_bonus = min(
                self.config.streak_bonus.max_bonus,
                (new_streak - 1) * self.config.streak_bonus.per_streak,
            )
        return base + speed_bonus + streak_bonus

    # ---------------- Participant Actions ----------------

    async def join_or_resume(
        self, name: str, existing_session: Optional[dict[str, Any]]
    ) -> tuple[ParticipantRecord, bool]:
        """Returns (participant, created_new)."""
        async with self._lock:
            if existing_session:
                pid = existing_session.get("pid")
                nonce = existing_session.get("nonce")
                p = self.participants.get(pid or "")
                if p and p.session_nonce == nonce and not p.kicked:
                    p.last_seen = time.time()
                    await self.db.touch_participant(p.id, p.last_seen)
                    return p, False

            lower = name.lower()
            if lower in self.name_to_pid:
                raise ValueError("That name is already taken — try another friendly nickname!")

            now = time.time()
            pid = secrets.token_urlsafe(12)
            nonce = secrets.token_urlsafe(12)
            rec = ParticipantRecord(
                id=pid,
                name=name,
                session_nonce=nonce,
                score=0,
                streak=0,
                tab_blurs=0,
                kicked=False,
                current_q_index=0,
                q_started_at=None,
                created_at=now,
                last_seen=now,
            )
            self.participants[pid] = rec
            self.name_to_pid[lower] = pid
            await self.db.create_participant(
                participant_id=pid, name=name, session_nonce=nonce, now=now
            )
            return rec, True

    async def authenticate_player(
        self, session_data: Optional[dict[str, Any]]
    ) -> Optional[ParticipantRecord]:
        if not session_data:
            return None
        pid = session_data.get("pid")
        nonce = session_data.get("nonce")
        if not pid or not nonce:
            return None
        async with self._lock:
            p = self.participants.get(pid)
            if not p or p.session_nonce != nonce or p.kicked:
                return None
            return p

    async def get_player_state(self, pid: str) -> dict[str, Any]:
        async with self._lock:
            p = self.participants.get(pid)
            if not p or p.kicked:
                return {"kicked": True}
            return await self._build_player_payload_locked(p, touch=True)

    async def _build_player_payload_locked(
        self, p: ParticipantRecord, touch: bool = False
    ) -> dict[str, Any]:
        now = time.time()
        if touch:
            p.last_seen = now

        rank, total_players = self._rank_for_locked(p.id)
        base: dict[str, Any] = {
            "kicked": False,
            "mode": self.config.mode.value,
            "quiz_title": self.config.quiz_title,
            "subtitle": self.config.subtitle,
            "participant": {
                "id": p.id,
                "name": p.name,
                "score": p.score,
                "streak": p.streak,
                "rank": rank,
                "total_players": total_players,
            },
            "status": self.status.value,
            "total_questions": len(self.questions),
            "reveal_enabled": self.config.reveal_answer,
            "server_time": int(now * 1000),
        }

        if self.status == QuizStatus.WAITING:
            return base

        if self.status == QuizStatus.ENDED:
            base["leaderboard"] = self._leaderboard_locked(10)
            base["podium"] = self._leaderboard_locked(3)
            return base

        if self.config.mode == QuizMode.LIVE:
            if not (0 <= self.current_q_index < len(self.questions)):
                base["status"] = QuizStatus.WAITING.value
                return base
            q = self.questions[self.current_q_index]
            order = await self._get_or_create_option_order_locked(p.id, q)
            ans = self.answers.get((p.id, q.id))
            chosen_display = order.index(ans.chosen_original_index) if ans else None

            q_payload: dict[str, Any] = {
                "id": q.id,
                "index": self.current_q_index + 1,
                "total": len(self.questions),
                "question": q.question,
                "image_url": f"/media/{self.qid_to_media_token[q.id]}" if q.image and q.id in self.qid_to_media_token else None,
                "options": [q.options[i] for i in order],
                "animation": q.animation,
                "time_limit": self._effective_time_limit(q),
                "remaining_ms": self._compute_live_remaining_ms(),
                "points": self._effective_points(q),
                "already_answered": ans is not None,
                "chosen_option": chosen_display,
            }
            base["question"] = q_payload

            # Only reveal correct answer when status == REVEAL and reveal_answer is enabled
            if self.status == QuizStatus.REVEAL and self.config.reveal_answer:
                correct_display = order.index(q.answer)
                base["reveal"] = {
                    "correct_option": correct_display,
                    "is_correct": ans.is_correct if ans else False,
                    "points_earned": ans.points_earned if ans else 0,
                }
                base["leaderboard"] = self._leaderboard_locked(10)
            elif self.status in (QuizStatus.CLOSED, QuizStatus.REVEAL):
                base["leaderboard"] = self._leaderboard_locked(10)

            return base

        # SELF_PACED mode
        if self.status == QuizStatus.PAUSED:
            # Show paused state without leaking next question if not started
            if 0 <= p.current_q_index < len(self.questions) and p.q_started_at is not None:
                q = self.questions[p.current_q_index]
                order = await self._get_or_create_option_order_locked(p.id, q)
                base["question"] = {
                    "id": q.id,
                    "index": p.current_q_index + 1,
                    "total": len(self.questions),
                    "question": q.question,
                    "image_url": f"/media/{self.qid_to_media_token[q.id]}" if q.image and q.id in self.qid_to_media_token else None,
                    "options": [q.options[i] for i in order],
                    "animation": q.animation,
                    "time_limit": self._effective_time_limit(q),
                    "remaining_ms": self._compute_self_paced_remaining_ms(p, q),
                    "points": self._effective_points(q),
                    "already_answered": False,
                    "chosen_option": None,
                }
            return base

        # Active self-paced question for this player
        if p.current_q_index >= len(self.questions):
            base["status"] = QuizStatus.ENDED.value
            base["leaderboard"] = self._leaderboard_locked(10)
            base["podium"] = self._leaderboard_locked(3)
            return base

        q = self.questions[p.current_q_index]
        if p.q_started_at is None:
            p.q_started_at = now
            await self.db.update_participant_self_paced_start(p.id, p.current_q_index, now)

        order = await self._get_or_create_option_order_locked(p.id, q)
        base["question"] = {
            "id": q.id,
            "index": p.current_q_index + 1,
            "total": len(self.questions),
            "question": q.question,
            "image_url": f"/media/{self.qid_to_media_token[q.id]}" if q.image and q.id in self.qid_to_media_token else None,
            "options": [q.options[i] for i in order],
            "animation": q.animation,
            "time_limit": self._effective_time_limit(q),
            "remaining_ms": self._compute_self_paced_remaining_ms(p, q),
            "points": self._effective_points(q),
            "already_answered": False,
            "chosen_option": None,
        }
        return base

    async def submit_answer(
        self, pid: str, question_id: str, chosen_display_index: int
    ) -> dict[str, Any]:
        should_broadcast_admin = False
        async with self._lock:
            p = self.participants.get(pid)
            if not p or p.kicked:
                raise PermissionError("Session is no longer active.")

            if self.status != QuizStatus.QUESTION:
                raise ValueError("This question is not currently accepting answers.")

            if self.config.mode == QuizMode.LIVE:
                if not (0 <= self.current_q_index < len(self.questions)):
                    raise ValueError("No active question.")
                q = self.questions[self.current_q_index]
                if q.id != question_id:
                    raise ValueError("That question is no longer active.")
                started_at = self.question_started_at
            else:
                if not (0 <= p.current_q_index < len(self.questions)):
                    raise ValueError("You have already finished all questions.")
                q = self.questions[p.current_q_index]
                if q.id != question_id:
                    raise ValueError("That is not your current question.")
                started_at = p.q_started_at

            if (p.id, q.id) in self.answers:
                raise ValueError("You already locked in an answer for this question.")

            order = self.option_orders.get((p.id, q.id))
            if not order:
                order = await self._get_or_create_option_order_locked(p.id, q)

            if not (0 <= chosen_display_index < len(order)):
                raise ValueError("Invalid option selected.")

            now = time.time()
            limit_ms = self._effective_time_limit(q) * 1000
            elapsed_ms = int((now - (started_at or now)) * 1000)
            if elapsed_ms < 0:
                elapsed_ms = 0

            is_late = elapsed_ms > (limit_ms + self.config.grace_period_ms)

            if self.config.mode == QuizMode.LIVE and is_late:
                await self._close_current_question_locked()
                raise ValueError("Time's up! Answer arrived after the buzzer.")

            if self.config.mode == QuizMode.SELF_PACED and is_late:
                # Record a timed-out 0-point answer so player advances cleanly
                ans = AnswerRecord(
                    participant_id=p.id,
                    question_id=q.id,
                    chosen_original_index=-1,
                    is_correct=False,
                    points_earned=0,
                    time_taken_ms=limit_ms,
                    answered_at=now,
                )
                self.answers[(p.id, q.id)] = ans
                p.streak = 0
                p.current_q_index += 1
                p.q_started_at = None
                p.last_seen = now
                await self.db.record_answer(
                    participant_id=p.id,
                    question_id=q.id,
                    chosen_original_index=-1,
                    is_correct=False,
                    points_earned=0,
                    time_taken_ms=limit_ms,
                    answered_at=now,
                    new_score=p.score,
                    new_streak=0,
                    new_q_index=p.current_q_index,
                    clear_q_started=True,
                )
                return {
                    "accepted": False,
                    "timed_out": True,
                    "message": "Time ran out for that question — moving to the next one!",
                    "finished": p.current_q_index >= len(self.questions),
                }

            chosen_original = order[chosen_display_index]
            is_correct = chosen_original == q.answer
            new_streak = (p.streak + 1) if is_correct else 0
            clamped_elapsed = min(elapsed_ms, limit_ms)
            points_earned = (
                self._calculate_points(q, clamped_elapsed, new_streak)
                if is_correct
                else 0
            )

            p.score += points_earned
            p.streak = new_streak
            p.last_seen = now

            ans = AnswerRecord(
                participant_id=p.id,
                question_id=q.id,
                chosen_original_index=chosen_original,
                is_correct=is_correct,
                points_earned=points_earned,
                time_taken_ms=clamped_elapsed,
                answered_at=now,
            )
            self.answers[(p.id, q.id)] = ans

            if self.config.mode == QuizMode.SELF_PACED:
                p.current_q_index += 1
                p.q_started_at = None
                await self.db.record_answer(
                    participant_id=p.id,
                    question_id=q.id,
                    chosen_original_index=chosen_original,
                    is_correct=is_correct,
                    points_earned=points_earned,
                    time_taken_ms=clamped_elapsed,
                    answered_at=now,
                    new_score=p.score,
                    new_streak=p.streak,
                    new_q_index=p.current_q_index,
                    clear_q_started=True,
                )
                should_broadcast_admin = True
                resp: dict[str, Any] = {
                    "accepted": True,
                    "locked_in": True,
                    "chosen_option": chosen_display_index,
                    "finished": p.current_q_index >= len(self.questions),
                    "total_score": p.score,
                    "streak": p.streak,
                }
                if self.config.reveal_answer:
                    resp["reveal"] = {
                        "correct_option": order.index(q.answer),
                        "is_correct": is_correct,
                        "points_earned": points_earned,
                    }
            else:
                await self.db.record_answer(
                    participant_id=p.id,
                    question_id=q.id,
                    chosen_original_index=chosen_original,
                    is_correct=is_correct,
                    points_earned=points_earned,
                    time_taken_ms=clamped_elapsed,
                    answered_at=now,
                    new_score=p.score,
                    new_streak=p.streak,
                )
                should_broadcast_admin = True
                # In live mode, NEVER return correctness or answer before admin/timer reveal!
                resp = {
                    "accepted": True,
                    "locked_in": True,
                    "chosen_option": chosen_display_index,
                }

        if should_broadcast_admin:
            await self.broadcast_admin_and_screen_counts()
        return resp

    async def advance_timed_out_self_paced(self, pid: str) -> dict[str, Any]:
        """Called when client timer hits 0 in self_paced mode; server verifies expiry."""
        async with self._lock:
            p = self.participants.get(pid)
            if not p or p.kicked:
                raise PermissionError("Session inactive.")
            if self.config.mode != QuizMode.SELF_PACED or self.status != QuizStatus.QUESTION:
                return await self._build_player_payload_locked(p)
            if not (0 <= p.current_q_index < len(self.questions)):
                return await self._build_player_payload_locked(p)

            q = self.questions[p.current_q_index]
            rem = self._compute_self_paced_remaining_ms(p, q)
            if rem <= 250:
                now = time.time()
                limit_ms = self._effective_time_limit(q) * 1000
                if (p.id, q.id) not in self.answers:
                    ans = AnswerRecord(
                        participant_id=p.id,
                        question_id=q.id,
                        chosen_original_index=-1,
                        is_correct=False,
                        points_earned=0,
                        time_taken_ms=limit_ms,
                        answered_at=now,
                    )
                    self.answers[(p.id, q.id)] = ans
                    p.streak = 0
                    p.current_q_index += 1
                    p.q_started_at = None
                    await self.db.record_answer(
                        participant_id=p.id,
                        question_id=q.id,
                        chosen_original_index=-1,
                        is_correct=False,
                        points_earned=0,
                        time_taken_ms=limit_ms,
                        answered_at=now,
                        new_score=p.score,
                        new_streak=0,
                        new_q_index=p.current_q_index,
                        clear_q_started=True,
                    )
            return await self._build_player_payload_locked(p)

    async def record_tab_blur(self, pid: str) -> int:
        async with self._lock:
            p = self.participants.get(pid)
            if not p or p.kicked:
                return 0
            now = time.time()
            p.tab_blurs += 1
            p.last_seen = now
            await self.db.increment_tab_blur(pid, now)
            blurs = p.tab_blurs
        await self.broadcast_admin_only()
        return blurs

    async def can_access_media(
        self, token: str, *, is_admin: bool, player: Optional[ParticipantRecord]
    ) -> Optional[Path]:
        async with self._lock:
            qid = self.media_token_to_qid.get(token)
            if not qid:
                return None
            q = self.question_by_id.get(qid)
            if not q or not q.image:
                return None

            allowed = False
            if is_admin:
                allowed = True
            elif self.config.mode == QuizMode.LIVE:
                # Active only while this exact question is currently live/paused/closed/revealed
                if (
                    self.status in (QuizStatus.QUESTION, QuizStatus.PAUSED, QuizStatus.CLOSED, QuizStatus.REVEAL)
                    and 0 <= self.current_q_index < len(self.questions)
                    and self.questions[self.current_q_index].id == qid
                ):
                    allowed = True
            else:
                # Self-paced: only if authenticated player's current question matches qid
                if (
                    player is not None
                    and not player.kicked
                    and self.status == QuizStatus.QUESTION
                    and 0 <= player.current_q_index < len(self.questions)
                    and self.questions[player.current_q_index].id == qid
                ):
                    allowed = True

            if not allowed:
                return None

            path = (self.media_dir / q.image).resolve()
            if self.media_dir.resolve() not in path.parents or not path.is_file():
                return None
            return path

    # ---------------- Admin Actions ----------------

    async def admin_next_question(self) -> dict[str, Any]:
        async with self._lock:
            if not self.questions:
                raise ValueError("No questions loaded.")
            now = time.time()

            if self.config.mode == QuizMode.SELF_PACED:
                self.status = QuizStatus.QUESTION
                self.current_q_index = 0
                self.question_started_at = now
                self.paused_remaining_ms = None
                await self.db.save_state(
                    mode=self.config.mode.value,
                    status=self.status.value,
                    current_q_index=0,
                    question_started_at=now,
                    paused_remaining_ms=None,
                    updated_at=now,
                )
            else:
                if self.status == QuizStatus.WAITING:
                    next_idx = 0
                else:
                    next_idx = self.current_q_index + 1

                if next_idx >= len(self.questions):
                    self._cancel_timer_locked()
                    self.status = QuizStatus.ENDED
                    self.question_started_at = None
                    self.paused_remaining_ms = None
                    await self.db.save_state(
                        mode=self.config.mode.value,
                        status=self.status.value,
                        current_q_index=self.current_q_index,
                        question_started_at=None,
                        paused_remaining_ms=None,
                        updated_at=now,
                    )
                else:
                    self.current_q_index = next_idx
                    self.status = QuizStatus.QUESTION
                    self.question_started_at = now
                    self.paused_remaining_ms = None
                    q = self.questions[next_idx]
                    limit_ms = self._effective_time_limit(q) * 1000
                    await self.db.save_state(
                        mode=self.config.mode.value,
                        status=self.status.value,
                        current_q_index=next_idx,
                        question_started_at=now,
                        paused_remaining_ms=None,
                        updated_at=now,
                    )
                    self._schedule_timer_locked(limit_ms)

            admin_state = self._build_admin_payload_locked()

        await self.broadcast_state_all()
        return admin_state

    async def admin_pause_or_resume(self) -> dict[str, Any]:
        async with self._lock:
            now = time.time()
            if self.config.mode == QuizMode.SELF_PACED:
                if self.status == QuizStatus.QUESTION:
                    self.status = QuizStatus.PAUSED
                elif self.status == QuizStatus.PAUSED:
                    self.status = QuizStatus.QUESTION
                else:
                    raise ValueError("Quiz is not active.")
                await self.db.save_state(
                    mode=self.config.mode.value,
                    status=self.status.value,
                    current_q_index=self.current_q_index,
                    question_started_at=self.question_started_at,
                    paused_remaining_ms=None,
                    updated_at=now,
                )
            else:
                if self.status == QuizStatus.QUESTION:
                    rem = self._compute_live_remaining_ms()
                    self._cancel_timer_locked()
                    self.paused_remaining_ms = rem
                    self.status = QuizStatus.PAUSED if rem > 0 else QuizStatus.CLOSED
                elif self.status == QuizStatus.PAUSED and (self.paused_remaining_ms or 0) > 0:
                    q = self.questions[self.current_q_index]
                    limit_ms = self._effective_time_limit(q) * 1000
                    elapsed_ms = max(0, limit_ms - int(self.paused_remaining_ms or 0))
                    self.question_started_at = now - (elapsed_ms / 1000.0)
                    rem = int(self.paused_remaining_ms or 0)
                    self.paused_remaining_ms = None
                    self.status = QuizStatus.QUESTION
                    self._schedule_timer_locked(rem)
                else:
                    raise ValueError("Cannot pause or resume in the current state.")

                await self.db.save_state(
                    mode=self.config.mode.value,
                    status=self.status.value,
                    current_q_index=self.current_q_index,
                    question_started_at=self.question_started_at,
                    paused_remaining_ms=self.paused_remaining_ms,
                    updated_at=now,
                )

            admin_state = self._build_admin_payload_locked()

        await self.broadcast_state_all()
        return admin_state

    async def admin_reveal_answer(self) -> dict[str, Any]:
        async with self._lock:
            if self.config.mode != QuizMode.LIVE:
                raise ValueError("Manual reveal is only used in live mode.")
            if not (0 <= self.current_q_index < len(self.questions)):
                raise ValueError("No question is currently active.")
            if not self.config.reveal_answer:
                raise ValueError("Answer reveal is disabled in config.yaml.")

            self._cancel_timer_locked()
            self.paused_remaining_ms = 0
            self.status = QuizStatus.REVEAL
            await self.db.save_state(
                mode=self.config.mode.value,
                status=self.status.value,
                current_q_index=self.current_q_index,
                question_started_at=self.question_started_at,
                paused_remaining_ms=0,
                updated_at=time.time(),
            )
            admin_state = self._build_admin_payload_locked()

        await self.broadcast_state_all()
        return admin_state

    async def admin_end_quiz(self) -> dict[str, Any]:
        async with self._lock:
            self._cancel_timer_locked()
            self.status = QuizStatus.ENDED
            self.paused_remaining_ms = 0
            await self.db.save_state(
                mode=self.config.mode.value,
                status=self.status.value,
                current_q_index=self.current_q_index,
                question_started_at=self.question_started_at,
                paused_remaining_ms=0,
                updated_at=time.time(),
            )
            admin_state = self._build_admin_payload_locked()

        await self.broadcast_state_all()
        return admin_state

    async def admin_reset_quiz(self, keep_participants: bool = True) -> dict[str, Any]:
        async with self._lock:
            self._cancel_timer_locked()
            now = time.time()
            self.status = QuizStatus.WAITING
            self.current_q_index = -1
            self.question_started_at = None
            self.paused_remaining_ms = None
            self.answers.clear()
            self.option_orders.clear()

            if keep_participants:
                kicked_ids = [pid for pid, p in self.participants.items() if p.kicked]
                for pid in kicked_ids:
                    del self.participants[pid]
                for p in self.participants.values():
                    p.score = 0
                    p.streak = 0
                    p.tab_blurs = 0
                    p.current_q_index = 0
                    p.q_started_at = None
            else:
                self.participants.clear()
                self.name_to_pid.clear()

            await self.db.reset_quiz_data(
                self.config.mode.value, now, keep_participants=keep_participants
            )
            admin_state = self._build_admin_payload_locked()

        await self.broadcast_state_all()
        return admin_state

    async def admin_reload_questions(self) -> dict[str, Any]:
        async with self._lock:
            count = self._load_questions_internal()
            if self.current_q_index >= count:
                self.current_q_index = count - 1 if count else -1
            admin_state = self._build_admin_payload_locked()
            admin_state["reloaded_count"] = count
        await self.broadcast_state_all()
        return admin_state

    async def admin_kick_participant(self, pid: str) -> dict[str, Any]:
        kicked_sockets: list[WebSocket] = []
        async with self._lock:
            p = self.participants.get(pid)
            if not p:
                raise ValueError("Participant not found.")
            p.kicked = True
            self.name_to_pid.pop(p.name.lower(), None)
            await self.db.mark_kicked(pid, True)
            kicked_sockets = list(self.player_sockets.pop(pid, set()))
            admin_state = self._build_admin_payload_locked()

        for ws in kicked_sockets:
            try:
                await ws.send_json({"type": "kicked", "message": "Removed from quiz by host."})
                await ws.close(code=4003)
            except Exception:
                pass

        await self.broadcast_admin_and_screen_counts()
        return admin_state

    async def export_results_csv(self) -> str:
        async with self._lock:
            buf = io.StringIO()
            writer = csv.writer(buf)
            q_headers = [f"q_{q.id}_pts" for q in self.questions]
            writer.writerow(
                ["Rank", "Name", "Score", "Streak", "TabBlurs", "CorrectCount", "TotalAnswered"]
                + q_headers
            )
            active = [p for p in self.participants.values() if not p.kicked]
            active.sort(key=lambda p: (-p.score, -p.streak, p.created_at, p.name.lower()))
            for idx, p in enumerate(active, start=1):
                correct_count = 0
                answered_count = 0
                q_pts: list[str] = []
                for q in self.questions:
                    ans = self.answers.get((p.id, q.id))
                    if ans:
                        answered_count += 1
                        if ans.is_correct:
                            correct_count += 1
                        q_pts.append(str(ans.points_earned))
                    else:
                        q_pts.append("")
                writer.writerow(
                    [idx, p.name, p.score, p.streak, p.tab_blurs, correct_count, answered_count]
                    + q_pts
                )
            return buf.getvalue()

    def _build_admin_payload_locked(self) -> dict[str, Any]:
        now = time.time()
        active_participants = [p for p in self.participants.values() if not p.kicked]
        active_participants.sort(key=lambda p: (-p.score, p.name.lower()))

        q_info: Optional[dict[str, Any]] = None
        if 0 <= self.current_q_index < len(self.questions):
            q = self.questions[self.current_q_index]
            dist = self._distribution_for_locked(q)
            q_info = {
                "id": q.id,
                "index": self.current_q_index + 1,
                "total": len(self.questions),
                "question": q.question,
                "image_url": f"/media/{self.qid_to_media_token[q.id]}" if q.image and q.id in self.qid_to_media_token else None,
                "options": q.options,
                "answer": q.answer,  # Admin only!
                "animation": q.animation,
                "time_limit": self._effective_time_limit(q),
                "remaining_ms": self._compute_live_remaining_ms(),
                "points": self._effective_points(q),
                "answered_count": self._answered_count_locked(q.id),
                "distribution": dist,
            }

        return {
            "quiz_title": self.config.quiz_title,
            "mode": self.config.mode.value,
            "status": self.status.value,
            "current_q_index": self.current_q_index,
            "total_questions": len(self.questions),
            "reveal_enabled": self.config.reveal_answer,
            "participant_count": len(active_participants),
            "online_count": sum(1 for p in active_participants if self.player_sockets.get(p.id)),
            "question": q_info,
            "leaderboard": self._leaderboard_locked(10),
            "participants": [
                {
                    "id": p.id,
                    "name": p.name,
                    "score": p.score,
                    "streak": p.streak,
                    "tab_blurs": p.tab_blurs,
                    "online": bool(self.player_sockets.get(p.id)),
                    "current_q_index": p.current_q_index,
                }
                for p in active_participants
            ],
            "server_time": int(now * 1000),
        }

    def _build_screen_payload_locked(self) -> dict[str, Any]:
        """Projector /screen payload: NEVER includes answer unless status == REVEAL."""
        now = time.time()
        payload: dict[str, Any] = {
            "quiz_title": self.config.quiz_title,
            "subtitle": self.config.subtitle,
            "mode": self.config.mode.value,
            "status": self.status.value,
            "total_questions": len(self.questions),
            "participant_count": self._active_participant_count_locked(),
            "reveal_enabled": self.config.reveal_answer,
            "leaderboard": self._leaderboard_locked(10),
            "server_time": int(now * 1000),
        }

        if self.status == QuizStatus.ENDED:
            payload["podium"] = self._leaderboard_locked(3)
            return payload

        if self.config.mode == QuizMode.LIVE and 0 <= self.current_q_index < len(self.questions):
            q = self.questions[self.current_q_index]
            q_data: dict[str, Any] = {
                "id": q.id,
                "index": self.current_q_index + 1,
                "total": len(self.questions),
                "question": q.question,
                "image_url": f"/media/{self.qid_to_media_token[q.id]}" if q.image and q.id in self.qid_to_media_token else None,
                "options": q.options,
                "animation": q.animation,
                "time_limit": self._effective_time_limit(q),
                "remaining_ms": self._compute_live_remaining_ms(),
                "answered_count": self._answered_count_locked(q.id),
            }
            payload["question"] = q_data
            if self.status == QuizStatus.REVEAL and self.config.reveal_answer:
                payload["reveal"] = {
                    "correct_option": q.answer,
                    "distribution": self._distribution_for_locked(q),
                }

        return payload

    async def get_admin_state(self) -> dict[str, Any]:
        async with self._lock:
            return self._build_admin_payload_locked()

    async def get_screen_state(self) -> dict[str, Any]:
        async with self._lock:
            return self._build_screen_payload_locked()

    # ---------------- WebSocket Registry & Broadcasts ----------------

    async def register_player_ws(self, pid: str, ws: WebSocket) -> Optional[dict[str, Any]]:
        async with self._lock:
            p = self.participants.get(pid)
            if not p or p.kicked:
                return None
            self.player_sockets.setdefault(pid, set()).add(ws)
            payload = await self._build_player_payload_locked(p, touch=True)
            admin_payload = self._build_admin_payload_locked()
            screen_payload = self._build_screen_payload_locked()

        await self._send_to_set(self.admin_sockets, {"type": "state", "data": admin_payload})
        await self._send_to_set(self.screen_sockets, {"type": "state", "data": screen_payload})
        return payload

    async def unregister_player_ws(self, pid: str, ws: WebSocket) -> None:
        async with self._lock:
            conns = self.player_sockets.get(pid)
            if conns:
                conns.discard(ws)
                if not conns:
                    del self.player_sockets[pid]

    async def register_screen_ws(self, ws: WebSocket) -> dict[str, Any]:
        async with self._lock:
            self.screen_sockets.add(ws)
            return self._build_screen_payload_locked()

    async def unregister_screen_ws(self, ws: WebSocket) -> None:
        async with self._lock:
            self.screen_sockets.discard(ws)

    async def register_admin_ws(self, ws: WebSocket) -> dict[str, Any]:
        async with self._lock:
            self.admin_sockets.add(ws)
            return self._build_admin_payload_locked()

    async def unregister_admin_ws(self, ws: WebSocket) -> None:
        async with self._lock:
            self.admin_sockets.discard(ws)

    async def _send_safe(self, ws: WebSocket, msg: dict[str, Any]) -> bool:
        try:
            await asyncio.wait_for(ws.send_json(msg), timeout=2.0)
            return True
        except Exception:
            return False

    async def _send_to_set(self, sockets: set[WebSocket], msg: dict[str, Any]) -> None:
        targets = list(sockets)
        if not targets:
            return
        results = await asyncio.gather(
            *(self._send_safe(ws, msg) for ws in targets),
            return_exceptions=True,
        )
        dead = [ws for ws, ok in zip(targets, results) if ok is not True]
        if dead:
            async with self._lock:
                for ws in dead:
                    sockets.discard(ws)

    async def broadcast_admin_only(self) -> None:
        async with self._lock:
            admin_payload = self._build_admin_payload_locked()
        await self._send_to_set(self.admin_sockets, {"type": "state", "data": admin_payload})

    async def broadcast_admin_and_screen_counts(self) -> None:
        async with self._lock:
            admin_payload = self._build_admin_payload_locked()
            screen_payload = self._build_screen_payload_locked()
        await asyncio.gather(
            self._send_to_set(self.admin_sockets, {"type": "state", "data": admin_payload}),
            self._send_to_set(self.screen_sockets, {"type": "state", "data": screen_payload}),
        )

    async def broadcast_state_all(self) -> None:
        player_messages: list[tuple[str, WebSocket, dict[str, Any]]] = []
        async with self._lock:
            admin_payload = self._build_admin_payload_locked()
            screen_payload = self._build_screen_payload_locked()
            for pid, sockets in list(self.player_sockets.items()):
                p = self.participants.get(pid)
                if not p or p.kicked:
                    continue
                p_payload = await self._build_player_payload_locked(p, touch=False)
                msg = {"type": "state", "data": p_payload}
                for ws in list(sockets):
                    player_messages.append((pid, ws, msg))

        async def _deliver_player(pid: str, ws: WebSocket, msg: dict[str, Any]) -> Optional[tuple[str, WebSocket]]:
            ok = await self._send_safe(ws, msg)
            return None if ok else (pid, ws)

        tasks = [
            self._send_to_set(self.admin_sockets, {"type": "state", "data": admin_payload}),
            self._send_to_set(self.screen_sockets, {"type": "state", "data": screen_payload}),
        ]
        player_results = await asyncio.gather(
            *(_deliver_player(pid, ws, msg) for pid, ws, msg in player_messages),
            *tasks,
            return_exceptions=True,
        )
        dead_players = [
            res for res in player_results[: len(player_messages)] if isinstance(res, tuple)
        ]
        if dead_players:
            async with self._lock:
                for pid, ws in dead_players:
                    conns = self.player_sockets.get(pid)
                    if conns:
                        conns.discard(ws)
                        if not conns:
                            del self.player_sockets[pid]
