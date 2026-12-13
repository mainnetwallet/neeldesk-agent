"""Document store. PostgreSQL in production, in-memory for unit tests. Money is stored as strings."""
from __future__ import annotations

import copy
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"


def dumps(obj: Any) -> str:
    def default(o):
        if isinstance(o, Decimal):
            return format(o, "f")
        if hasattr(o, "model_dump"):
            return o.model_dump(mode="json")
        if isinstance(o, (set, tuple)):
            return list(o)
        raise TypeError(type(o).__name__)

    return json.dumps(obj, default=default, separators=(",", ":"))


class Conflict(Exception):
    """A second active trade for the same book and symbol."""


class MemoryStore:
    def __init__(self):
        self.data: dict[str, dict[str, tuple[int, str]]] = {}
        self._seq = 0

    async def open(self):
        return self

    async def close(self):
        pass

    async def put(self, coll: str, key: str, doc: dict, ts: int = 0) -> None:
        if coll == "trades" and doc.get("active"):
            for other_key, (_, raw) in self.data.get(coll, {}).items():
                other = json.loads(raw)
                if (other_key != key and other.get("active") and other["book"] == doc["book"]
                        and other["symbol"] == doc["symbol"]):
                    raise Conflict(f"{doc['book']} {doc['symbol']} already has an active trade")
        items = self.data.setdefault(coll, {})
        if ts == 0:
            if key in items:
                ts = items[key][0]
            else:
                self._seq += 1
                ts = self._seq
        items[key] = (ts, dumps(doc))

    async def get(self, coll: str, key: str) -> dict | None:
        item = self.data.get(coll, {}).get(key)
        return json.loads(item[1]) if item else None

    async def delete(self, coll: str, key: str) -> None:
        self.data.get(coll, {}).pop(key, None)

    async def find(self, coll: str, where: dict | None = None, *, limit: int = 1000,
                   newest_first: bool = True, since: int | None = None) -> list[dict]:
        rows = sorted(self.data.get(coll, {}).items(), key=lambda kv: (kv[1][0], kv[0]),
                      reverse=newest_first)
        out = []
        for _, (ts, raw) in rows:
            doc = json.loads(raw)
            if since is not None and ts < since:
                continue
            if where and any(doc.get(k) != v for k, v in where.items()):
                continue
            out.append(copy.copy(doc))
            if len(out) >= limit:
                break
        return out


class PgStore:
    def __init__(self, dsn: str):
        self.dsn = dsn
        self.pool = None
        self._lock_conn = None

    async def open(self):
        import asyncpg

        self.pool = await asyncpg.create_pool(self.dsn, min_size=1, max_size=8, command_timeout=30)
        return self

    async def close(self):
        if self._lock_conn is not None:
            await self._lock_conn.close()
            self._lock_conn = None
        if self.pool is not None:
            await self.pool.close()

    async def migrate(self) -> list[str]:
        applied = []
        async with self.pool.acquire() as con:
            await con.execute("select pg_advisory_lock(727401)")
            try:
                await con.execute("create table if not exists schema_migrations("
                                  "name text primary key, applied_at timestamptz default now())")
                done = {r["name"] for r in await con.fetch("select name from schema_migrations")}
                for path in sorted(MIGRATIONS.glob("*.sql")):
                    if path.name in done:
                        continue
                    async with con.transaction():
                        await con.execute(path.read_text(encoding="utf-8"))
                        await con.execute("insert into schema_migrations(name) values($1)", path.name)
                    applied.append(path.name)
            finally:
                await con.execute("select pg_advisory_unlock(727401)")
        return applied

    async def acquire_instance_lock(self) -> bool:
        import asyncpg

        self._lock_conn = await asyncpg.connect(self.dsn)
        return await self._lock_conn.fetchval("select pg_try_advisory_lock(727400)")

    async def put(self, coll: str, key: str, doc: dict, ts: int = 0) -> None:
        import asyncpg

        try:
            await self.pool.execute(
                "insert into docs(coll,id,data,ts) values($1,$2,$3::jsonb,"
                "case when $4::bigint=0 then (extract(epoch from clock_timestamp())*1000)::bigint else $4::bigint end) "
                "on conflict(coll,id) do update set data=excluded.data, "
                "ts=case when $4::bigint=0 then docs.ts else excluded.ts end",
                coll, key, dumps(doc), ts)
        except asyncpg.UniqueViolationError:
            raise Conflict(f"{doc.get('book')} {doc.get('symbol')} already has an active trade") from None

    async def get(self, coll: str, key: str) -> dict | None:
        raw = await self.pool.fetchval("select data from docs where coll=$1 and id=$2", coll, key)
        return json.loads(raw) if raw else None

    async def delete(self, coll: str, key: str) -> None:
        await self.pool.execute("delete from docs where coll=$1 and id=$2", coll, key)

    async def find(self, coll: str, where: dict | None = None, *, limit: int = 1000,
                   newest_first: bool = True, since: int | None = None) -> list[dict]:
        order = "desc" if newest_first else "asc"
        rows = await self.pool.fetch(
            f"select data from docs where coll=$1 and data @> $2::jsonb and ts >= $3 "
            f"order by ts {order}, id {order} limit $4",
            coll, dumps(where or {}), since or 0, limit)
        return [json.loads(r["data"]) for r in rows]
