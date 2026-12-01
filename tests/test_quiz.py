from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from main import create_app
from models.schemas import SecurityConfig
from services.config_loader import QuestionValidationError, load_and_validate_questions
from services.security import SecurityManager


BASE_DIR = Path(__file__).resolve().parent.parent


def _make_test_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    mode: str = "live",
    production: bool = False,
    shuffle_options: bool = True,
):
    cfg_data = yaml.safe_load((BASE_DIR / "config.yaml").read_text(encoding="utf-8"))
    cfg_data["mode"] = mode
    cfg_data["shuffle_options"] = shuffle_options
    cfg_data["security"]["production"] = production
    cfg_data["grace_period_ms"] = 200

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg_data), encoding="utf-8")

    questions = [
        {
            "id": "q1",
            "question": "Coffee question",
            "image": "campus-coffee.svg",
            "options": ["Italy", "Finland", "Colombia", "Japan"],
            "answer": 1,
            "animation": "fade",
            "time_limit": 10,
            "points": 100,
        },
        {
            "id": "q2",
            "question": "Teapot code",
            "image": None,
            "options": ["402", "418", "426", "451"],
            "answer": 1,
            "animation": "morph",
            "time_limit": 10,
            "points": 100,
        },
    ]
    q_path = tmp_path / "questions.json"
    q_path.write_text(json.dumps(questions), encoding="utf-8")

    monkeypatch.setenv("ADMIN_PASSWORD", "club-secret-pass")
    monkeypatch.setenv("SECRET_KEY", "test-secret-key-at-least-32-characters-long")
    monkeypatch.delenv("PRODUCTION", raising=False)

    return create_app(
        config_path=cfg_path,
        questions_path=q_path,
        media_dir=BASE_DIR / "media",
        db_path=tmp_path / "test.db",
    )


def test_questions_validation_rules(tmp_path: Path):
    valid = load_and_validate_questions(BASE_DIR / "data" / "questions.json", BASE_DIR / "media")
    assert len(valid) == 8

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not valid", encoding="utf-8")
    with pytest.raises(QuestionValidationError, match="Malformed JSON"):
        load_and_validate_questions(bad_json, BASE_DIR / "media")

    bad_ans = tmp_path / "bad_ans.json"
    bad_ans.write_text(
        json.dumps([{"id": "q1", "question": "Q?", "options": ["A", "B"], "answer": 5}]),
        encoding="utf-8",
    )
    with pytest.raises(QuestionValidationError, match="out of range"):
        load_and_validate_questions(bad_ans, BASE_DIR / "media")

    bad_img = tmp_path / "bad_img.json"
    bad_img.write_text(
        json.dumps([{"id": "q1", "question": "Q?", "image": "../secret.png", "options": ["A", "B"], "answer": 0}]),
        encoding="utf-8",
    )
    with pytest.raises(QuestionValidationError, match="no path separators"):
        load_and_validate_questions(bad_img, BASE_DIR / "media")


def test_xff_ip_extraction():
    sec = SecurityManager(SecurityConfig(production=False, trust_proxy_headers=True, trusted_proxy_hops=1))
    # Spoofed leftmost IP should be ignored in favor of ngrok's rightmost peer IP
    ip = sec.extract_client_ip({"x-forwarded-for": "1.2.3.4, 203.0.113.42"}, "127.0.0.1")
    assert ip == "203.0.113.42"


def test_production_hides_docs_and_sets_security_headers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app = _make_test_app(tmp_path, monkeypatch, production=True)
    with TestClient(app) as client:
        assert client.get("/docs").status_code == 404
        assert client.get("/openapi.json").status_code == 404
        res = client.get("/")
        assert res.status_code == 200
        assert res.headers["x-content-type-options"] == "nosniff"
        assert res.headers["x-frame-options"] == "DENY"
        assert "content-security-policy" in res.headers
        assert client.get("/screen").status_code == 200
        assert client.get("/host-room-7f3a").status_code == 200
        for asset in (
            "/static/css/theme.css",
            "/static/css/animations.css",
            "/static/js/theme.js",
            "/static/js/quiz.js",
            "/static/js/admin.js",
            "/static/js/screen.js",
            "/static/icons/cozy-mug.svg",
        ):
            assert client.get(asset).status_code == 200


