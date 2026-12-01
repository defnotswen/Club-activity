from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse


router = APIRouter()


@router.get("/screen", response_class=HTMLResponse)
async def screen_page(request: Request):
    templates = request.app.state.templates
    cfg = request.app.state.config
    return templates.TemplateResponse(
        request,
        "screen.html",
        {
            "quiz_title": cfg.quiz_title,
            "subtitle": cfg.subtitle,
            "mode": cfg.mode.value,
        },
    )


@router.get("/api/screen/state")
async def screen_state(request: Request):
    security = request.app.state.security
    cfg = request.app.state.config
    ip = security.get_request_ip(request)
    if not await security.check_rate_limit(f"screen:{ip}", cfg.security.rate_limits.api_per_minute):
        raise HTTPException(status_code=429, detail="Rate limit exceeded.")
    return await request.app.state.engine.get_screen_state()


@router.websocket("/ws/screen")
async def screen_ws(websocket: WebSocket):
    engine = websocket.app.state.engine
    security = websocket.app.state.security
    cfg = websocket.app.state.config
    ip = security.get_ws_ip(websocket)
    if not await security.check_rate_limit(f"ws_screen:{ip}", cfg.security.rate_limits.ws_per_minute):
        await websocket.close(code=4429)
        return

    await websocket.accept()
    initial = await engine.register_screen_ws(websocket)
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
        await engine.unregister_screen_ws(websocket)
