"""Authentication seam.

Every endpoint depends on `current_user`. Today it returns an anonymous
user; when login arrives (JWT, OAuth, sessions...) only this function
changes, and plans/limits for payments can hang off `User.plan`.
"""

from __future__ import annotations

from pydantic import BaseModel


class User(BaseModel):
    id: str
    email: str | None = None
    plan: str = "free"


ANONYMOUS = User(id="anonymous")


def current_user() -> User:
    return ANONYMOUS
