"""Re-encrypt every stored secret with the current primary encryption key.

Key rotation:
  1. Put the NEW key first in APP_ENCRYPTION_KEYS, keep the old ones after it.
  2. Restart the app, then run (from the project root, PowerShell):
         $env:PYTHONPATH = "src"; .venv\\Scripts\\python -m auth.rekey
  3. When it reports 0 failures, remove the old keys and restart.

Prints counts only, never secrets. Also deletes used or expired OAuth states.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field

from sqlalchemy import delete, select

from storage.db import Database
from storage.orm import AccountCredential, Connection, OAuthState, UserSourceRow, utcnow

from .crypto import SecretBox, SecretError

BATCH = 200


@dataclass
class RekeyReport:
    rotated: dict[str, int] = field(default_factory=dict)
    failed: dict[str, int] = field(default_factory=dict)
    oauth_states_removed: int = 0

    @property
    def ok(self) -> bool:
        return not any(self.failed.values())


def rekey(db: Database, box: SecretBox) -> RekeyReport:
    report = RekeyReport()
    for name, model, column in (
        ("connections", Connection, "token_enc"),
        ("account_credentials", AccountCredential, "values_enc"),
        ("user_sources", UserSourceRow, "secret_enc"),
    ):
        rotated = failed = 0
        last_id = ""
        while True:
            with db.session() as s:
                rows = s.scalars(
                    select(model).where(model.id > last_id, getattr(model, column).is_not(None)).order_by(model.id).limit(BATCH)
                ).all()
                if not rows:
                    break
                for row in rows:
                    try:
                        setattr(row, column, box.rotate(getattr(row, column)))
                        rotated += 1
                    except SecretError:
                        failed += 1  # no configured key opens it: left untouched
                last_id = rows[-1].id
        report.rotated[name], report.failed[name] = rotated, failed
    with db.session() as s:
        now = utcnow()
        result = s.execute(delete(OAuthState).where((OAuthState.used_at.is_not(None)) | (OAuthState.expires_at < now)))
        report.oauth_states_removed = result.rowcount or 0
    return report


def main() -> int:
    from webapi.config import ROOT, Settings, load_env_file

    load_env_file(ROOT / ".env")
    settings = Settings()
    settings.validate()
    report = rekey(Database(settings.database_url), SecretBox.from_settings(settings))
    for name, count in report.rotated.items():
        print(f"{name}: przeszyfrowano {count}, nieudane {report.failed[name]}")
    print(f"oauth_states: usunięto {report.oauth_states_removed}")
    if not report.ok:
        print("Część sekretów nie dała się odszyfrować żadnym kluczem: nie usuwaj starych kluczy.", file=sys.stderr)
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
