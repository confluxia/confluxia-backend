from contextlib import asynccontextmanager
from typing import Annotated

import asyncpg
from fastapi import Depends, FastAPI, HTTPException, Request

from .auth import (
    ChallengeRequest,
    ChallengeResponse,
    SignedAttachment,
    SignedChallenge,
    consume_challenge,
    issue_challenge,
)
from .config import Settings
from .db import initialize_schema
from .stats import (
    AttachedAddress,
    MinerVolumeResponse,
    VolumeResponse,
    WeightsResponse,
    miner_volume,
    public_volume,
    snapshot,
    validator_weights,
)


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

    app = FastAPI(title="Confluxia API", version="1.0.0", lifespan=lifespan)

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

    @app.get("/health")
    async def health(connection: Annotated[asyncpg.Connection, Depends(acquire_connection)]):
        await connection.fetchval("SELECT 1")
        return {"status": "ok"}

    @app.get("/v1/volume")
    async def volume(
        connection: Annotated[asyncpg.Connection, Depends(acquire_connection)],
        config: Annotated[Settings, Depends(get_settings)],
    ) -> VolumeResponse:
        async with connection.transaction(isolation="repeatable_read", readonly=True):
            return await public_volume(connection, await snapshot(connection, config.chain_id))

    @app.post("/v1/auth/challenge")
    async def challenge(
        body: ChallengeRequest,
        connection: Annotated[asyncpg.Connection, Depends(acquire_connection)],
        config: Annotated[Settings, Depends(get_settings)],
    ) -> ChallengeResponse:
        return await issue_challenge(connection, config, body)

    @app.post("/v1/miner/addresses")
    async def attach(
        body: SignedAttachment,
        connection: Annotated[asyncpg.Connection, Depends(acquire_connection)],
        config: Annotated[Settings, Depends(get_settings)],
    ) -> AttachedAddress:
        async with connection.transaction():
            authorized = await consume_challenge(connection, config, "attach_address", body)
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

    @app.post("/v1/miner/addresses/query")
    async def addresses(
        body: SignedChallenge,
        connection: Annotated[asyncpg.Connection, Depends(acquire_connection)],
        config: Annotated[Settings, Depends(get_settings)],
    ) -> MinerVolumeResponse:
        authorized = await consume_challenge(connection, config, "list_addresses", body)
        async with connection.transaction(isolation="repeatable_read", readonly=True):
            return await miner_volume(connection, await snapshot(connection, config.chain_id), authorized["hotkey"])

    @app.post("/v1/validators/weights")
    async def weights(
        body: SignedChallenge,
        connection: Annotated[asyncpg.Connection, Depends(acquire_connection)],
        config: Annotated[Settings, Depends(get_settings)],
    ) -> WeightsResponse:
        await consume_challenge(connection, config, "validator_weights", body)
        async with connection.transaction(isolation="repeatable_read", readonly=True):
            return await validator_weights(connection, await snapshot(connection, config.chain_id))

    return app
