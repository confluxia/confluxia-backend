from contextlib import asynccontextmanager
from typing import Annotated, Literal

import asyncpg
from fastapi import Depends, FastAPI, HTTPException, Request, Query
from fastapi.middleware.cors import CORSMiddleware

from .auth import (
    ChallengeRequest,
    ChallengeResponse,
    SignedAttachment,
    SignedChallenge,
    consume_challenge,
    issue_challenge,
)
from .activity import activity_page
from .config import CorsSettings, EvmAddress, Hash, Settings
from .db import initialize_schema
from .miners import forget_hotkeys, registered_uids
from .schemas import document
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
    {
        "name": "Service & indexing",
        "description": "Check database connectivity, index coverage and synchronization.",
    },
    {
        "name": "Pools & notes",
        "description": "Inspect pool state, retrieve commitments and check nullifier hashes.",
    },
    {
        "name": "Transactions & events",
        "description": "Explore indexed transactions and contract logs, including activity for a sender or contract.",
    },
    {
        "name": "Analytics",
        "description": "Compare aggregate volume, miner rankings and relay totals.",
    },
    {
        "name": "Protocol & subnet",
        "description": "Read public manager and subnet state, validator access rules and reward settings.",
    },
    {
        "name": "Relayer directory",
        "description": "Inspect public operator positions, capacity, polling status and relay activity.",
    },
    {
        "name": "Relayed withdrawals",
        "description": "Check availability, get a quote, submit a proof and track a withdrawal.",
    },
    {
        "name": "Hotkey authentication",
        "description": "Shared challenge for miner accounts, public relayer polling and validator epoch requests.",
    },
    {
        "name": "Miner accounts",
        "description": "Use a miner hotkey to manage wallets and relaying or read the miner's report.",
    },
    {
        "name": "Miner wallet sessions",
        "description": "Verify an EVM wallet to access its linked miner's report in the web app.",
    },
    {
        "name": "Validator epochs",
        "description": "Authorized validators need a fresh `validator_weights` challenge for each request.",
    },
    {
        "name": "Relayer jobs",
        "description": "Poll for and accept withdrawal jobs as a public or private relayer.",
    },
    {
        "name": "Administration",
        "description": "Request a challenge and sign it with a relayer manager admin wallet to change settings.",
    },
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
    origins = (settings or CorsSettings()).cors_origins
    if origins:
        # Requests carry no cookies: a session is a bearer token, and everything else is a signature.
        app.add_middleware(CORSMiddleware, allow_origins=sorted(origins), allow_credentials=False,
                           allow_methods=["GET", "POST"], allow_headers=["Authorization", "Content-Type"])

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

    @app.get("/health", tags=["Service & indexing"], summary="Check API and database health")
    async def health(connection: Annotated[asyncpg.Connection, Depends(acquire_connection)]):
        """Returns `ok` when the API can query PostgreSQL."""
        await connection.fetchval("SELECT 1")
        return {"status": "ok"}

    @app.get("/v1/index", tags=["Service & indexing"], summary="Get the indexed block range")
    async def coverage(
        connection: Annotated[asyncpg.Connection, Depends(acquire_connection)],
        config: Annotated[Settings, Depends(get_settings)],
    ):
        """Returns the chain ID and inclusive first and last indexed block numbers. Both heights are null
        before the first batch."""
        row = await connection.fetchrow(
            """SELECT min(number) AS indexed_from, max(number) AS indexed_through
               FROM indexed_blocks WHERE chain_id=$1""", config.chain_id,
        )
        return {"chain_id": config.chain_id, **row}

    @app.get(
        "/v1/pools/{address}/deposits", tags=["Pools & notes"],
        summary="List deposit commitments in leaf order",
    )
    async def deposits(
        address: EvmAddress,
        connection: Annotated[asyncpg.Connection, Depends(acquire_connection)],
        config: Annotated[Settings, Depends(get_settings)],
        start: Annotated[int, Query(ge=0, lt=2**20)] = 0,
        limit: Annotated[int, Query(ge=1, le=2048)] = 2048,
    ):
        """Use `start` for the first leaf index and `limit` for the page size (up to 2,048)."""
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

    @app.get("/v1/activity", tags=["Transactions & events"], summary="Browse finalized transactions")
    async def activity(
        connection: Annotated[asyncpg.Connection, Depends(acquire_connection)],
        config: Annotated[Settings, Depends(get_settings)],
        method: Annotated[str | None, Query(
            pattern=r"^[a-zA-Z_$][a-zA-Z0-9_$]*$", max_length=128,
            description="Exact contract method name, e.g. deposit or withdraw.",
        )] = None,
        caller: Annotated[EvmAddress | None, Query(description="EVM address that sent the transaction.")] = None,
        pool: Annotated[EvmAddress | None, Query(description="Pool contract address.")] = None,
        recipient: Annotated[EvmAddress | None, Query(
            description="Withdrawal recipient address. Implies method=withdraw.",
        )] = None,
        block_number: Annotated[int | None, Query(ge=0, lt=2**63, description="Exact indexed block height.")] = None,
        tx_hash: Annotated[Hash | None, Query(description="Exact transaction hash.")] = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        cursor: Annotated[str | None, Query(max_length=100)] = None,
        contract: Annotated[EvmAddress | None, Query(include_in_schema=False)] = None,
        sender: Annotated[EvmAddress | None, Query(include_in_schema=False)] = None,
    ):
        """Returns transactions with their events, newest first. Combine filters to narrow the results.
        Deposit and withdrawal searches include pool events emitted through intermediaries.
        Use `recipient` alone or with `method=withdraw`. Other methods with `recipient` return 422.
        Pass `next_cursor` as `cursor` with the same filters for older pages."""
        if recipient:
            if method not in (None, "withdraw"):
                raise HTTPException(422, "recipient only applies to method=withdraw")
            method = "withdraw"
        # Older clients send sender and contract. Reject contradictory aliases.
        if caller and sender and caller.lower() != sender.lower():
            raise HTTPException(422, "caller and sender must match")
        if pool and contract and pool.lower() != contract.lower():
            raise HTTPException(422, "pool and contract must match")
        return await activity_page(
            connection, config.chain_id, limit, cursor, method=method, caller=caller or sender,
            pool=pool or contract, recipient=recipient, block_number=block_number,
            tx_hash=bytes.fromhex(tx_hash[2:]) if tx_hash else None,
        )

    @app.get("/v1/volume", tags=["Analytics"], summary="Get volume by pool and time window")
    async def volume(
        connection: Annotated[asyncpg.Connection, Depends(acquire_connection)],
        config: Annotated[Settings, Depends(get_settings)],
        period: Literal["1h", "24h", "7d", "30d", "all"] = "24h",
    ) -> PublicVolumeResponse:
        """Returns deposit, withdrawal and total volume across all windows. The `period` parameter selects the
        time range for the 24 intervals in `series`."""
        async with connection.transaction(isolation="repeatable_read", readonly=True):
            return await public_volume(connection, await snapshot(connection, config.chain_id), period)

    @app.get("/v1/leaderboard", tags=["Analytics"], summary="Rank miners by 24-hour volume")
    async def leaderboard(
        connection: Annotated[asyncpg.Connection, Depends(acquire_connection)],
        config: Annotated[Settings, Depends(get_settings)],
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
    ):
        """Ranks linked hotkeys by gross volume. When available, `uid` identifies the neuron, `reward_wei` is
        the last finished epoch's score and `actual_reward_wei` is its weight-based allocation."""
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

    @app.post("/v1/auth/challenge", tags=["Hotkey authentication"], summary="Request a single-use hotkey challenge")
    async def challenge(
        body: ChallengeRequest,
        connection: Annotated[asyncpg.Connection, Depends(acquire_connection)],
        config: Annotated[Settings, Depends(get_settings)],
    ) -> ChallengeResponse:
        """Sign the returned UTF-8 message with the hotkey within five minutes. For `attach_address` and
        `relay_poll`, also supply `evm_address` and sign the same message with that wallet. The
        `validator_weights` purpose requires validator access."""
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

    @app.post("/v1/miner/addresses", tags=["Miner accounts"], summary="Link an EVM wallet to a miner")
    async def attach(
        body: SignedAttachment,
        connection: Annotated[asyncpg.Connection, Depends(acquire_connection)],
        config: Annotated[Settings, Depends(get_settings)],
    ) -> AttachedAddress:
        """Use `attach_address`. Send the challenge ID and both the hotkey and EVM signatures over the same
        message."""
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

    @app.post("/v1/miner/addresses/query", tags=["Miner accounts"], summary="List linked wallets and traffic")
    async def addresses(
        body: SignedChallenge,
        connection: Annotated[asyncpg.Connection, Depends(acquire_connection)],
        config: Annotated[Settings, Depends(get_settings)],
    ) -> MinerVolumeResponse:
        """Use `list_addresses` to read the signing miner's linked addresses and per-address and combined
        volume."""
        authorized = await consume_challenge(connection, config, "list_addresses", body)
        async with connection.transaction(isolation="repeatable_read", readonly=True):
            return await miner_volume(connection, await snapshot(connection, config.chain_id), authorized["hotkey"])

    from .relay import register
    register(app, acquire_connection, get_settings)
    from .views import register as register_views
    register_views(app, acquire_connection, get_settings)
    from .analytics import register as register_analytics
    register_analytics(app, acquire_connection, get_settings)

    generate = app.openapi

    def openapi():
        if not app.openapi_schema:
            document(generate())
        return app.openapi_schema

    app.openapi = openapi
    return app
