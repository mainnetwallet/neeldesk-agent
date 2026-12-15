"""The `neeldesk` command. Top-level imports are standard library only so `setup` can run first."""
from __future__ import annotations

import argparse
import getpass
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VENV_PY = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
NEEDS_VENV = {"start", "run", "stop", "restart", "status", "preflight", "migrate", "backup", "restore",
              "install-service", "kill", "test", "set-password", "hash-password"}


def _in_venv() -> bool:
    return Path(sys.prefix).resolve() == (ROOT / ".venv").resolve()


def _reexec_in_venv(argv: list[str]) -> int | None:
    if VENV_PY.exists() and not _in_venv():
        return subprocess.call([str(VENV_PY), "-m", "neeldesk", *argv], cwd=ROOT)
    return None


def _settings():
    from .config import load_settings

    return load_settings()


def _control(s, path: str, timeout: float = 10) -> dict | None:
    from .runtime import read_control

    info = read_control(s)
    if not info:
        return None
    req = urllib.request.Request(f"http://{info['host'] if info['host'] != '0.0.0.0' else '127.0.0.1'}:{info['port']}{path}",
                                 method="POST", headers={"X-Control-Token": info["token"]}, data=b"")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except (urllib.error.URLError, OSError, ValueError):
        return None


def _health(s) -> dict | None:
    from .runtime import read_control

    info = read_control(s)
    host = "127.0.0.1" if not info or info["host"] in ("0.0.0.0", "::") else info["host"]
    port = info["port"] if info else s.dashboard_port
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/api/health", timeout=5) as r:
            return json.loads(r.read())
    except (urllib.error.URLError, OSError, ValueError):
        return None


def _pid_alive(pid: int) -> bool:
    try:
        if os.name == "nt":
            out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}"], capture_output=True, text=True).stdout
            return str(pid) in out
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


# ---- commands --------------------------------------------------------------------------------------
def cmd_run(args) -> int:
    import asyncio

    from .runtime import serve, setup_logging

    s = _settings()
    setup_logging(s)
    if os.name == "nt":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    else:
        try:
            import uvloop

            uvloop.install()
        except ImportError:
            pass
    return asyncio.run(serve(s))


def cmd_start(args) -> int:
    from .ops.supervisor import supervise
    from .runtime import read_control, setup_logging

    s = _settings()
    info = read_control(s)
    if info and _pid_alive(info["pid"]):
        print(f"NEELDESK is already running (pid {info['pid']}).")
        return 3
    if args.background:
        s.log_dir.mkdir(parents=True, exist_ok=True)
        out = open(s.log_dir / "supervisor.out", "ab")
        kwargs = {"creationflags": 0x00000008 | 0x00000200} if os.name == "nt" else {"start_new_session": True}
        proc = subprocess.Popen([sys.executable, "-m", "neeldesk", "start"], cwd=ROOT, stdout=out, stderr=out,
                                stdin=subprocess.DEVNULL, **kwargs)
        for _ in range(30):
            time.sleep(1)
            if _health(s):
                print(f"NEELDESK started (pid {proc.pid}). Dashboard: http://{s.dashboard_host}:{s.dashboard_port}")
                return 0
            if proc.poll() is not None:
                print(f"NEELDESK exited with code {proc.returncode}; see logs/neeldesk.log")
                return proc.returncode or 1
        print("NEELDESK is still starting; check `neeldesk status`.")
        return 0
    setup_logging(s, console=False)
    return supervise(s)


def cmd_stop(args) -> int:
    from .runtime import read_control

    s = _settings()
    info = read_control(s)
    if not info:
        print("NEELDESK is not running.")
        return 0
    if _control(s, "/_control/stop") is None:
        if args.force and _pid_alive(info["pid"]):
            _terminate(info["pid"])
        else:
            print("The running instance did not answer. Use `neeldesk stop --force` to end the process.")
            return 1
    for _ in range(90):
        if not read_control(s) and not _pid_alive(info["pid"]):
            print("NEELDESK stopped. Exchange stop orders stay in place.")
            return 0
        time.sleep(1)
    print("NEELDESK did not stop within 90 seconds.")
    return 1


