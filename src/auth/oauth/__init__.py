"""OAuth connections to the user's external accounts (Google, Meta) and account credentials.

install(app, services) plugs the module into the web app:
  * services.oauth       = OAuthService (start/callback/refresh/disconnect)
  * services.credentials = DbCredentialStore (typed credentials + OAuth-filled keys,
                           used by every agent to decide which account sources are ready)
  * the /api/connections and /api/accounts endpoints (webapi.routes.connections)
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .providers import GoogleProvider, Identity, MetaProvider, OAuthProvider, ProviderError, TokenSet, build_providers
from .service import ConnectionInfo, OAuthError, OAuthService, ProviderInfo

if TYPE_CHECKING:
    from fastapi import FastAPI

    from webapi.services import Services


def install(app: "FastAPI", services: "Services") -> None:
    from webapi.routes.connections import router  # the web layer depends on this package, not the reverse

    from ..credentials import DbCredentialStore

    services.oauth = OAuthService(services.settings, services.db, services.secrets, services.audit)
    services.credentials = DbCredentialStore(services.db, services.secrets)
    app.include_router(router)


__all__ = [
    "ConnectionInfo",
    "GoogleProvider",
    "Identity",
    "MetaProvider",
    "OAuthError",
    "OAuthProvider",
    "OAuthService",
    "ProviderError",
    "ProviderInfo",
    "TokenSet",
    "build_providers",
    "install",
]
