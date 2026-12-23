"""Dashboard authentication: password login (scrypt hashes), trusted reverse-proxy header (SSO through
oauth2-proxy, Authelia, Cloudflare Access, ...), or none for local use only. Plus CSRF tokens for forms."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from urllib.parse import quote

from fastapi import HTTPException, Request

from marketing_agent.config import AppConfig, UserConfig

SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**14, 8, 1
# Without sign-in, a server binds to one of LOCAL_ADDRESSES and answers only requests whose Host header names
# one of LOCAL_HOSTS, so that a web page cannot reach it through DNS rebinding.
LOCAL_ADDRESSES = ("127.0.0.1", "localhost", "::1")
LOCAL_HOSTS = ("127.0.0.1", "localhost", "[::1]")
LOCAL_USER = UserConfig(email="local@localhost", name="Local operator", role="admin")


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=64)
    salt_b64, digest_b64 = base64.b64encode(salt).decode(), base64.b64encode(digest).decode()
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt_b64}${digest_b64}"


def verify_password(password: str, stored: str | None) -> bool:
    if not stored:
        return False
    try:
        scheme, n, r, p, salt_b64, hash_b64 = stored.split("$")
    except ValueError:
        return False
    if scheme != "scrypt":
        return False
    expected = base64.b64decode(hash_b64)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=base64.b64decode(salt_b64),
        n=int(n),
        r=int(r),
        p=int(p),
        dklen=len(expected),
    )
    return hmac.compare_digest(digest, expected)


def current_user(request: Request) -> UserConfig | None:
    cfg: AppConfig = request.app.state.app.cfg
    mode = cfg.auth.mode
    if mode == "none":
        return LOCAL_USER
    if mode == "header":
        email = request.headers.get(cfg.auth.header_name, "").strip().lower()
        if not email:
            return None
        return cfg.auth.user(email) or UserConfig(email=email, role="viewer")
    session_email = request.session.get("user")
    return cfg.auth.user(str(session_email)) if session_email else None


def require_user(request: Request) -> UserConfig:
    user = current_user(request)
    if user is None:
        below = request.scope.get("root_path", "")
        target = quote(request.url.path.removeprefix(below) or "/")
        raise HTTPException(status_code=303, headers={"Location": f"{below}/login?next={target}"})
    return user


def require_role(request: Request, *roles: str) -> UserConfig:
    user = require_user(request)
    if user.role not in roles:
        raise HTTPException(status_code=403, detail="your role does not allow this action")
    return user


def csrf_token(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        request.session["csrf"] = token
    return str(token)


def check_csrf(request: Request, submitted: str | None) -> None:
    expected = request.session.get("csrf")
    if not expected or not submitted or not hmac.compare_digest(str(expected), submitted):
        raise HTTPException(status_code=400, detail="this page was open too long; reload it and try again")