def _terminate(pid: int) -> None:
    if os.name == "nt":
        subprocess.call(["taskkill", "/PID", str(pid), "/T", "/F"])
    else:
        import signal

        os.kill(pid, signal.SIGTERM)


def cmd_restart(args) -> int:
    code = cmd_stop(args)
    if code:
        return code
    args.background = True
    return cmd_start(args)


def cmd_status(args) -> int:
    s = _settings()
    h = _health(s)
    if not h:
        print("NEELDESK is not running.")
        return 1
    print(json.dumps(h, indent=1))
    return 0 if h.get("ok") else 1


def cmd_preflight(args) -> int:
    import asyncio

    from .ops.preflight import run_preflight
    from .runtime import setup_logging
    from .store import PgStore

    s = _settings()
    setup_logging(s, console=False)

    async def go() -> int:
        store = PgStore(s.database_url)
        await store.open()
        try:
            await store.migrate()
            report = await run_preflight(s, store)
        finally:
            await store.close()
        return 0 if report["passed"] else 1

    return asyncio.run(go())


def cmd_migrate(args) -> int:
    import asyncio

    from .store import PgStore

    s = _settings()

    async def go():
        store = PgStore(s.database_url)
        await store.open()
        try:
            return await store.migrate()
        finally:
            await store.close()

    applied = asyncio.run(go())
    print(f"applied: {', '.join(applied)}" if applied else "database is up to date")
    return 0


def cmd_backup(args) -> int:
    from .ops.backup import BackupError, make_backup

    try:
        path = make_backup(_settings(), Path(args.dir) if args.dir else None)
    except BackupError as exc:
        print(f"backup failed: {exc}")
        return 1
    print(f"backup written: {path}")
    return 0


def cmd_restore(args) -> int:
    from .ops.backup import BackupError, restore_backup

    s = _settings()
    target = args.into or s.database_url
    if target == s.database_url and not args.yes:
        print("This overwrites the configured database. Stop NEELDESK first, then add --yes to confirm, "
              "or restore elsewhere with --into URL.")
        return 2
    if target == s.database_url and _health(s):
        print("NEELDESK is running: stop it before restoring into its database.")
        return 2
    try:
        result = restore_backup(s, Path(args.file), target)
    except BackupError as exc:
        print(f"restore failed: {exc}")
        return 1
    print("restored and verified:", json.dumps(result["collections"]))
    return 0


def cmd_install_service(args) -> int:
    from .ops.service import install

    return install(print_only=args.print_only, uninstall=args.uninstall, user_unit=args.user)


def cmd_kill(args) -> int:
    """Kill switch from the command line: through the running instance, or directly when it is not running."""
    import asyncio

    s = _settings()
    answer = _control(s, "/_control/kill", timeout=180)
    if answer is not None:
        print("kill switch:", answer.get("status"))
        return 0 if answer.get("status") == "FLAT_VERIFIED" else 1

    async def offline() -> str:
        from .app import App
        from .runtime import setup_logging
        from .store import PgStore

        setup_logging(s, console=False)
        store = PgStore(s.database_url)
        await store.open()
        try:
            app = App(s, store, streams=False)
            await app.build()
            await app.public.sync_time()
            if app.trading:
                app.trading.time_offset = app.public.time_offset
            status = await app.desk.kill_switch("cli")
            await app.stop()
            return status
        finally:
            await store.close()

    status = asyncio.run(offline())
    print("kill switch:", status)
    return 0 if status == "FLAT_VERIFIED" else 1


def cmd_test(args) -> int:
    return subprocess.call([sys.executable, "-m", "pytest", "-q", *args.pytest_args], cwd=ROOT)


