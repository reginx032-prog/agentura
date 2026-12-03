"""FastAPI dependencies: services, client info, authentication, CSRF."""

from __future__ import annotations

import hmac
from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request

from auth import PublicUser

from .services import Services

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def get_services(request: Request) -> Services:
    return request.app.state.services


def client_ip(request: Request) -> str | None:
    """The peer address. Behind a proxy, uvicorn sets it from X-Forwarded-For
    only for proxies in FORWARDED_ALLOW_IPS; the app never trusts that header."""
    return request.client.host[:64] if request.client else None


def user_agent(request: Request) -> str | None:
    return (request.headers.get("user-agent") or "")[:255] or None


@dataclass
class AuthContext:
    user: PublicUser
    session_id: str
    csrf_token: str


def current_auth(request: Request, services: Services = Depends(get_services)) -> AuthContext:
    token = request.cookies.get(services.settings.session_cookie_name)
    resolved = services.sessions.resolve(token)
    if resolved is None:
        raise HTTPException(401, "Zaloguj się.")
    user, session = resolved
    ctx = AuthContext(user=PublicUser.of(user), session_id=session.id, csrf_token=session.csrf_token)
    request.state.auth = ctx
    return ctx


def require_csrf(request: Request, auth: AuthContext = Depends(current_auth)) -> AuthContext:
    """State-changing requests must echo the session's CSRF token in X-CSRF-Token."""
    if request.method not in SAFE_METHODS:
        sent = request.headers.get("x-csrf-token", "")
        if not sent or not hmac.compare_digest(sent.encode(), auth.csrf_token.encode()):
            raise HTTPException(403, "Brak lub niepoprawny token CSRF. Odśwież stronę.")
    return auth


def current_user(auth: AuthContext = Depends(current_auth)) -> PublicUser:
    return auth.user
