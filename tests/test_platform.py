"""Process lifecycle, the database, backups, setup and the wrappers."""
import asyncio
import os
import re
import shutil
import socket
import subprocess
import sys
import textwrap
from pathlib import Path

import httpx
import pytest

from fakes import SYM, FakeBinance, make_market, settings
from neeldesk.ops import setup as setup_mod
from neeldesk.ops.supervisor import BACKOFF_MAX, next_backoff, supervise
from neeldesk.runtime import EXIT_CONFIG, EXIT_OK, EXIT_REFUSED, control_path, read_control, serve
from neeldesk.store import Conflict, MemoryStore, PgStore

ROOT = Path(__file__).resolve().parent.parent
PG = os.environ.get("TEST_DATABASE_URL", "")
needs_pg = pytest.mark.skipif(not PG, reason="TEST_DATABASE_URL is not set")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def run_settings(tmp_path, **kw):
    return settings(run_dir=tmp_path / "run dir", log_dir=tmp_path / "log dir", dashboard_port=free_port(),
                    openai_api_key="", **kw)


async def started(s, **kw):
    fake = FakeBinance(make_market(SYM, "BTCUSDT", "ETHUSDT"))
    task = asyncio.create_task(serve(s, store=kw.pop("store", MemoryStore()), streams=False,
                                     transport=fake.transport(), install_signals=False))
    for _ in range(100):
        if read_control(s):
            return task
        if task.done():
            return task
        await asyncio.sleep(0.1)
    raise AssertionError("did not start")


async def test_second_start_is_refused_and_stop_is_clean(tmp_path):
    s = run_settings(tmp_path)
    task = await started(s)
    info = read_control(s)
    async with httpx.AsyncClient() as client:
        health = (await client.get(f"http://127.0.0.1:{s.dashboard_port}/api/health")).json()
        assert health["ok"] and health["reconciled"] == {"PAPER": True, "LIVE": True}
        second = run_settings(tmp_path)
        second.run_dir = s.run_dir
        assert await serve(second, store=MemoryStore(), streams=False, install_signals=False) == EXIT_REFUSED
        url = f"http://127.0.0.1:{s.dashboard_port}/_control/stop"
        assert (await client.post(url, headers={"X-Control-Token": "wrong"})).status_code == 403
        assert (await client.post(url)).status_code == 403
        assert (await client.post(url, headers={"X-Control-Token": info["token"]})).status_code == 200
    assert await asyncio.wait_for(task, 30) == EXIT_OK
    assert not control_path(s).exists()
    # the lock is released: it can start again
    again = await started(s)
    async with httpx.AsyncClient() as client:
        await client.post(f"http://127.0.0.1:{s.dashboard_port}/_control/stop",
                          headers={"X-Control-Token": read_control(s)["token"]})
    assert await asyncio.wait_for(again, 30) == EXIT_OK


async def test_refuses_a_public_dashboard_without_a_password(tmp_path):
    s = run_settings(tmp_path, dashboard_host="0.0.0.0")
    assert await serve(s, store=MemoryStore(), streams=False, install_signals=False) == EXIT_CONFIG


async def test_the_dashboard_binds_to_loopback_by_default():
    assert settings().dashboard_host == "127.0.0.1"


def test_backoff_doubles_to_a_cap_and_resets_after_a_healthy_run():
    delay, seen = 1.0, []
    for _ in range(12):
        delay = next_backoff(delay, 1)
        seen.append(delay)
    assert seen[:4] == [2, 4, 8, 16] and max(seen) == BACKOFF_MAX
    assert next_backoff(200, 700) == 2


def test_crash_loop_backs_off_alerts_and_stops_on_a_clean_exit(tmp_path, monkeypatch):
    counter = tmp_path / "count with space.txt"
    script = tmp_path / "crashy.py"
    script.write_text(textwrap.dedent(f"""
        import pathlib, sys
        p = pathlib.Path({str(counter)!r})
        n = int(p.read_text()) + 1 if p.exists() else 1
        p.write_text(str(n))
        sys.exit(1 if n < 5 else 0)
    """))
    delays, alerts = [], []
    monkeypatch.setattr("neeldesk.ops.supervisor.alert", lambda s, text: alerts.append(text))
    code = supervise(settings(), command=[sys.executable, str(script)], sleep=delays.append)
    assert code == 0 and delays == [2, 4, 8, 16] and len(alerts) == 1 and "crash-looping" in alerts[0]


def test_supervisor_does_not_restart_a_refused_or_misconfigured_start(tmp_path):
    for exit_code in (EXIT_REFUSED, EXIT_CONFIG):
        delays = []
        assert supervise(settings(), command=[sys.executable, "-c", f"raise SystemExit({exit_code})"],
                         sleep=delays.append) == exit_code and not delays


# ---- PostgreSQL ----------------------------------------------------------------------------------
@pytest.fixture
async def pg():
    store = PgStore(PG)
    await store.open()
    await store.migrate()
    await store.pool.execute("truncate docs")
    yield store
    await store.close()


