from contextlib import asynccontextmanager
from typing import Annotated, Literal

import asyncpg
from fastapi import Depends, FastAPI, HTTPException, Request, Query

from .auth import (
    ChallengeRequest,
    ChallengeResponse,
    SignedAttachment,
    SignedChallenge,
    consume_challenge,
    issue_challenge,
)
from .activity import activity_page
from .config import EvmAddress, Settings
from .db import initialize_schema
from .miners import forget_hotkeys, registered_uids
from .stats import (
    AttachedAddress,
    MinerVolumeResponse,
    PublicVolumeResponse,
    miner_volume,
    public_volume,
    snapshot,
)


# The groups of the API docs, in the order they are listed. Every route belongs to one.
API_TAGS = [
    {"name": "System", "description": "Health and indexing state."},
    {"name": "Pools", "description": "Pool balances, deposits and spent notes."},
    {"name": "Activity", "description": "Volume, transactions, events and the leaderboard."},
    {"name": "Chain state", "description": "Indexed state of the fee manager, relayers and subnet."},
    {"name": "Miners", "description": "Linking wallets and reading a miner's own report."},
    {"name": "Validators", "description": "Weights and reward inputs, for validator hotkeys only."},
    {"name": "Relay", "description": "Relayed withdrawals, for users and relayers."},
    {"name": "Admin", "description": "Settings. Changes need a relayer manager admin's signature."},
]


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.settings = settings or Settings()
        async with asyncpg.create_pool(
            app.state.settings.database_url, min_size=1, max_size=10, command_timeout=30,
        ) as pool:
            async with pool.acquire() as connection:
                await initialize_schema(connection)
            app.state.pool = pool
            yield

    app = FastAPI(title="Confluxia API", version="1.0.0", lifespan=lifespan, openapi_tags=API_TAGS)

    async def acquire_connection(request: Request):
        async with request.app.state.pool.acquire() as connection:
            yield connection

    def get_settings(request: Request) -> Settings:
        return request.app.state.settings

    @app.middleware("http")
    async def private_responses(request: Request, call_next):
        response = await call_next(request)
        if request.method == "POST":
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/health", tags=["System"], summary='Health check', description='Answers `ok` when the API can reach its database.')
    async def health(connection: Annotated[asyncpg.Connection, Depends(acquire_connection)]):
        await connection.fetchval("SELECT 1")
        return {"status": "ok"}

    @app.get("/v1/index", tags=["System"], summary='Indexed block range', description='The chain ID and the first and last indexed block, both inclusive.')
    async def coverage(
        connection: Annotated[asyncpg.Connection, Depends(acquire_connection)],
        config: Annotated[Settings, Depends(get_settings)],
    ):
        row = await connection.fetchrow(
            """SELECT min(number) AS indexed_from, max(number) AS indexed_through
               FROM indexed_blocks WHERE chain_id=$1""", config.chain_id,
        )
        return {"chain_id": config.chain_id, **row}

    @app.get("/v1/pools/{address}/deposits", tags=["Pools"], summary='Pool deposits', description="A pool's commitments in leaf order, for rebuilding its Merkle tree. Page with `start` and `limit`.")
    async def deposits(
        address: EvmAddress,
        connection: Annotated[asyncpg.Connection, Depends(acquire_connection)],
        config: Annotated[Settings, Depends(get_settings)],
        start: Annotated[int, Query(ge=0, lt=2**20)] = 0,
        limit: Annotated[int, Query(ge=1, le=2048)] = 2048,
    ):
        rows = await connection.fetch(
            """SELECT (arguments->>'leafIndex')::integer AS "leafIndex",
                      arguments->>'commitment' AS commitment
               FROM contract_logs
               WHERE chain_id=$1 AND contract_address=$2 AND event_name='Deposit'
                 AND (arguments->>'leafIndex')::integer >= $3
               ORDER BY (arguments->>'leafIndex')::integer LIMIT $4""",
            config.chain_id, address.lower(), start, limit,
        )
        return [dict(row) for row in rows]

    @app.get("/v1/activity", tags=["Activity"], summary='Transaction feed', description='Confluxia transactions and their events, newest first. Filter by `contract` or `sender`, and pass `next_cursor` as `cursor` for older pages.')
    async def activity(
        connection: Annotated[asyncpg.Connection, Depends(acquire_connection)],
        config: Annotated[Settings, Depends(get_settings)],
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        cursor: Annotated[str | None, Query(max_length=100)] = None,
        contract: EvmAddress | None = None,
        sender: EvmAddress | None = None,
    ):
        return await activity_page(connection, config.chain_id, limit, cursor, contract, sender)

    @app.get("/v1/volume", tags=["Activity"], summary='Protocol volume', description='Deposit, withdrawal and total volume in the chosen `period`.')
    async def volume(
        connection: Annotated[asyncpg.Connection, Depends(acquire_connection)],
        config: Annotated[Settings, Depends(get_settings)],
        period: Literal["1h", "24h", "7d", "30d", "all"] = "24h",
    ) -> PublicVolumeResponse:
        async with connection.transaction(isolation="repeatable_read", readonly=True):
            return await public_volume(connection, await snapshot(connection, config.chain_id), period)

    @app.get("/v1/leaderboard", tags=["Activity"], summary='Miner leaderboard', description="Linked miners ranked by their volume of the last 24 hours, with their UID and last epoch's reward when the chain state is available.")
    async def leaderboard(
        connection: Annotated[asyncpg.Connection, Depends(acquire_connection)],
        config: Annotated[Settings, Depends(get_settings)],
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
    ):
        rows = await connection.fetch(
            """SELECT a.hotkey,
                      sum(e.amount_wei) AS volume
               FROM volume_events e JOIN miner_addresses a
                 ON e.chain_id=a.chain_id AND e.participant=a.evm_address
               WHERE e.chain_id=$1 AND e.block_time > statement_timestamp() - interval '24 hours'
                 AND e.block_time <= statement_timestamp()
               GROUP BY a.hotkey ORDER BY volume DESC, a.hotkey LIMIT $2""", config.chain_id, limit,
        )
        # The UID and the last finished epoch's reward. Both are left out when the chain state is unavailable.
        uids, owed, paid, epoch = {}, {}, {}, None
        try:
            from .views import epoch_weights, load_state
            uids = {n["hotkey"]: n["uid"] for n in (await load_state(connection, config.chain_id, "metagraph"))["neurons"]}
            last = await epoch_weights(connection, config)
            epoch = last["epoch_number"]
            budget = int(last["miner_emission_epoch_wei"])
            owed = {r["hotkey"]: int(r["owed_wei"]) for r in last["scores"]}
            paid = {w["hotkey"]: int(w["weight"] * budget) for w in last["weights"]}
        except Exception:
            pass
        return {"chain_id": config.chain_id, "window": "24h", "epoch_number": epoch, "items": [
            {"hotkey": row["hotkey"], "volume_wei": str(int(row["volume"])), "uid": uids.get(row["hotkey"]),
             "reward_wei": str(owed.get(row["hotkey"], 0)) if epoch else None,
             "actual_reward_wei": str(paid.get(row["hotkey"], 0)) if epoch else None} for row in rows
        ]}

    @app.post("/v1/auth/challenge", tags=["Miners"], summary='Get a signing challenge', description='A one-use message, valid for five minutes, to sign with a hotkey for the named `purpose`. `attach_address` and `relay_poll` also need `evm_address`.')
    async def challenge(
        body: ChallengeRequest,
        connection: Annotated[asyncpg.Connection, Depends(acquire_connection)],
        config: Annotated[Settings, Depends(get_settings)],
    ) -> ChallengeResponse:
        # Refuse here, before anyone is asked to sign for a link that cannot be made.
        if body.purpose == "attach_address":
            holder = await connection.fetchval(
                "SELECT hotkey FROM miner_addresses WHERE chain_id=$1 AND evm_address=$2",
                config.chain_id, body.evm_address.lower())
            if holder and holder != body.hotkey:
                registered = await registered_uids(connection, config.chain_id)
                if not registered or holder in registered:
                    raise HTTPException(409, "EVM address is already linked to another hotkey")
        return await issue_challenge(connection, config, body)

    @app.post("/v1/miner/addresses", tags=["Miners"], summary='Link a wallet', description='Links an EVM address to a miner hotkey. Send `challenge_id` and `hotkey_signature` from `POST /v1/auth/challenge` with purpose `attach_address`, plus `evm_signature` of the same message.')
    async def attach(
        body: SignedAttachment,
        connection: Annotated[asyncpg.Connection, Depends(acquire_connection)],
        config: Annotated[Settings, Depends(get_settings)],
    ) -> AttachedAddress:
        async with connection.transaction():
            authorized = await consume_challenge(connection, config, "attach_address", body)
            # The wallet signed this request, so it may leave a hotkey that is no longer on the subnet.
            holder = await connection.fetchval(
                "SELECT hotkey FROM miner_addresses WHERE chain_id=$1 AND evm_address=$2 FOR UPDATE",
                config.chain_id, authorized["evm_address"])
            if holder and holder != authorized["hotkey"]:
                registered = await registered_uids(connection, config.chain_id)
                if registered and holder not in registered:
                    await forget_hotkeys(connection, config.chain_id, [holder])
            row = await connection.fetchrow(
                """INSERT INTO miner_addresses AS linked (chain_id, evm_address, hotkey)
                   VALUES ($1, $2, $3)
                   ON CONFLICT (chain_id, evm_address) DO UPDATE SET hotkey = linked.hotkey
                   WHERE linked.hotkey = EXCLUDED.hotkey
                   RETURNING evm_address, linked_at""",
                config.chain_id, authorized["evm_address"], authorized["hotkey"],
            )
        if row is None:
            raise HTTPException(409, "EVM address is already attached")
        return AttachedAddress(**row)

    @app.post("/v1/miner/addresses/query", tags=["Miners"], summary='My linked wallets', description="The signer's linked addresses and their volume. Send `challenge_id` and `hotkey_signature` from `POST /v1/auth/challenge` with purpose `list_addresses`.")
    async def addresses(
        body: SignedChallenge,
        connection: Annotated[asyncpg.Connection, Depends(acquire_connection)],
        config: Annotated[Settings, Depends(get_settings)],
    ) -> MinerVolumeResponse:
        authorized = await consume_challenge(connection, config, "list_addresses", body)
        async with connection.transaction(isolation="repeatable_read", readonly=True):
            return await miner_volume(connection, await snapshot(connection, config.chain_id), authorized["hotkey"])

    from .relay import register
    register(app, acquire_connection, get_settings)
    from .views import register as register_views
    register_views(app, acquire_connection, get_settings)
    return app
