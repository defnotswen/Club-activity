from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import time
from collections import defaultdict, deque
from typing import Any, Optional

from fastapi import Request, Response, WebSocket

from models.schemas import SecurityConfig


PLAYER_COOKIE_NAME = "quiz_session"
ADMIN_COOKIE_NAME = "quiz_admin"


def _b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


class SecurityManager:
    """Handles signed cookies, opaque media tokens, IP extraction, and rate limiting."""

    def __init__(self, security_cfg: SecurityConfig) -> None:
        self.cfg = security_cfg

        secret = os.getenv("SECRET_KEY", "").strip()
        if not secret:
            if self.cfg.production:
                raise RuntimeError("SECRET_KEY environment variable must be set in production mode.")
            # Ephemeral dev fallback so local preview works out of the box if .env isn't created yet
            secret = secrets.token_hex(32)
            self.using_ephemeral_secret = True
        else:
            self.using_ephemeral_secret = False
        self._secret_bytes = secret.encode("utf-8")

        self._admin_password = os.getenv("ADMIN_PASSWORD", "").strip()
        if not self._admin_password and self.cfg.production:
            raise RuntimeError("ADMIN_PASSWORD environment variable must be set in production mode.")

        self._media_salt = secrets.token_hex(16)
        self._rate_buckets: dict[str, deque[float]] = defaultdict(deque)
        self._rate_lock = asyncio.Lock()

    def admin_password_configured(self) -> bool:
        return bool(self._admin_password)

    def verify_admin_password(self, candidate: str) -> bool:
        if not self._admin_password:
            return False
        return hmac.compare_digest(
            candidate.encode("utf-8"), self._admin_password.encode("utf-8")
        )

    def rotate_media_salt(self) -> None:
        self._media_salt = secrets.token_hex(16)

    def media_token_for(self, question_id: str) -> str:
        digest = hmac.new(
            self._secret_bytes,
            f"media:{self._media_salt}:{question_id}".encode("utf-8"),
            hashlib.sha256,
        ).digest()
        return _b64u_encode(digest[:18])

    def sign_payload(self, purpose: str, payload: dict[str, Any], ttl_seconds: int = 86400) -> str:
        envelope = {
            "p": purpose,
            "exp": int(time.time()) + ttl_seconds,
            "d": payload,
        }
        raw = json.dumps(envelope, separators=(",", ":"), sort_keys=True).encode("utf-8")
        body = _b64u_encode(raw)
        sig = hmac.new(self._secret_bytes, body.encode("ascii"), hashlib.sha256).digest()
        return f"{body}.{_b64u_encode(sig)}"

    def verify_token(self, token: Optional[str], expected_purpose: str) -> Optional[dict[str, Any]]:
        if not token or "." not in token:
            return None
        try:
            body, sig_b64 = token.split(".", 1)
            expected_sig = hmac.new(
                self._secret_bytes, body.encode("ascii"), hashlib.sha256
            ).digest()
            actual_sig = _b64u_decode(sig_b64)
            if not hmac.compare_digest(expected_sig, actual_sig):
                return None
            envelope = json.loads(_b64u_decode(body).decode("utf-8"))
            if envelope.get("p") != expected_purpose:
                return None
            if int(envelope.get("exp", 0)) < int(time.time()):
                return None
            data = envelope.get("d")
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def is_https_request(self, request: Request) -> bool:
        if self.cfg.production:
            return True
        if request.url.scheme == "https":
            return True
        if self.cfg.trust_proxy_headers:
            proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
            if proto == "https":
                return True
        return False

    def set_signed_cookie(
        self,
        response: Response,
        request: Request,
        cookie_name: str,
        purpose: str,
        payload: dict[str, Any],
        ttl_seconds: int = 86400,
    ) -> None:
        token = self.sign_payload(purpose, payload, ttl_seconds=ttl_seconds)
        response.set_cookie(
            key=cookie_name,
            value=token,
            max_age=ttl_seconds,
            httponly=True,
            samesite="lax",
            secure=self.is_https_request(request),
            path="/",
        )

    def clear_cookie(self, response: Response, cookie_name: str) -> None:
        response.delete_cookie(key=cookie_name, path="/", samesite="lax")

    def extract_client_ip(self, headers: Any, direct_host: Optional[str]) -> str:
        """
        Safely extract client IP. Behind ngrok (1 proxy hop), ngrok appends the
        real peer IP at the rightmost end of X-Forwarded-For, so selecting
        `parts[-trusted_proxy_hops]` avoids client-spoofed leftmost entries.
        """
        fallback = direct_host or "unknown"
        if not self.cfg.trust_proxy_headers:
            return fallback

        xff = headers.get("x-forwarded-for") if headers else None
        if not xff:
            return fallback

        parts = [p.strip() for p in xff.split(",") if p.strip()]
        if not parts:
            return fallback

        idx = max(0, len(parts) - self.cfg.trusted_proxy_hops)
        candidate = parts[idx]
        try:
            return str(ipaddress.ip_address(candidate))
        except ValueError:
            return fallback

    def get_request_ip(self, request: Request) -> str:
        direct = request.client.host if request.client else None
        return self.extract_client_ip(request.headers, direct)

    def get_ws_ip(self, websocket: WebSocket) -> str:
        direct = websocket.client.host if websocket.client else None
        return self.extract_client_ip(websocket.headers, direct)

    async def check_rate_limit(self, bucket_key: str, max_per_minute: int) -> bool:
        now = time.monotonic()
        cutoff = now - 60.0
        async with self._rate_lock:
            dq = self._rate_buckets[bucket_key]
            while dq and dq[0] < cutoff:
                dq.popleft()
            if len(dq) >= max_per_minute:
                return False
            dq.append(now)
            # Periodic light cleanup if many keys accumulate
            if len(self._rate_buckets) > 5000:
                stale = [k for k, v in self._rate_buckets.items() if not v or v[-1] < cutoff]
                for k in stale[:1000]:
                    del self._rate_buckets[k]
            return True