@needs_pg
async def test_pgstore_behaves_like_the_memory_store(pg):
    mem = MemoryStore()
    for store in (pg, mem):
        for i in range(5):
            await store.put("events", f"e{i}", {"n": i, "kind": "A" if i % 2 else "B"}, ts=1000 + i)
        await store.put("events", "e0", {"n": 99, "kind": "B"})  # ts 0 keeps the original time
    for args in (dict(), dict(where={"kind": "A"}), dict(since=1003), dict(limit=2, newest_first=False)):
        assert await pg.find("events", **args) == await mem.find("events", **args), args
    assert await pg.get("events", "e0") == {"n": 99, "kind": "B"} and await pg.get("events", "nope") is None
    await pg.delete("events", "e0")
    assert await pg.get("events", "e0") is None


@needs_pg
async def test_pgstore_allows_one_active_trade_per_book_and_symbol(pg):
    await pg.put("trades", "PAPER:a", {"book": "PAPER", "symbol": "X", "active": True})
    with pytest.raises(Conflict):
        await pg.put("trades", "PAPER:b", {"book": "PAPER", "symbol": "X", "active": True})
    await pg.put("trades", "LIVE:a", {"book": "LIVE", "symbol": "X", "active": True})
    await pg.put("trades", "PAPER:a", {"book": "PAPER", "symbol": "X", "active": False})
    await pg.put("trades", "PAPER:b", {"book": "PAPER", "symbol": "X", "active": True})


@needs_pg
async def test_only_one_process_can_hold_the_instance_lock(pg):
    other = PgStore(PG)
    await other.open()
    try:
        assert await pg.acquire_instance_lock() is True
        assert await other.acquire_instance_lock() is False
    finally:
        await other.close()


@needs_pg
async def test_backup_restore_round_trip_with_consistency_check(pg, tmp_path):
    from neeldesk.ops.backup import BackupError, make_backup, restore_backup

    for i in range(20):
        await pg.put("events", f"e{i}", {"n": i}, ts=100 + i)
    await pg.put("trades", "PAPER:a", {"book": "PAPER", "symbol": "X", "active": True})
    s = settings(database_url=PG, backup_passphrase="a long passphrase", backup_keep=2)
    path = await asyncio.to_thread(make_backup, s, tmp_path / "bk dir")
    assert path.read_bytes()[:5] == b"NDBK1" and b"events" not in path.read_bytes()  # encrypted
    target = PG.rsplit("/", 1)[0] + "/neeldesk_restore_test"
    subprocess.run(["psql", PG, "-c", "drop database if exists neeldesk_restore_test"], capture_output=True)
    subprocess.run(["psql", PG, "-c", "create database neeldesk_restore_test"], capture_output=True, check=True)
    try:
        result = await asyncio.to_thread(restore_backup, s, path, target)
        assert result["collections"] == {"events": 20, "trades": 1} and result["duplicate_active_trades"] == 0
        with pytest.raises(BackupError):
            await asyncio.to_thread(restore_backup, settings(database_url=PG, backup_passphrase="wrong"), path, target)
        corrupted = tmp_path / "bk dir" / "neeldesk-corrupt.ndbk"
        data = bytearray(path.read_bytes())
        data[100] ^= 0xFF
        corrupted.write_bytes(bytes(data))
        with pytest.raises(BackupError):
            await asyncio.to_thread(restore_backup, s, corrupted, target)
        for _ in range(3):
            await asyncio.to_thread(make_backup, s, tmp_path / "bk dir")
        assert len(list((tmp_path / "bk dir").glob("neeldesk-2*.ndbk"))) == 2  # retention
    finally:
        subprocess.run(["psql", PG, "-c", "drop database if exists neeldesk_restore_test"], capture_output=True)


def test_a_backup_is_refused_if_a_secret_is_in_the_dump(tmp_path, monkeypatch):
    from neeldesk.ops import backup

    s = settings(database_url="postgresql://u:p@localhost/x", backup_passphrase="phrase", binance_api_secret="SECRETSECRET1")
    monkeypatch.setattr(backup, "_tool", lambda name: sys.executable)
    real_run = subprocess.run

    def fake_run(cmd, **kw):
        if cmd[0] == sys.executable and "-f" in cmd:
            Path(cmd[cmd.index("-f") + 1]).write_bytes(b"...SECRETSECRET1...")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return real_run(cmd, **kw)

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(backup.BackupError, match="secret"):
        backup.make_backup(s, tmp_path)


# ---- setup, wrappers, paths ----------------------------------------------------------------------
@needs_pg
def test_setup_configure_twice_changes_nothing(tmp_path, monkeypatch):
    env = tmp_path / "with space" / ".env"
    env.parent.mkdir()
    shutil.copyfile(ROOT / ".env.example", env)
    setup_mod.set_env("DATABASE_URL", PG, env)
    monkeypatch.setattr(setup_mod, "ENV_FILE", env)
    monkeypatch.setenv("NEELDESK_ENV_FILE", str(env))
    monkeypatch.setenv("NEELDESK_SETUP_PASSWORD", "a perfectly long password")
    assert setup_mod.step_configure() is True
    first = env.read_text()
    assert "DASHBOARD_PASSWORD_HASH='$argon2" in first and re.search(r"SESSION_SECRET=\S{40,}", first)
    assert setup_mod.step_configure() is True
    assert env.read_text() == first  # nothing changed the second time
    if os.name != "nt":
        assert oct(env.stat().st_mode & 0o777) == "0o600"
    from neeldesk.api.security import verify_password
    from neeldesk.config import load_settings

    assert verify_password(load_settings(env).dashboard_password_hash, "a perfectly long password")


