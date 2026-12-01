from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from models.database import Database
from routers import media, player, screen
from routers.admin import create_admin_router
from services.config_loader import load_app_config
from services.quiz_engine import QuizEngine
from services.security import SecurityManager


BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

logger = logging.getLogger("campus_quiz")


def create_app(
    *,
    config_path: Path | None = None,
    questions_path: Path | None = None,
    media_dir: Path | None = None,
    db_path: Path | None = None,
) -> FastAPI:
    cfg_path = config_path or (BASE_DIR / "config.yaml")
    q_path = questions_path or (BASE_DIR / "data" / "questions.json")
    m_dir = media_dir or (BASE_DIR / "media")
    resolved_db = db_path or Path(os.getenv("QUIZ_DB_PATH", str(BASE_DIR / "data" / "quiz.db")))

    cfg = load_app_config(cfg_path)
    is_prod = cfg.security.production

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db = Database(resolved_db)
        await db.connect()
        security = SecurityManager(cfg.security)
        if security.using_ephemeral_secret:
            logger.warning(
                "SECRET_KEY is not set; using an ephemeral dev key. Set SECRET_KEY in .env for persistent sessions."
            )
        if not security.admin_password_configured():
            logger.warning(
                "ADMIN_PASSWORD is not set; admin login will stay locked until ADMIN_PASSWORD is configured."
            )

        engine = QuizEngine(
            config=cfg,
            db=db,
            security=security,
            questions_path=q_path,
            media_dir=m_dir,
        )
        await engine.initialize()

        app.state.config = cfg
        app.state.db = db
        app.state.security = security
        app.state.engine = engine
        app.state.templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

        try:
            yield
        finally:
            await engine.shutdown()
            await db.close()

    app = FastAPI(
        title=cfg.quiz_title,
        lifespan=lifespan,
        docs_url=None if is_prod else "/docs",
        redoc_url=None if is_prod else "/redoc",
        openapi_url=None if is_prod else "/openapi.json",
    )

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault(
            "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
        )
        if not request.url.path.startswith("/media/"):
            response.headers.setdefault(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self'; style-src 'self'; "
                "img-src 'self' data:; connect-src 'self' ws: wss:; font-src 'self'; "
                "object-src 'none'; base-uri 'self'; frame-ancestors 'none'",
            )
        return response

    @app.exception_handler(Exception)
    async def fallback_exception_handler(request: Request, exc: Exception):
        logger.exception("Unhandled error on %s", request.url.path)
        return JSONResponse(
            status_code=500,
            content={"detail": "Something hiccupped on our end. Please try again."},
        )

    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
    app.include_router(player.router)
    app.include_router(media.router)
    app.include_router(screen.router)
    app.include_router(create_admin_router(cfg.admin.path))

    return app


app = create_app()
