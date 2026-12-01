from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, PlainTextResponse

from models.schemas import AdminLoginRequest, KickParticipantRequest
from services.config_loader import QuestionValidationError
from services.security import ADMIN_COOKIE_NAME


def create_admin_router(admin_prefix: str) -> APIRouter:
    router = APIRouter(prefix=admin_prefix)

    def _is_admin_cookie(request_or_ws) -> bool:
        security = request_or_ws.app.state.security
        token = request_or_ws.cookies.get(ADMIN_COOKIE_NAME)
        data = security.verify_token(token, "admin")
        return bool(data and data.get("role") == "admin")

    def _require_admin(request: Request) -> None:
        if not _is_admin_cookie(request):
            raise HTTPException(status_code=401, detail="Admin authentication required.")

    @router.get("", response_class=HTMLResponse)
    @router.get("/", response_class=HTMLResponse)
    async def admin_page(request: Request):
        templates = request.app.state.templates
        cfg = request.app.state.config
        security = request.app.state.security
        return templates.TemplateResponse(
            request,
            "admin.html",
            {
                "quiz_title": cfg.quiz_title,
                "admin_path": admin_prefix,
                "authenticated": _is_admin_cookie(request),
                "password_configured": security.admin_password_configured(),
            },
        )

    @router.post("/login")
    async def admin_login(payload: AdminLoginRequest, request: Request, response: Response):
        security = request.app.state.security
        cfg = request.app.state.config
        engine = request.app.state.engine
        ip = security.get_request_ip(request)

        if not await security.check_rate_limit(
            f"admin_login:{ip}", cfg.security.rate_limits.admin_login_per_minute
        ):
            raise HTTPException(status_code=429, detail="Too many login attempts. Wait a minute.")

        if not security.admin_password_configured():
            raise HTTPException(
                status_code=503,
                detail="ADMIN_PASSWORD is not set in environment variables.",
            )

        if not security.verify_admin_password(payload.password):
            raise HTTPException(status_code=401, detail="Incorrect host password.")

        security.set_signed_cookie(
            response,
            request,
            ADMIN_COOKIE_NAME,
            "admin",
            {"role": "admin"},
            ttl_seconds=43200,
        )
        return await engine.get_admin_state()

    @router.post("/logout")
    async def admin_logout(request: Request, response: Response):
        security = request.app.state.security
        security.clear_cookie(response, ADMIN_COOKIE_NAME)
        return {"ok": True}

    @router.get("/state")
    async def admin_state(request: Request):
        _require_admin(request)
        return await request.app.state.engine.get_admin_state()

    @router.post("/next")
    async def admin_next(request: Request):
        _require_admin(request)
        try:
            return await request.app.state.engine.admin_next_question()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/pause")
    async def admin_pause_resume(request: Request):
        _require_admin(request)
        try:
            return await request.app.state.engine.admin_pause_or_resume()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/reveal")
    async def admin_reveal(request: Request):
        _require_admin(request)
        try:
            return await request.app.state.engine.admin_reveal_answer()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/end")
    async def admin_end(request: Request):
        _require_admin(request)
        return await request.app.state.engine.admin_end_quiz()

    @router.post("/reset")
    async def admin_reset(
        request: Request,
        keep_participants: bool = Query(default=True),
    ):
        _require_admin(request)
        return await request.app.state.engine.admin_reset_quiz(
            keep_participants=keep_participants
        )

    @router.post("/reload")
    async def admin_reload(request: Request):
        _require_admin(request)
        try:
            return await request.app.state.engine.admin_reload_questions()
        except QuestionValidationError as exc:
            raise HTTPException(status_code=400, detail=f"questions.json error: {exc}") from exc

    @router.post("/kick")
    async def admin_kick(payload: KickParticipantRequest, request: Request):
        _require_admin(request)
        try:
            return await request.app.state.engine.admin_kick_participant(payload.participant_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/export.csv")
    async def admin_export_csv(request: Request):
        _require_admin(request)
        csv_text = await request.app.state.engine.export_results_csv()
        return PlainTextResponse(
            content=csv_text,
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": 'attachment; filename="quiz-results.csv"',
                "Cache-Control": "no-store",
            },
        )

    @router.websocket("/ws")
    async def admin_ws(websocket: WebSocket):
        if not _is_admin_cookie(websocket):
            await websocket.close(code=4001)
            return
        engine = websocket.app.state.engine
        await websocket.accept()
        initial = await engine.register_admin_ws(websocket)
        try:
            await websocket.send_json({"type": "state", "data": initial})
            while True:
                msg = await websocket.receive_json()
                if isinstance(msg, dict) and msg.get("type") == "ping":
                    await websocket.send_json({"type": "pong"})
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            await engine.unregister_admin_ws(websocket)

    return router
