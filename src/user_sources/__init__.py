"""User-defined data sources (website, RSS/Atom, CSV, JSON API) fetched by our server.

* safe_http - SSRF-safe GET (URL policy, connect-time address checks, limits)
* parsers   - HTML text, feeds (defusedxml), CSV with Polish numbers, bounded JSON
* adapters  - each enabled source as a DataSource with one `<id>_fetch` tool
* service   - validation, encrypted secrets, CRUD, test fetches, the agents' resolver

install(app, services) wires it into the web app (called by webapi.app.create_app).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .service import UserSourceError, UserSourceService

if TYPE_CHECKING:
    from fastapi import FastAPI

    from webapi.services import Services


def install(app: "FastAPI", services: "Services") -> None:
    """Create the service (agents get its resolver via Services.agent_for) and mount its routes."""
    from webapi.routes.user_sources import router  # late import: the web layer depends on this package

    services.user_sources = UserSourceService(services.db, services.secrets, services.audit)
    app.include_router(router)


__all__ = ["UserSourceError", "UserSourceService", "install"]
