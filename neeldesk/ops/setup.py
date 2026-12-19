"""neeldesk setup. Idempotent, three steps: check, install, configure.

This module (and cli.py) imports only the standard library at the top so it runs before any dependency exists.
Step 3 runs inside the virtual environment, where the dependencies are available.
"""
from __future__ import annotations

import getpass
import hashlib
import os
import platform
import re
import secrets
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote, urlparse

ROOT = Path(__file__).resolve().parents[2]
VENV = ROOT / ".venv"
IS_WIN = os.name == "nt"
PY = VENV / ("Scripts/python.exe" if IS_WIN else "bin/python")
ENV_FILE = ROOT / ".env"
WEB = ROOT / "web"
MIN_PG, MIN_NODE = 15, 20


# ---- step 1: check ---------------------------------------------------------------------------------
def _run(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=30).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def find_python312() -> list[str] | None:
    if sys.version_info[:2] >= (3, 12):
        return [sys.executable]
    candidates = [["py", "-3.12"]] if IS_WIN else [["python3.12"]]
    candidates += [["python3.13"], ["python3"], ["python"]]
    for cand in candidates:
        if shutil.which(cand[0]):
            out = _run([*cand, "-c", "import sys;print(sys.version_info[:2]>=(3,12))"])
            if out == "True":
                return cand
    return None


def pg_client_version() -> int | None:
    from .pgtools import find_pg_tool

    path = find_pg_tool("pg_dump")
    if not path:
        return None
    m = re.search(r"\(PostgreSQL\)\s*(\d+)", _run([path, "--version"])) or re.search(r"\b(\d+)\.\d+", _run([path, "--version"]))
    return int(m.group(1)) if m else None


def node_version() -> int | None:
    if not shutil.which("node"):
        return None
    m = re.match(r"v(\d+)", _run(["node", "--version"]))
    return int(m.group(1)) if m else None


def db_server_reachable(url: str = "") -> bool:
    u = urlparse(url) if url else None
    host, port = (u.hostname, u.port) if u and u.hostname else ("localhost", 5432)
    try:
        with socket.create_connection((host, port or 5432), timeout=2):
            return True
    except OSError:
        return False


def install_commands(missing: list[str]) -> list[str]:
    system = platform.system()
    if system == "Windows":
        table = {"python": "winget install -e --id Python.Python.3.12",
                 "postgres": "winget install -e --id PostgreSQL.PostgreSQL.16",
                 "node": "winget install -e --id OpenJS.NodeJS.LTS"}
        return [table[m] for m in missing]
    if system == "Darwin":
        table = {"python": "brew install python@3.12", "postgres": "brew install postgresql@16 && brew services start postgresql@16",
                 "node": "brew install node@22"}
        return [table[m] for m in missing]
    if shutil.which("apt-get"):
        pkgs = {"python": "python3.12 python3.12-venv", "postgres": "postgresql postgresql-client", "node": "nodejs npm"}
        return ["sudo apt-get update && sudo apt-get install -y " + " ".join(pkgs[m] for m in missing)]
    if shutil.which("dnf"):
        pkgs = {"python": "python3.12", "postgres": "postgresql-server postgresql", "node": "nodejs npm"}
        return ["sudo dnf install -y " + " ".join(pkgs[m] for m in missing)]
    return [f"install {m} with your package manager" for m in missing]


def check(db_url: str = "") -> dict:
    web_built = (WEB / "dist" / "index.html").exists()
    py = find_python312()
    pg = pg_client_version()
    node = node_version()
    items = {
        "python": {"ok": py is not None, "required": True,
                   "detail": "found" if py else "Python 3.12 or newer was not found"},
        "postgres": {"ok": pg is not None and pg >= MIN_PG, "required": True,
                     "detail": f"client {pg}" if pg else "PostgreSQL client tools (pg_dump) were not found"},
        "node": {"ok": node is not None and node >= MIN_NODE, "required": not web_built,
                 "detail": f"v{node}" if node else ("not needed: the dashboard is already built" if web_built
                                                    else "Node.js LTS was not found (needed once, to build the dashboard)")},
    }
    items["postgres"]["server"] = db_server_reachable(db_url)
    items["_python_cmd"] = py
    return items


