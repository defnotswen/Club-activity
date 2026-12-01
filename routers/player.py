from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse

from models.schemas import AnswerSubmitRequest, JoinRequest, TabBlurRequest
from services.security import PLAYER_COOKIE_NAME


router = APIRouter()


def _ctx(request: Request):
    return (
        request.app.state.engine,
        request.app.state.security,
        request.app.state.templates,
        request.app.state.config,
    )


async def _require_player(request: Request):
    engine, security, _, cfg = _ctx(request)
    ip = security.get_request_ip(request)
    if not await security.check_rate_limit(f"api:{ip}", cfg.security.rate_limits.api_per_minute):
        raise HTTPException(status_code=429, detail="Too many requests. Take a breath and try again.")
    token = request.cookies.get(PLAYER_COOKIE_NAME)
    session_data = security.verify_token(token, "player")
    player = await engine.authenticate_player(session_data)
    if not player:
        raise HTTPException(status_code=401, detail="Not joined or session expired.")
    return player, engine, security, cfg


@router.get("/", response_class=HTMLResponse)
async def player_page(request: Request):
    _, _, templates, cfg = _ctx(request)
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "quiz_title": cfg.quiz_title,
            "subtitle": cfg.subtitle,
            "mode": cfg.mode.value,
        },
    )


@router.post("/api/join")
async def join_quiz(payload: JoinRequest, request: Request, response: Response):
    engine, security, _, cfg = _ctx(request)
    ip = security.get_request_ip(request)
    if not await security.check_rate_limit(f"join:{ip}", cfg.security.rate_limits.join_per_minute):
        raise HTTPException(status_code=429, detail="Too many join attempts. Please wait a moment.")

    existing_cookie = request.cookies.get(PLAYER_COOKIE_NAME)
    existing_session = security.verify_token(existing_cookie, "player")

    try:
        player, created_new = await engine.join_or_resume(payload.name, existing_session)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    security.set_signed_cookie(
        response,
        request,
        PLAYER_COOKIE_NAME,
        "player",
        {"pid": player.id, "nonce": player.session_nonce},
        ttl_seconds=86400,
    )
    if created_new:
        await engine.broadcast_admin_and_screen_counts()
    state = await engine.get_player_state(player.id)
    return state


@router.get("/api/state")
async def get_state(request: Request):
    player, engine, _, _ = await _require_player(request)
    return await engine.get_player_state(player.id)


@router.post("/api/answer")
async def submit_answer(payload: AnswerSubmitRequest, request: Request):
    player, engine, security, cfg = await _require_player(request)
    ip = security.get_request_ip(request)
    ok_ip = await security.check_rate_limit(f"ans_ip:{ip}", cfg.security.rate_limits.answer_ip_per_minute)
    ok_sess = await security.check_rate_limit(
        f"ans_pid:{player.id}", cfg.security.rate_limits.answer_session_per_minute
    )
    if not (ok_ip and ok_sess):
        raise HTTPException(status_code=429, detail="Slow down just a bit!")

    try:
        return await engine.submit_answer(player.id, payload.question_id, payload.option_index)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/advance")
async def advance_self_paced(request: Request):
    player, engine, _, _ = await _require_player(request)
    try:
        return await engine.advance_timed_out_self_paced(player.id)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.post("/api/blur")
async def report_tab_blur(payload: TabBlurRequest, request: Request):
    player, engine, security, cfg = await _require_player(request)
    if not await security.check_rate_limit(f"blur:{player.id}", 60):
        return {"ok": True}
    count = await engine.record_tab_blur(player.id)
    return {"ok": True, "tab_blurs": count}


@router.post("/api/leave")
async def leave_quiz(request: Request, response: Response):
    security = request.app.state.security
    security.clear_cookie(response, PLAYER_COOKIE_NAME)
    return {"ok": True}


@router.websocket("/ws")
async def player_ws(websocket: WebSocket):
    engine = websocket.app.state.engine
    security = websocket.app.state.security
    cfg = websocket.app.state.config

    ip = security.get_ws_ip(websocket)
    if not await security.check_rate_limit(f"ws:{ip}", cfg.security.rate_limits.ws_per_minute):
        await websocket.close(code=4429)
        return

    token = websocket.cookies.get(PLAYER_COOKIE_NAME)
    session_data = security.verify_token(token, "player")
    player = await engine.authenticate_player(session_data)
    if not player:
        await websocket.close(code=4001)
        return

    await websocket.accept()
    initial_state = await engine.register_player_ws(player.id, websocket)
    if initial_state is None:
        await websocket.close(code=4003)
        return

    try:
        await websocket.send_json({"type": "state", "data": initial_state})
        while True:
            msg = await websocket.receive_json()
            if not isinstance(msg, dict):
                continue
            mtype = msg.get("type")
            if mtype == "ping":
                await websocket.send_json({"type": "pong"})
            elif mtype == "sync":
                fresh = await engine.get_player_state(player.id)
                await websocket.send_json({"type": "state", "data": fresh})
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        await engine.unregister_player_ws(player.id, websocket)
        await engine.broadcast_admin_only()