def test_set_env_keeps_comments_and_other_lines(tmp_path):
    f = tmp_path / ".env"
    f.write_text("# comment\nA=1\nB=2\n")
    setup_mod.set_env("B", "3", f)
    setup_mod.set_env("C", "4", f)
    assert f.read_text() == "# comment\nA=1\nB=3\nC=4\n"


def test_install_commands_are_exact_for_each_platform(monkeypatch):
    monkeypatch.setattr("platform.system", lambda: "Windows")
    assert setup_mod.install_commands(["python", "postgres", "node"]) == [
        "winget install -e --id Python.Python.3.12", "winget install -e --id PostgreSQL.PostgreSQL.16",
        "winget install -e --id OpenJS.NodeJS.LTS"]
    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/apt-get" if name == "apt-get" else None)
    assert "apt-get install -y python3.12" in setup_mod.install_commands(["python"])[0]


def test_nothing_is_installed_without_the_install_flag(monkeypatch, capsys):
    monkeypatch.setattr(setup_mod, "check", lambda db="": {
        "python": {"ok": False, "required": True, "detail": "x"}, "postgres": {"ok": True, "required": True, "detail": "x",
                                                                                "server": True},
        "node": {"ok": True, "required": False, "detail": "x"}})
    called = []
    monkeypatch.setattr(subprocess, "call", lambda *a, **k: called.append(a) or 0)
    assert setup_mod.step_check(install=False, yes=False) is False and not called
    out = capsys.readouterr().out
    assert "Install the missing software with" in out and "--install" in out


def test_powershell_wrapper_avoids_powershell7_only_syntax():
    text = (ROOT / "neeldesk.ps1").read_text()
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    for forbidden in ("&&", "||", "??", "?.", "?["):
        assert forbidden not in code, forbidden
    assert not re.search(r"\$\w+\s*\?\s*[^=]+:", code)  # no ternary
    assert "-ExecutionPolicy Bypass" in text and b"\r\n" in (ROOT / "neeldesk.ps1").read_bytes()


@pytest.mark.skipif(os.name == "nt", reason="shell wrapper")
def test_shell_wrapper_runs_from_a_path_with_spaces(tmp_path):
    copy = tmp_path / "My Desk (copy)"
    shutil.copytree(ROOT, copy, ignore=shutil.ignore_patterns(".venv", "node_modules", ".git", "__pycache__", "web",
                                                             "backups", "logs", "run", "data", ".env"))
    (copy / ".venv").symlink_to(ROOT / ".venv")
    out = subprocess.run([str(copy / "neeldesk.sh"), "status"], capture_output=True, text=True, cwd=tmp_path,
                         env={k: v for k, v in os.environ.items() if k != "NEELDESK_ENV_FILE"})
    assert out.returncode == 1 and "not running" in out.stdout, (out.stdout, out.stderr)


def test_service_templates_render_without_leftover_fields():
    from neeldesk.ops import service

    unit, task = service.render_unit(), service.render_task()
    assert not re.search(r"@(USER|ROOT|PYTHON|USERID)@", unit + task)
    assert "RestartPreventExitStatus=3 4" in unit and "-m neeldesk start" in unit
    assert "<RestartOnFailure>" in task and "BootTrigger" in task


def test_pg_tools_are_found_outside_path(tmp_path, monkeypatch):
    from neeldesk.ops import pgtools

    for v in ("14", "16"):
        d = tmp_path / "postgresql" / v / "bin"
        d.mkdir(parents=True)
        for exe in ("pg_dump", "pg_dump.exe"):
            f = d / exe
            f.write_text("#!/bin/sh\n")
            f.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setattr(pgtools.glob, "glob", lambda pattern: [str(tmp_path / "postgresql" / v / "bin") for v in ("14", "16")]
                        if pattern == "/usr/lib/postgresql/*/bin" else [])
    found = pgtools.find_pg_tool("pg_dump")
    assert found and "/16/" in found.replace("\\", "/")  # the newest version wins
    assert pgtools.find_pg_tool("definitely_not_a_tool") is None


def test_pg_client_version_is_read_from_real_version_strings(monkeypatch):
    from neeldesk.ops import setup

    for text, want in [("pg_dump (PostgreSQL) 16.15 (Ubuntu 16.15-0ubuntu0.24.04.1)", 16),
                       ("pg_dump (PostgreSQL) 17.2", 17), ("pg_dump (PostgreSQL) 15.10 (Debian 15.10-0+deb12u1)", 15)]:
        monkeypatch.setattr(setup, "_run", lambda cmd, t=text: t)
        monkeypatch.setattr("neeldesk.ops.pgtools.find_pg_tool", lambda name: "/x/pg_dump")
        assert setup.pg_client_version() == want
