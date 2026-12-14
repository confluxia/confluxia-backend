from pathlib import Path

import asyncpg

SCHEMA_LOCK = 651_301_243_776_838_454


async def initialize_schema(connection: asyncpg.Connection) -> None:
    schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
    async with connection.transaction():
        await connection.execute("SELECT pg_advisory_xact_lock($1::bigint)", SCHEMA_LOCK)
        await connection.execute(schema)