def test_live_quiz_security_media_and_scoring(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app = _make_test_app(tmp_path, monkeypatch, mode="live", shuffle_options=True)
    with TestClient(app) as admin:
        p1 = TestClient(app)
        p2 = TestClient(app)
        # Admin login checks
        assert admin.get("/host-room-7f3a/state").status_code == 401
        assert admin.post("/host-room-7f3a/login", json={"password": "wrong"}).status_code == 401
        login = admin.post("/host-room-7f3a/login", json={"password": "club-secret-pass"})
        assert login.status_code == 200

        # Name validation & uniqueness
        assert p1.post("/api/join", json={"name": "A"}).status_code == 422
        assert p1.post("/api/join", json={"name": "<script>"}).status_code == 422
        assert p1.post("/api/join", json={"name": "Alice"}).status_code == 200
        assert p2.post("/api/join", json={"name": "alice"}).status_code == 409
        assert p2.post("/api/join", json={"name": "Bob"}).status_code == 200

        # Before Q1 starts, admin state has Q1's media token; players must NOT access it
        admin_engine = app.state.engine
        q1_media_tok = admin_engine.qid_to_media_token["q1"]
        assert p1.get(f"/media/{q1_media_tok}").status_code == 403

        # Start Q1
        start = admin.post("/host-room-7f3a/next")
        assert start.status_code == 200

        # Player & /screen state MUST NOT leak 'answer'
        p1_state = p1.get("/api/state").json()
        screen_state = p2.get("/api/screen/state").json()
        assert "answer" not in p1_state["question"]
        assert "reveal" not in p1_state
        assert "answer" not in screen_state["question"]
        assert "reveal" not in screen_state

        # Active media IS now accessible
        img_url = p1_state["question"]["image_url"]
        assert img_url
        media_res = p1.get(img_url)
        assert media_res.status_code == 200
        assert "no-store" in media_res.headers["cache-control"]

        # Find "Finland" in p1's shuffled options and submit
        fin_idx = p1_state["question"]["options"].index("Finland")
        ans1 = p1.post("/api/answer", json={"question_id": "q1", "option_index": fin_idx})
        assert ans1.status_code == 200
        ans1_data = ans1.json()
        assert ans1_data["locked_in"] is True
        assert "reveal" not in ans1_data

        # Duplicate answer rejected
        dup = p1.post("/api/answer", json={"question_id": "q1", "option_index": fin_idx})
        assert dup.status_code == 400

        # Wrong answer for p2
        p2_state = p2.get("/api/state").json()
        wrong_idx = p2_state["question"]["options"].index("Italy")
        assert p2.post("/api/answer", json={"question_id": "q1", "option_index": wrong_idx}).status_code == 200

        # Reveal answer
        rev = admin.post("/host-room-7f3a/reveal")
        assert rev.status_code == 200
        p1_after = p1.get("/api/state").json()
        assert p1_after["reveal"]["is_correct"] is True
        assert p1_after["reveal"]["points_earned"] >= 100
        assert p1_after["participant"]["score"] >= 100

        # Advance to Q2 -> Q1's media URL becomes 403 forbidden
        assert admin.post("/host-room-7f3a/next").status_code == 200
        assert p1.get(img_url).status_code == 403

        # Tab blur report
        blur = p2.post("/api/blur", json={"question_id": "q2"})
        assert blur.status_code == 200
        assert blur.json()["tab_blurs"] == 1

        # CSV export
        csv_res = admin.get("/host-room-7f3a/export.csv")
        assert csv_res.status_code == 200
        assert "Alice" in csv_res.text and "Bob" in csv_res.text

        # Kick Bob
        bob_id = p2_state["participant"]["id"]
        assert admin.post("/host-room-7f3a/kick", json={"participant_id": bob_id}).status_code == 200
        assert p2.get("/api/state").status_code == 401


def test_late_answer_rejected_and_self_paced_flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app = _make_test_app(tmp_path, monkeypatch, mode="self_paced", shuffle_options=False)
    with TestClient(app) as admin, TestClient(app) as p1:
        admin.post("/host-room-7f3a/login", json={"password": "club-secret-pass"})
        p1.post("/api/join", json={"name": "Charlie"})

        # Lobby before host starts
        assert p1.get("/api/state").json()["status"] == "waiting"

        # Start self-paced quiz
        admin.post("/host-room-7f3a/next")
        s1 = p1.get("/api/state").json()
        assert s1["question"]["id"] == "q1"

        # Answer Q1 (index 1 = Finland)
        a1 = p1.post("/api/answer", json={"question_id": "q1", "option_index": 1}).json()
        assert a1["accepted"] is True
        assert a1["reveal"]["is_correct"] is True
        assert a1["finished"] is False

        # Fetch Q2
        s2 = p1.get("/api/state").json()
        assert s2["question"]["id"] == "q2"

        # Simulate expired server timestamp for Q2
        pid = s2["participant"]["id"]
        app.state.engine.participants[pid].q_started_at = time.time() - 25.0
        a2 = p1.post("/api/answer", json={"question_id": "q2", "option_index": 1}).json()
        assert a2["accepted"] is False
        assert a2["timed_out"] is True
        assert a2["finished"] is True

        # Player finished -> sees podium/ended state
        end_state = p1.get("/api/state").json()
        assert end_state["status"] == "ended"
        assert len(end_state["podium"]) == 1
