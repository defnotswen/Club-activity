from __future__ import annotations

import re
from enum import Enum
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator


ALLOWED_ANIMATIONS = (
    "morph",
    "fade",
    "slide",
    "rise",
    "flip",
    "zoom",
    "typewriter",
    "none",
)

AnimationType = Literal[
    "morph", "fade", "slide", "rise", "flip", "zoom", "typewriter", "none"
]

ALLOWED_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg"}
SAFE_FILENAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")
SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


class QuizMode(str, Enum):
    LIVE = "live"
    SELF_PACED = "self_paced"


class QuizStatus(str, Enum):
    WAITING = "waiting"
    QUESTION = "question"
    PAUSED = "paused"
    CLOSED = "closed"
    REVEAL = "reveal"
    ENDED = "ended"


class SpeedBonusConfig(BaseModel):
    enabled: bool = True
    max_bonus: int = Field(default=50, ge=0, le=1000)


class StreakBonusConfig(BaseModel):
    enabled: bool = True
    per_streak: int = Field(default=15, ge=0, le=500)
    max_bonus: int = Field(default=60, ge=0, le=2000)


class AdminConfig(BaseModel):
    path: str = "/host-room-7f3a"

    @field_validator("path")
    @classmethod
    def validate_path(cls, v: str) -> str:
        v = v.strip()
        if not v.startswith("/"):
            v = "/" + v
        v = v.rstrip("/") or "/host-room-7f3a"
        if v in {"/", "/admin", "/screen", "/api", "/static", "/media", "/ws"}:
            raise ValueError(f"Admin path '{v}' must be non-obvious and cannot collide with app routes.")
        return v


class RateLimitConfig(BaseModel):
    join_per_minute: int = Field(default=200, ge=1, le=20000)
    answer_ip_per_minute: int = Field(default=300, ge=1, le=20000)
    answer_session_per_minute: int = Field(default=20, ge=1, le=10000)
    api_per_minute: int = Field(default=1000, ge=1, le=50000)
    admin_login_per_minute: int = Field(default=10, ge=1, le=1000)
    ws_per_minute: int = Field(default=200, ge=1, le=10000)


class SecurityConfig(BaseModel):
    production: bool = False
    trust_proxy_headers: bool = True
    trusted_proxy_hops: int = Field(default=1, ge=1, le=10)
    rate_limits: RateLimitConfig = Field(default_factory=RateLimitConfig)


class AppConfig(BaseModel):
    quiz_title: str = "Cozy Campus Quiz Night"
    subtitle: str = "Grab a warm drink, settle in, and have fun"
    mode: QuizMode = QuizMode.LIVE
    default_time_limit: int = Field(default=20, ge=5, le=300)
    default_points: int = Field(default=100, ge=10, le=10000)
    shuffle_options: bool = True
    reveal_answer: bool = True
    auto_reveal_on_timeout: bool = False
    grace_period_ms: int = Field(default=500, ge=0, le=5000)
    speed_bonus: SpeedBonusConfig = Field(default_factory=SpeedBonusConfig)
    streak_bonus: StreakBonusConfig = Field(default_factory=StreakBonusConfig)
    admin: AdminConfig = Field(default_factory=AdminConfig)
    security: SecurityConfig = Field(default_factory=SecurityConfig)


class QuestionRaw(BaseModel):
    id: str
    question: str
    image: Optional[str] = None
    options: list[str]
    answer: int
    animation: AnimationType = "fade"
    time_limit: Optional[int] = Field(default=None, ge=5, le=300)
    points: Optional[int] = Field(default=None, ge=10, le=10000)

    @field_validator("id")
    @classmethod
    def validate_id(cls, v: str) -> str:
        v = v.strip()
        if not SAFE_ID_RE.match(v):
            raise ValueError(
                f"Question id '{v}' must be 1-64 chars of letters, numbers, '_' or '-'."
            )
        return v

    @field_validator("question")
    @classmethod
    def validate_question(cls, v: str) -> str:
        v = CONTROL_CHARS_RE.sub("", v).strip()
        if not v:
            raise ValueError("Question text cannot be empty.")
        if len(v) > 600:
            raise ValueError("Question text cannot exceed 600 characters.")
        return v

    @field_validator("image")
    @classmethod
    def validate_image(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v = v.strip()
        if not v:
            return None
        if not SAFE_FILENAME_RE.match(v) or ".." in v or "/" in v or "\\" in v:
            raise ValueError(
                f"Image filename '{v}' must be a simple filename inside media/ with no path separators."
            )
        ext = Path(v).suffix.lower()
        if ext not in ALLOWED_IMAGE_EXTENSIONS:
            raise ValueError(
                f"Image '{v}' has unsupported extension '{ext}'. Allowed: {sorted(ALLOWED_IMAGE_EXTENSIONS)}"
            )
        return v

    @field_validator("options")
    @classmethod
    def validate_options(cls, v: list[str]) -> list[str]:
        if not (2 <= len(v) <= 6):
            raise ValueError("Each question must have between 2 and 6 options.")
        cleaned = []
        for idx, opt in enumerate(v):
            text = CONTROL_CHARS_RE.sub("", str(opt)).strip()
            if not text:
                raise ValueError(f"Option at index {idx} cannot be empty.")
            if len(text) > 250:
                raise ValueError(f"Option at index {idx} exceeds 250 characters.")
            cleaned.append(text)
        return cleaned

    @model_validator(mode="after")
    def validate_answer_index(self) -> "QuestionRaw":
        if not (0 <= self.answer < len(self.options)):
            raise ValueError(
                f"Question '{self.id}': answer index {self.answer} is out of range for {len(self.options)} options."
            )
        return self


class JoinRequest(BaseModel):
    name: str

    @field_validator("name")
    @classmethod
    def sanitize_name(cls, v: str) -> str:
        v = CONTROL_CHARS_RE.sub("", v)
        v = re.sub(r"\s+", " ", v).strip()
        if "<" in v or ">" in v:
            raise ValueError("Name cannot contain '<' or '>'.")
        if len(v) < 2 or len(v) > 20:
            raise ValueError("Name must be between 2 and 20 characters.")
        return v


class AnswerSubmitRequest(BaseModel):
    question_id: str
    option_index: int = Field(..., ge=0, le=5)

    @field_validator("question_id")
    @classmethod
    def validate_qid(cls, v: str) -> str:
        v = v.strip()
        if not SAFE_ID_RE.match(v):
            raise ValueError("Invalid question_id.")
        return v


class TabBlurRequest(BaseModel):
    question_id: Optional[str] = None


class AdminLoginRequest(BaseModel):
    password: str = Field(..., min_length=1, max_length=256)


class KickParticipantRequest(BaseModel):
    participant_id: str = Field(..., min_length=1, max_length=64)
