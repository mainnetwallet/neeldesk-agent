"""Process lifecycle: logging, the single-instance lock, the API server, graceful stop."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import logging.handlers
import os
import secrets
import signal
import sys
from pathlib import Path

import uvicorn
from filelock import FileLock, Timeout

from .api.security import Auth
from .api.server import create_api
from .app import App
from .config import Settings
from .store import PgStore
from .util import Redactor

log = logging.getLogger("neeldesk")
EXIT_OK, EXIT_REFUSED, EXIT_CONFIG = 0, 3, 4
LOOPBACK = ("127.0.0.1", "localhost", "::1")


def setup_logging(s: Settings, console: bool = True) -> None:
    """One writer, one rotating file; secrets are scrubbed from every record."""
    s.log_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(s.log_level.upper())
    for handler in list(root.handlers):
        root.removeHandler(handler)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    redact = Redactor(s.secrets())
    handlers: list[logging.Handler] = [logging.handlers.RotatingFileHandler(
        s.log_dir / "neeldesk.log", maxBytes=10_000_000, backupCount=10, encoding="utf-8")]
    if console:
        handlers.append(logging.StreamHandler(sys.stderr))
    for handler in handlers:
        handler.setFormatter(fmt)
        handler.addFilter(redact)
        root.addHandler(handler)
    for noisy in ("httpx", "httpcore", "websockets", "uvicorn.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


class QuietServer(uvicorn.Server):
    """We handle SIGINT/SIGTERM ourselves so the engines stop in order."""

    def install_signal_handlers(self) -> None:  # older uvicorn
        pass

    @contextlib.contextmanager
    def capture_signals(self):  # newer uvicorn
        yield


def control_path(s: Settings) -> Path:
    return s.run_dir / "control.json"


def read_control(s: Settings) -> dict | None:
    try:
        return json.loads(control_path(s).read_text())
    except (OSError, ValueError):
        return None


def _restrict(path: Path) -> None:
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)


async def serve(s: Settings, *, store=None, streams: bool = True, transport=None, llm_transport=None,
                install_signals: bool = True, on_ready=None) -> int:
    """Run until stopped. Returns a process exit code."""
    s.run_dir.mkdir(parents=True, exist_ok=True)
    if s.dashboard_host not in LOOPBACK and not s.dashboard_password_hash:
        log.critical("DASHBOARD_HOST is not loopback and no dashboard password is set: refusing to start")
        return EXIT_CONFIG
    if not (store or s.database_url):
        log.critical("DATABASE_URL is not set: run `neeldesk setup`")
        return EXIT_CONFIG
    lock = FileLock(str(s.run_dir / "neeldesk.lock"))
    try:
        lock.acquire(timeout=0)
    except Timeout:
        log.critical("NEELDESK is already running on this machine (lock file %s)", lock.lock_file)
        return EXIT_REFUSED
    own_store = store is None
    stop = asyncio.Event()
    app = None
    server_task = server = None
    try:
        if own_store:
            store = PgStore(s.database_url)
            await store.open()
            await store.migrate()
            if not await store.acquire_instance_lock():
                log.critical("another NEELDESK is using this database (advisory lock held): refusing to start")
                return EXIT_REFUSED
        app = App(s, store, streams=streams, transport=transport, llm_transport=llm_transport)
        token = secrets.token_urlsafe(24)
        auth = Auth(s.dashboard_user, s.dashboard_password_hash, s.session_hours)
        api = create_api(app, auth, stop, token)
        config = uvicorn.Config(api, host=s.dashboard_host, port=s.dashboard_port, log_level="warning",
                                access_log=False, lifespan="off")
        server = QuietServer(config)
        server_task = asyncio.create_task(server.serve())
        await asyncio.sleep(0.3)
        if server_task.done():
            log.critical("the dashboard could not start (is port %s in use?)", s.dashboard_port)
            return EXIT_CONFIG
        await app.start()
        control_path(s).write_text(json.dumps({"pid": os.getpid(), "host": s.dashboard_host,
                                               "port": s.dashboard_port, "token": token}))
        _restrict(control_path(s))
        if not auth.configured:
            log.warning("no dashboard password is set: the dashboard cannot be logged into (run `neeldesk setup`)")
        if on_ready:
            await on_ready(app, auth)
        log.info("NEELDESK is up: http://%s:%s", s.dashboard_host, s.dashboard_port)
        if install_signals:
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    loop.add_signal_handler(sig, stop.set)
                except NotImplementedError:  # Windows event loops
                    signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
        await asyncio.wait({asyncio.create_task(stop.wait()), server_task}, return_when=asyncio.FIRST_COMPLETED)
        log.info("stopping")
        return EXIT_OK
    finally:
        if app:
            with contextlib.suppress(Exception):
                await app.stop()
        if server_task and server:
            server.should_exit = True
            with contextlib.suppress(Exception):
                await asyncio.wait_for(server_task, 10)
        if own_store and store:
            with contextlib.suppress(Exception):
                await store.close()
        with contextlib.suppress(OSError):
            control_path(s).unlink()
        lock.release()