def step_check(install: bool, yes: bool, db_url: str = "") -> bool:
    print("Step 1/3: checking this machine")
    items = check(db_url)
    for name in ("python", "postgres", "node"):
        it = items[name]
        mark = "ok     " if it["ok"] else ("MISSING" if it["required"] else "optional")
        print(f"  [{mark}] {name}: {it['detail']}")
    if not items["postgres"].get("server"):
        print("  [warn   ] no PostgreSQL server answered on the configured address; setup can create the database "
              "once one is running")
    missing = [n for n in ("python", "postgres", "node") if not items[n]["ok"] and items[n]["required"]]
    if not missing:
        return True
    commands = install_commands(missing)
    print("\nInstall the missing software with:")
    for c in commands:
        print("  " + c)
    if not install:
        print("\nRun these yourself, or re-run `neeldesk setup --install` to have setup run them after you confirm.")
        return False
    if not yes:
        if not sys.stdin.isatty() or input("\nRun the commands above now? [y/N] ").strip().lower() != "y":
            print("Nothing was installed.")
            return False
    for c in commands:
        print("+ " + c)
        if subprocess.call(c, shell=True):
            print("That command failed; fix it and run setup again.")
            return False
    return not [n for n in ("python", "postgres", "node") if not check(db_url)[n]["ok"] and check(db_url)[n]["required"]]


# ---- step 2: install -------------------------------------------------------------------------------
def _sha(*paths: Path) -> str:
    h = hashlib.sha256()
    for p in paths:
        if p.is_dir():
            for f in sorted(x for x in p.rglob("*") if x.is_file()):
                h.update(f.relative_to(p).as_posix().encode())
                h.update(f.read_bytes())
        elif p.exists():
            h.update(p.read_bytes())
    return h.hexdigest()


def step_install() -> bool:
    print("\nStep 2/3: installing the application")
    py = find_python312()
    if not PY.exists():
        print("  creating the virtual environment (.venv)")
        if subprocess.call([*py, "-m", "venv", str(VENV)]):
            print("  could not create the virtual environment")
            if not IS_WIN:
                print("  on Ubuntu/Debian this usually means:  sudo apt install python3.12-venv")
            return False
    if subprocess.call([str(PY), "-m", "pip", "--version"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL):
        print("  the virtual environment has no pip; adding it")
        if subprocess.call([str(PY), "-m", "ensurepip", "--upgrade"]):
            print("  could not add pip to .venv; delete the .venv folder and run setup again")
            return False
    stamp = VENV / ".neeldesk-lock"
    want = _sha(ROOT / "requirements.lock")
    if stamp.exists() and stamp.read_text() == want:
        print("  Python dependencies are up to date")
    else:
        print("  installing pinned Python dependencies (hash-checked)")
        cmd = [str(PY), "-m", "pip", "install", "--disable-pip-version-check", "--require-hashes", "-r",
               str(ROOT / "requirements.lock")]
        if subprocess.call(cmd, cwd=ROOT):
            print("  dependency installation failed")
            return False
        stamp.write_text(want)
    return _build_dashboard()


def _build_dashboard() -> bool:
    if not (WEB / "package.json").exists():
        print("  dashboard sources are not present; skipping the dashboard build")
        return True
    dist = WEB / "dist"
    want = _sha(WEB / "package-lock.json", WEB / "package.json", WEB / "src", WEB / "index.html",
                WEB / "vite.config.ts", WEB / "tailwind.config.js", WEB / "tsconfig.json")
    stamp = dist / ".build-hash"
    if stamp.exists() and stamp.read_text() == want and (dist / "index.html").exists():
        print("  the dashboard is already built")
        return True
    npm = shutil.which("npm.cmd" if IS_WIN else "npm") or shutil.which("npm")
    if not npm:
        if (dist / "index.html").exists():
            print("  npm was not found; using the existing dashboard build")
            return True
        print("  npm was not found and the dashboard is not built: install Node.js LTS and run setup again")
        return False
    print("  building the dashboard (needs Node only now; the running app does not)")
    if subprocess.call([npm, "ci", "--no-audit", "--no-fund"], cwd=WEB) or subprocess.call([npm, "run", "build"], cwd=WEB):
        print("  the dashboard build failed")
        return False
    stamp.write_text(want)
    return True


# ---- step 3: configure (runs inside the venv) ------------------------------------------------------
def set_env(key: str, value: str, path: Path | None = None) -> None:
    """Replace or append one KEY=value line, keeping every other line and comment."""
    path = path or ENV_FILE
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    out, done = [], False
    for line in lines:
        if re.match(rf"\s*{re.escape(key)}\s*=", line) and not done:
            out.append(f"{key}={value}")
            done = True
        else:
            out.append(line)
    if not done:
        out.append(f"{key}={value}")
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
    restrict(tmp)
    os.replace(tmp, path)


def restrict(path: Path) -> None:
    """Owner-only access to a secrets file."""
    try:
        if IS_WIN:
            user = os.environ.get("USERNAME", "")
            subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"],
                           capture_output=True, check=False)
        else:
            os.chmod(path, 0o600)
    except OSError:
        pass


def read_env_value(key: str) -> str:
    from dotenv import dotenv_values

    return (dotenv_values(ENV_FILE).get(key) or "") if ENV_FILE.exists() else ""


