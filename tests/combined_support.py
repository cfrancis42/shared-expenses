"""Switch disposable regression databases to a real upstream safeupdate library."""
import os
from pathlib import Path

SCOPE_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "supabase/migrations/20261211133725_v11_scope_state_updates.sql"
)
CONTAINER_LIBRARY = "/tmp/v11-safeupdate.so"


def safeupdate_library():
    path = os.environ.get("V11_SAFEUPDATE_LIBRARY")
    return Path(path).resolve(strict=True) if path else None


def enable_container_safeupdate(write_library, sql, role):
    library = safeupdate_library()
    if library is None:
        return False
    write_library(library.read_bytes())
    sql(f"ALTER ROLE {role} SET session_preload_libraries = '{CONTAINER_LIBRARY}'")
    return True
