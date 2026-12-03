"""User-defined data sources: CRUD and a one-off test fetch, scoped to the logged-in user.

Every state-changing endpoint requires the CSRF token. Another user's source is
reported as missing (404). Responses never contain a stored secret.

"own_data": true (create/PATCH, CSV and JSON API sources only, off by default)
marks a source as the user's own data; only such sources reach agents as client
data (user_data), every other one as web content.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from auth import PublicUser
from user_sources.service import (
    UserSourceCreate,
    UserSourceError,
    UserSourceService,
    UserSourceTestResult,
    UserSourceUpdate,
    UserSourceView,
)

from ..deps import AuthContext, client_ip, current_user, get_services, require_csrf, user_agent
from ..services import Services

router = APIRouter(prefix="/api/user-sources", tags=["user-sources"])


def _service(services: Services) -> UserSourceService:
    if services.user_sources is None:
        raise HTTPException(503, "Własne źródła danych są wyłączone na tym serwerze.")
    return services.user_sources


@contextmanager
def _errors() -> Iterator[None]:
    try:
        yield
    except UserSourceError as e:
        headers = {"Retry-After": str(e.retry_after)} if e.retry_after else None
        raise HTTPException(e.status, e.message, headers=headers) from None


@router.get("", response_model=list[UserSourceView])
def list_user_sources(user: PublicUser = Depends(current_user), services: Services = Depends(get_services)):
    return _service(services).list_sources(user.id)


@router.post("", response_model=UserSourceView, status_code=201)
def create_user_source(
    body: UserSourceCreate,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    services: Services = Depends(get_services),
):
    with _errors():
        return _service(services).create(auth.user.id, body, ip=client_ip(request), user_agent=user_agent(request))


@router.patch("/{item_id}", response_model=UserSourceView)
def update_user_source(
    item_id: str,
    body: UserSourceUpdate,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    services: Services = Depends(get_services),
):
    with _errors():
        return _service(services).update(
            auth.user.id, item_id, body, ip=client_ip(request), user_agent=user_agent(request)
        )


@router.delete("/{item_id}", status_code=204)
def delete_user_source(
    item_id: str,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    services: Services = Depends(get_services),
):
    with _errors():
        _service(services).delete(auth.user.id, item_id, ip=client_ip(request), user_agent=user_agent(request))
    return Response(status_code=204)


@router.post("/{item_id}/test", response_model=UserSourceTestResult)
def test_user_source(
    item_id: str,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    services: Services = Depends(get_services),
):
    """Fetch the source once (SSRF-safe, up to ~25 s) and store the outcome on it."""
    with _errors():
        return _service(services).test(auth.user.id, item_id, ip=client_ip(request), user_agent=user_agent(request))
