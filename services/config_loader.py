from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Optional

import yaml
from pydantic import ValidationError

from models.schemas import AppConfig, QuestionRaw


class QuestionValidationError(Exception):
    """Raised when data/questions.json fails schema or asset validation."""


def load_app_config(config_path: Path) -> AppConfig:
    if not config_path.exists():
        raise FileNotFoundError(f"Configuration file not found: {config_path}")
    with config_path.open("r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"config.yaml must contain a YAML mapping, got {type(raw).__name__}")

    # Environment overrides
    admin_path_env = os.getenv("ADMIN_PATH", "").strip()
    if admin_path_env:
        raw.setdefault("admin", {})["path"] = admin_path_env

    prod_env = os.getenv("PRODUCTION", "").strip().lower()
    if prod_env in {"1", "true", "yes", "on"}:
        raw.setdefault("security", {})["production"] = True
    elif prod_env in {"0", "false", "no", "off"}:
        raw.setdefault("security", {})["production"] = False

    return AppConfig.model_validate(raw)


def load_and_validate_questions(
    questions_path: Path, media_dir: Path
) -> list[QuestionRaw]:
    if not questions_path.exists():
        raise QuestionValidationError(f"Questions file not found: {questions_path}")

    try:
        text = questions_path.read_text(encoding="utf-8")
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise QuestionValidationError(
            f"Malformed JSON in {questions_path.name} at line {exc.lineno}, column {exc.colno}: {exc.msg}"
        ) from exc

    if isinstance(data, dict) and "questions" in data:
        data = data["questions"]

    if not isinstance(data, list) or len(data) == 0:
        raise QuestionValidationError(
            f"{questions_path.name} must be a non-empty JSON array of question objects."
        )

    questions: list[QuestionRaw] = []
    seen_ids: set[str] = set()
    errors: list[str] = []

    for idx, item in enumerate(data):
        if not isinstance(item, dict):
            errors.append(f"Item #{idx + 1}: expected a JSON object, got {type(item).__name__}.")
            continue
        try:
            q = QuestionRaw.model_validate(item)
        except ValidationError as exc:
            details = "; ".join(
                f"{'.'.join(str(p) for p in err['loc']) or 'entry'}: {err['msg']}"
                for err in exc.errors()
            )
            errors.append(f"Item #{idx + 1} (id={item.get('id', '?')}): {details}")
            continue

        if q.id in seen_ids:
            errors.append(f"Item #{idx + 1}: duplicate question id '{q.id}'.")
            continue
        seen_ids.add(q.id)

        if q.image is not None:
            img_path = (media_dir / q.image).resolve()
            media_root = media_dir.resolve()
            if media_root not in img_path.parents or not img_path.is_file():
                errors.append(
                    f"Question '{q.id}': image '{q.image}' does not exist in {media_dir.name}/."
                )
                continue

        questions.append(q)

    if errors:
        raise QuestionValidationError(" | ".join(errors))

    return questions