def choose_password(env_name: str = "NEELDESK_SETUP_PASSWORD") -> str:
    pw = os.environ.get(env_name, "")
    if pw:
        return pw
    if not sys.stdin.isatty():
        return ""
    while True:
        a = getpass.getpass("Choose a dashboard password (at least 12 characters): ")
        if len(a) < 12:
            print("Too short.")
            continue
        if getpass.getpass("Repeat it: ") != a:
            print("They do not match.")
            continue
        return a


async def _db_works(url: str) -> bool:
    import asyncpg

    try:
        conn = await asyncpg.connect(url, timeout=5)
        await conn.close()
        return True
    except Exception:
        return False


async def _create_database(admin_url: str) -> str:
    """Create role and database with a one-time admin connection. The admin URL is never stored."""
    import asyncpg

    u = urlparse(admin_url)
    password = secrets.token_urlsafe(24)
    conn = await asyncpg.connect(admin_url, timeout=10)
    try:
        role = await conn.fetchval("select 1 from pg_roles where rolname='neeldesk'")
        verb = "alter" if role else "create"
        await conn.execute(f"{verb} role neeldesk with login password '{password}'")
        if not await conn.fetchval("select 1 from pg_database where datname='neeldesk'"):
            await conn.execute("create database neeldesk owner neeldesk")
    finally:
        await conn.close()
    host = u.hostname or "localhost"
    return f"postgresql://neeldesk:{quote(password, safe='')}@{host}:{u.port or 5432}/neeldesk"


def step_configure(admin_url: str = "") -> bool:
    import asyncio

    from .. import config as cfg

    print("\nStep 3/3: configuring")
    if not ENV_FILE.exists():
        shutil.copyfile(ROOT / ".env.example", ENV_FILE)
        print("  created .env from .env.example")
    restrict(ENV_FILE)
    if not read_env_value("SESSION_SECRET"):
        set_env("SESSION_SECRET", secrets.token_urlsafe(48))
    if not read_env_value("BACKUP_PASSPHRASE"):
        phrase = secrets.token_urlsafe(24)
        set_env("BACKUP_PASSPHRASE", phrase)
        print(f"  backup passphrase generated: {phrase}\n  Store a copy somewhere other than this machine; "
              "without it the backups cannot be read.")
    if not read_env_value("DASHBOARD_PASSWORD_HASH"):
        pw = choose_password()
        if pw:
            from ..api.security import hash_password

            set_env("DASHBOARD_PASSWORD_HASH", "'" + hash_password(pw) + "'")  # quoted: it contains $
            print("  dashboard password set")
        else:
            print("  no dashboard password yet: run `neeldesk set-password`")
    url = read_env_value("DATABASE_URL")
    if url and asyncio.run(_db_works(url)):
        print("  database connection works")
    else:
        admin = admin_url or os.environ.get("NEELDESK_DB_ADMIN_URL", "")
        if not admin and sys.stdin.isatty():
            admin = input("  PostgreSQL admin URL for one-time setup, e.g. postgresql://postgres:PASSWORD@localhost/postgres\n"
                          "  (used once, never stored; press Enter to skip): ").strip()
        if not admin:
            print("  DATABASE_URL does not work and no admin URL was given. Set DATABASE_URL in .env, or re-run with "
                  "--db-admin-url.")
            return False
        try:
            url = asyncio.run(_create_database(admin))
        except Exception as exc:
            print(f"  could not create the database: {type(exc).__name__}: {exc}")
            return False
        set_env("DATABASE_URL", url)
        print("  database and role 'neeldesk' created; DATABASE_URL written to .env")
    settings = cfg.load_settings()

    async def migrate():
        from ..store import PgStore

        store = PgStore(settings.database_url)
        await store.open()
        try:
            return await store.migrate()
        finally:
            await store.close()

    applied = asyncio.run(migrate())
    print(f"  database migrated ({len(applied)} new)" if applied else "  database is up to date")
    return True


def run_setup(install: bool = False, yes: bool = False, admin_url: str = "", stage: str = "all") -> int:
    if stage == "configure":  # inside the venv
        return 0 if step_configure(admin_url) else 1
    db = ""
    if ENV_FILE.exists():
        m = re.search(r"^DATABASE_URL=(.+)$", ENV_FILE.read_text(encoding="utf-8"), re.M)
        db = m.group(1).strip() if m else ""
    if not step_check(install, yes, db):
        return 2
    if not step_install():
        return 1
    cmd = [str(PY), "-m", "neeldesk", "setup", "--stage", "configure"]
    if admin_url:
        cmd += ["--db-admin-url", admin_url]
    code = subprocess.call(cmd, cwd=ROOT)
    if code == 0:
        print("\nSetup finished. Next:\n  neeldesk preflight     check everything (read-only)\n"
              "  neeldesk start         run NEELDESK, then open http://127.0.0.1:8420")
    return code
