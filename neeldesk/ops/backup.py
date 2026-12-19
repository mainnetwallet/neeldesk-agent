"""Encrypted PostgreSQL backups with retention, and a restore that checks consistency.

The file is AES-256-GCM in 1 MiB chunks, key from scrypt over BACKUP_PASSPHRASE. It holds only database
content; secrets are never stored in the database, and the dump is scanned for configured secrets anyway.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import unquote, urlparse

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from .pgtools import find_pg_tool
from ..config import ROOT, Settings

MAGIC = b"NDBK1"
CHUNK = 1 << 20
BACKUP_DIR = ROOT / "backups"


class BackupError(Exception):
    pass


def _tool(name: str) -> str:
    path = find_pg_tool(name)
    if not path:
        raise BackupError(f"{name} was not found on PATH (install the PostgreSQL client tools)")
    return path


def _conn(dsn: str) -> tuple[list[str], dict]:
    """Connection flags without the password, which goes in the environment."""
    u = urlparse(dsn)
    args = ["-h", u.hostname or "localhost", "-p", str(u.port or 5432), "-U", unquote(u.username or ""),
            "-d", (u.path or "/").lstrip("/")]
    env = {**os.environ}
    if u.password:
        env["PGPASSWORD"] = unquote(u.password)
    return args, env


def _key(passphrase: str, salt: bytes) -> bytes:
    return Scrypt(salt=salt, length=32, n=2 ** 15, r=8, p=1).derive(passphrase.encode())


def encrypt_file(src: Path, dst: Path, passphrase: str) -> str:
    salt, base = os.urandom(16), os.urandom(12)
    aes = AESGCM(_key(passphrase, salt))
    digest = hashlib.sha256()
    with src.open("rb") as r, dst.open("wb") as w:
        head = MAGIC + salt + base
        w.write(head)
        digest.update(head)
        counter = 0
        chunk = r.read(CHUNK)
        while True:
            nxt = r.read(CHUNK)
            final = not nxt
            nonce = (int.from_bytes(base, "big") ^ counter).to_bytes(12, "big")
            blob = aes.encrypt(nonce, chunk, b"final" if final else b"more")
            w.write(struct.pack(">I", len(blob)) + blob)
            digest.update(struct.pack(">I", len(blob)) + blob)
            if final:
                break
            chunk, counter = nxt, counter + 1
    return digest.hexdigest()


def decrypt_file(src: Path, dst: Path, passphrase: str) -> None:
    with src.open("rb") as r, dst.open("wb") as w:
        head = r.read(len(MAGIC) + 28)
        if head[:5] != MAGIC:
            raise BackupError("not a NEELDESK backup file")
        salt, base = head[5:21], head[21:33]
        aes, counter = AESGCM(_key(passphrase, salt)), 0
        while True:
            raw = r.read(4)
            if not raw:
                raise BackupError("the backup is truncated")
            blob = r.read(struct.unpack(">I", raw)[0])
            nonce = (int.from_bytes(base, "big") ^ counter).to_bytes(12, "big")
            probe = r.read(1)
            final = not probe
            if probe:
                r.seek(-1, 1)
            try:
                w.write(aes.decrypt(nonce, blob, b"final" if final else b"more"))
            except Exception:
                raise BackupError("wrong passphrase or the backup is corrupted")
            if final:
                return
            counter += 1


async def table_counts(dsn: str) -> dict:
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        rows = await conn.fetch("select coll, count(*) n from docs group by coll order by coll")
        dup = await conn.fetchval(
            "select count(*) from (select data->>'book' b, data->>'symbol' s from docs where coll='trades' "
            "and (data->>'active')='true' group by 1,2 having count(*)>1) x")
        index = await conn.fetchval("select count(*) from pg_indexes where tablename='docs' and indexdef ilike '%unique%'")
        return {"collections": {r["coll"]: r["n"] for r in rows}, "duplicate_active_trades": dup,
                "unique_indexes": index}
    finally:
        await conn.close()


def make_backup(s: Settings, directory: Path | None = None) -> Path:
    if not s.backup_passphrase:
        raise BackupError("BACKUP_PASSPHRASE is not set in .env")
    if not s.database_url:
        raise BackupError("DATABASE_URL is not set")
    out_dir = directory or BACKUP_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    now = dt.datetime.now(dt.timezone.utc)
    stamp = now.strftime("%Y%m%d-%H%M%S") + f"-{now.microsecond // 1000:03d}"
    target = out_dir / f"neeldesk-{stamp}.ndbk"
    args, env = _conn(s.database_url)
    with tempfile.TemporaryDirectory(prefix="neeldesk-bk-") as tmp:
        plain = Path(tmp) / "dump"
        result = subprocess.run([_tool("pg_dump"), "--format=custom", "--no-owner", "--no-acl", "-f", str(plain), *args],
                                env=env, capture_output=True, text=True)
        if result.returncode:
            raise BackupError("pg_dump failed: " + result.stderr.strip()[:400])
        content = plain.read_bytes()
        for secret in s.secrets():
            if secret.encode() in content:
                plain.unlink()
                raise BackupError("a configured secret appears in the database dump; backup aborted")
        counts = asyncio.run(table_counts(s.database_url))
        sha = encrypt_file(plain, target, s.backup_passphrase)
    manifest = {"file": target.name, "created": stamp, "sha256": sha, "size": target.stat().st_size, **counts}
    target.with_suffix(".json").write_text(json.dumps(manifest, indent=1))
    prune(out_dir, s.backup_keep)
    return target


def prune(directory: Path, keep: int) -> list[Path]:
    files = sorted(f for f in directory.glob("neeldesk-*.ndbk") if re.fullmatch(r"neeldesk-\d{8}-\d{6}-\d{3}\.ndbk", f.name))
    removed = files[:-keep] if keep > 0 else []
    for f in removed:
        f.unlink()
        f.with_suffix(".json").unlink(missing_ok=True)
    return removed


def restore_backup(s: Settings, backup: Path, target_dsn: str) -> dict:
    """Restore into target_dsn (which must be an existing, preferably empty, database) and verify it."""
    if not s.backup_passphrase:
        raise BackupError("BACKUP_PASSPHRASE is not set in .env")
    manifest_file = backup.with_suffix(".json")
    manifest = json.loads(manifest_file.read_text()) if manifest_file.exists() else None
    if manifest:
        digest = hashlib.sha256(backup.read_bytes()).hexdigest()
        if digest != manifest["sha256"]:
            raise BackupError("the backup file does not match its recorded checksum")
    args, env = _conn(target_dsn)
    with tempfile.TemporaryDirectory(prefix="neeldesk-rs-") as tmp:
        plain = Path(tmp) / "dump"
        decrypt_file(backup, plain, s.backup_passphrase)
        result = subprocess.run([_tool("pg_restore"), "--clean", "--if-exists", "--no-owner", "--no-acl", *args,
                                 str(plain)], env=env, capture_output=True, text=True)
        if result.returncode:
            raise BackupError("pg_restore failed: " + result.stderr.strip()[:400])
    counts = asyncio.run(table_counts(target_dsn))
    problems = []
    if manifest and counts["collections"] != manifest["collections"]:
        problems.append(f"row counts differ: restored {counts['collections']} vs backup {manifest['collections']}")
    if counts["duplicate_active_trades"]:
        problems.append("more than one active trade for a book and symbol")
    if not counts["unique_indexes"]:
        problems.append("the unique index is missing")
    if problems:
        raise BackupError("restored, but the consistency check failed: " + "; ".join(problems))
    return {"ok": True, **counts}
