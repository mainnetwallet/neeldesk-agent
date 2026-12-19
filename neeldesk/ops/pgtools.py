"""Find PostgreSQL client tools (pg_dump, pg_restore, psql). Standard library only (setup uses it before dependencies exist).

The Windows installer does not put PostgreSQL on PATH, and Debian keeps the server tools under /usr/lib/postgresql,
so PATH is tried first and the usual install folders after.
"""
from __future__ import annotations

import glob
import os
import shutil


def _version_key(path: str) -> int:
    for part in reversed(path.replace("\\", "/").split("/")):
        if part.isdigit():
            return int(part)
    return 0


def find_pg_tool(name: str) -> str | None:
    found = shutil.which(name) or shutil.which(name + ".exe")
    if found:
        return found
    patterns = [
        r"C:\Program Files\PostgreSQL\*\bin",
        r"C:\Program Files (x86)\PostgreSQL\*\bin",
        "/usr/lib/postgresql/*/bin",
        "/usr/pgsql-*/bin",
        "/opt/homebrew/opt/postgresql@*/bin",
        "/usr/local/opt/postgresql@*/bin",
        "/Applications/Postgres.app/Contents/Versions/*/bin",
    ]
    for pattern in patterns:
        for folder in sorted(glob.glob(pattern), key=_version_key, reverse=True):  # newest version first
            for exe in (name, name + ".exe"):
                candidate = os.path.join(folder, exe)
                if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                    return candidate
    return None
