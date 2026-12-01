from __future__ import annotations

import mimetypes

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

from services.security import ADMIN_COOKIE_NAME, PLAYER_COOKIE_NAME


router = APIRouter()


@router.get("/media/{token}")
async def serve_question_media(token: str, request: Request):
    engine = request.app.state.engine
    security = request.app.state.security
    cfg = request.app.state.config

    ip = security.get_request_ip(request)
    if not await security.check_rate_limit(f"media:{ip}", cfg.security.rate_limits.api_per_minute):
        raise HTTPException(status_code=429, detail="Rate limit exceeded.")

    admin_data = security.verify_token(request.cookies.get(ADMIN_COOKIE_NAME), "admin")
    is_admin = bool(admin_data and admin_data.get("role") == "admin")

    player_data = security.verify_token(request.cookies.get(PLAYER_COOKIE_NAME), "player")
    player = await engine.authenticate_player(player_data)

    file_path = await engine.can_access_media(token, is_admin=is_admin, player=player)
    if file_path is None:
        raise HTTPException(status_code=403, detail="Media is not available right now.")

    media_type, _ = mimetypes.guess_type(str(file_path))
    if file_path.suffix.lower() == ".svg":
        media_type = "image/svg+xml"

    headers = {
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
    }
    return FileResponse(
        path=file_path,
        media_type=media_type or "application/octet-stream",
        headers=headers,
    )
