"""Records that belong to a miner's hotkey. They go when the hotkey leaves the subnet."""
import json

import asyncpg


async def registered_uids(db: asyncpg.Connection, chain_id: int) -> dict[str, int]:
    """Hotkeys and UIDs of the stored metagraph. Empty while there is none, which must not count as everyone having left."""
    data = await db.fetchval("SELECT data FROM chain_state WHERE chain_id=$1 AND name='metagraph'", chain_id)
    return {n["hotkey"]: n["uid"] for n in json.loads(data)["neurons"]} if data else {}


async def forget_hotkeys(db: asyncpg.Connection, chain_id: int, hotkeys: list[str]) -> None:
    """Delete the wallet links, sessions, switches and challenges of these hotkeys. Run inside a transaction.

    Indexed transactions, relay jobs and stored epoch rewards are history and stay.
    """
    await db.execute("""DELETE FROM evm_sessions s USING miner_addresses a
        WHERE a.chain_id=$1 AND a.hotkey=ANY($2::text[]) AND s.chain_id=a.chain_id AND s.evm_address=a.evm_address""",
                     chain_id, hotkeys)
    for table in ("miner_addresses", "miner_settings", "auth_challenges"):
        await db.execute(f"DELETE FROM {table} WHERE chain_id=$1 AND hotkey=ANY($2::text[])", chain_id, hotkeys)
    # Relay jobs refer to the operator, so it stays without a hotkey and the next one to link the wallet can use it.
    await db.execute("UPDATE relay_operators SET hotkey='-' WHERE hotkey=ANY($1::text[])", hotkeys)