def cmd_set_password(args) -> int:
    from .api.security import hash_password
    from .ops.setup import choose_password, set_env

    pw = choose_password()
    if not pw:
        print("No password given (set NEELDESK_SETUP_PASSWORD or run this in a terminal).")
        return 1
    if len(pw) < 12:
        print("The password must be at least 12 characters.")
        return 1
    set_env("DASHBOARD_PASSWORD_HASH", "'" + hash_password(pw) + "'")
    print("Dashboard password updated. Restart NEELDESK to apply it.")
    return 0


def cmd_hash_password(args) -> int:
    from .api.security import hash_password

    print(hash_password(getpass.getpass("Password: ")))
    return 0


def cmd_setup(args) -> int:
    from .ops.setup import run_setup

    return run_setup(args.install, args.yes, args.db_admin_url or "", args.stage)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="neeldesk", description="NEELDESK autonomous trading desk")
    sub = p.add_subparsers(dest="command", required=True)
    sp = sub.add_parser("setup", help="check, install and configure (idempotent)")
    sp.add_argument("--install", action="store_true", help="install missing system software after confirmation")
    sp.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    sp.add_argument("--db-admin-url", help="one-time PostgreSQL admin URL to create the role and database; never stored")
    sp.add_argument("--stage", default="all", choices=["all", "configure"], help=argparse.SUPPRESS)
    sp.set_defaults(fn=cmd_setup)
    sp = sub.add_parser("start", help="run with automatic restart after crashes")
    sp.add_argument("--background", action="store_true", help="detach and return")
    sp.set_defaults(fn=cmd_start)
    sub.add_parser("run", help=argparse.SUPPRESS).set_defaults(fn=cmd_run)
    sp = sub.add_parser("stop", help="stop gracefully (exchange stop orders stay in place)")
    sp.add_argument("--force", action="store_true")
    sp.set_defaults(fn=cmd_stop)
    sp = sub.add_parser("restart")
    sp.add_argument("--force", action="store_true")
    sp.set_defaults(fn=cmd_restart)
    sub.add_parser("status", help="health of the running instance").set_defaults(fn=cmd_status)
    sub.add_parser("preflight", help="read-only readiness checks; required before LIVE").set_defaults(fn=cmd_preflight)
    sub.add_parser("migrate", help="apply database migrations").set_defaults(fn=cmd_migrate)
    sp = sub.add_parser("backup", help="encrypted database backup")
    sp.add_argument("--dir")
    sp.set_defaults(fn=cmd_backup)
    sp = sub.add_parser("restore", help="restore a backup and check it")
    sp.add_argument("file")
    sp.add_argument("--into", help="database URL to restore into (default: the configured database)")
    sp.add_argument("--yes", action="store_true")
    sp.set_defaults(fn=cmd_restore)
    sp = sub.add_parser("install-service", help="install the boot service (systemd / Task Scheduler)")
    sp.add_argument("--print", dest="print_only", action="store_true", help="print the definition only")
    sp.add_argument("--uninstall", action="store_true")
    sp.add_argument("--user", action="store_true", help="Linux: a per-user service instead of a system one")
    sp.set_defaults(fn=cmd_install_service)
    sub.add_parser("kill", help="kill switch: stop entries, close everything, verify flat").set_defaults(fn=cmd_kill)
    sp = sub.add_parser("test", help="run the test suite")
    sp.add_argument("pytest_args", nargs="*")
    sp.set_defaults(fn=cmd_test)
    sub.add_parser("set-password", help="set the dashboard password").set_defaults(fn=cmd_set_password)
    sub.add_parser("hash-password", help="print an argon2 hash").set_defaults(fn=cmd_hash_password)
    return p


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    args = build_parser().parse_args(argv)
    if args.command in NEEDS_VENV or (args.command == "setup" and args.stage == "configure"):
        code = _reexec_in_venv(argv)
        if code is not None:
            return code
    return args.fn(args)
