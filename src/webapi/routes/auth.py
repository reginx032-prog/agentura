"""Account endpoints: register, login, logout, me, password, sessions."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from auth import LoginResult, PublicUser

from ..deps import AuthContext, client_ip, current_auth, get_services, require_csrf, user_agent
from ..services import Services

router = APIRouter(prefix="/api/auth", tags=["auth"])


class Credentials(BaseModel):
    email: str = Field(max_length=254)
    # Same cap as the password policy: longer input gets the same 422 for every e-mail
    password: str = Field(max_length=128)


class Registration(Credentials):
    display_name: str | None = Field(default=None, max_length=100)


class PasswordChange(BaseModel):
    current_password: str = Field(max_length=128)
    new_password: str = Field(max_length=128)


class AccountDeletion(BaseModel):
    password: str = Field(max_length=128)


class Me(BaseModel):
    user: PublicUser
    csrf_token: str


class SessionView(BaseModel):
    id: str
    created_at: datetime
    last_seen_at: datetime
    ip: str | None
    user_agent: str | None
    current: bool


def _set_cookie(response: Response, services: Services, token: str) -> None:
    s = services.settings
    response.set_cookie(
        key=s.session_cookie_name,
        value=token,
        max_age=s.session_absolute_days * 86400,
        path="/",
        secure=s.cookie_secure,
        httponly=True,
        samesite="lax",
    )


def _clear_cookie(response: Response, services: Services) -> None:
    s = services.settings
    response.delete_cookie(s.session_cookie_name, path="/", secure=s.cookie_secure, httponly=True, samesite="lax")


DEVICE_COOKIE_DAYS = 180


def _login_response(response: Response, services: Services, result: LoginResult) -> Me:
    _set_cookie(response, services, result.token)
    if result.device_token:
        s = services.settings
        # Marks this browser as known for this account: exempt from account-wide login throttling
        response.set_cookie(
            key=s.device_cookie_name,
            value=result.device_token,
            max_age=DEVICE_COOKIE_DAYS * 86400,
            path="/",
            secure=s.cookie_secure,
            httponly=True,
            samesite="lax",
        )
    return Me(user=result.user, csrf_token=result.csrf_token)


@router.post("/register", response_model=Me, status_code=201)
def register(body: Registration, request: Request, response: Response, services: Services = Depends(get_services)):
    if not services.settings.registration_open:
        raise HTTPException(403, "Rejestracja jest wyłączona.")
    services.housekeeping()
    result = services.users.register(body.email, body.password, body.display_name, client_ip(request), user_agent(request))
    return _login_response(response, services, result)


@router.post("/login", response_model=Me)
def login(body: Credentials, request: Request, response: Response, services: Services = Depends(get_services)):
    services.housekeeping()
    device = request.cookies.get(services.settings.device_cookie_name)
    result = services.users.login(body.email, body.password, client_ip(request), user_agent(request), device)
    return _login_response(response, services, result)


@router.delete("/account", status_code=204)
def delete_account(
    body: AccountDeletion,
    request: Request,
    response: Response,
    auth: AuthContext = Depends(require_csrf),
    services: Services = Depends(get_services),
):
    """Deletes the account and all its data; OAuth grants are revoked at the providers first."""
    services.users.delete_account(
        auth.user.id, body.password, client_ip(request), user_agent(request), before_delete=services.disconnect_all
    )
    _clear_cookie(response, services)
    response.status_code = 204
    return response


@router.post("/logout", status_code=204)
def logout(
    request: Request,
    response: Response,
    auth: AuthContext = Depends(require_csrf),
    services: Services = Depends(get_services),
):
    services.users.logout(auth.session_id, auth.user.id, client_ip(request), user_agent(request))
    _clear_cookie(response, services)
    response.status_code = 204
    return response


@router.get("/me", response_model=Me)
def me(auth: AuthContext = Depends(current_auth)):
    return Me(user=auth.user, csrf_token=auth.csrf_token)


@router.post("/password", response_model=Me)
def change_password(
    body: PasswordChange,
    request: Request,
    response: Response,
    auth: AuthContext = Depends(require_csrf),
    services: Services = Depends(get_services),
):
    result = services.users.change_password(
        auth.user.id, body.current_password, body.new_password, client_ip(request), user_agent(request)
    )
    return _login_response(response, services, result)


@router.get("/sessions", response_model=list[SessionView])
def sessions(auth: AuthContext = Depends(current_auth), services: Services = Depends(get_services)):
    return [
        SessionView(
            id=r.id,
            created_at=r.created_at,
            last_seen_at=r.last_seen_at,
            ip=r.ip,
            user_agent=r.user_agent,
            current=r.id == auth.session_id,
        )
        for r in services.sessions.list_active(auth.user.id)
    ]


@router.delete("/sessions/{session_id}", status_code=204)
def revoke_session(
    session_id: str,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    services: Services = Depends(get_services),
):
    if not services.sessions.revoke(session_id, auth.user.id):
        raise HTTPException(404, "Nie ma takiej sesji.")
    services.audit.record("session_revoked", user_id=auth.user.id, ip=client_ip(request), revoked=session_id)
    return Response(status_code=204)
