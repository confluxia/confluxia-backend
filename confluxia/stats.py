from datetime import datetime
from decimal import Decimal, localcontext

from pydantic import BaseModel

WINDOWS = {"1h": "1 hour", "24h": "24 hours", "7d": "168 hours", "30d": "720 hours", "all": None}


class Volume(BaseModel):
    deposit_wei: str
    withdrawal_wei: str
    total_wei: str


class IndexedBlock(BaseModel):
    block_number: int
    block_time: datetime


class Snapshot(BaseModel):
    chain_id: int
    as_of: datetime
    indexed_through: IndexedBlock | None


class VolumeResponse(Snapshot):
    windows: dict[str, Volume]


class PublicVolumeResponse(VolumeResponse):
    indexed_from: IndexedBlock | None
    pools: dict[str, dict[str, Volume]]


class AttachedAddress(BaseModel):
    evm_address: str
    linked_at: datetime


class AddressVolume(AttachedAddress):
    windows: dict[str, Volume]


class MinerVolumeResponse(VolumeResponse):
    hotkey: str
    addresses: list[AddressVolume]


class MinerWeight(BaseModel):
    hotkey: str
    weight: str


class WeightsResponse(Snapshot):
    window: str = "24h"
    weights: list[MinerWeight]


def volume_selects() -> str:
    fields = []
    for name, interval in WINDOWS.items():
        filters = "" if interval is None else f" AND e.block_time > $2::timestamptz - INTERVAL '{interval}'"
        for kind, predicate in (("deposit", "e.is_deposit"), ("withdrawal", "NOT e.is_deposit")):
            fields.append(
                f'COALESCE(sum(e.amount_wei) FILTER (WHERE {predicate}{filters}), 0) AS "{kind}_{name}"',
            )
    return ", ".join(fields)


VOLUME_SELECTS = volume_selects()


def window_totals(rows) -> dict[str, Volume]:
    totals = {}
    for name in WINDOWS:
        deposits = sum(int(row[f"deposit_{name}"]) for row in rows)
        withdrawals = sum(int(row[f"withdrawal_{name}"]) for row in rows)
        totals[name] = Volume(
            deposit_wei=str(deposits), withdrawal_wei=str(withdrawals), total_wei=str(deposits + withdrawals),
        )
    return totals


async def snapshot(connection, chain_id: int) -> Snapshot:
    as_of = await connection.fetchval("SELECT transaction_timestamp()")
    tip = await connection.fetchrow(
        """SELECT number AS block_number, block_time FROM indexed_blocks
           WHERE chain_id = $1 ORDER BY number DESC LIMIT 1""",
        chain_id,
    )
    return Snapshot(
        chain_id=chain_id, as_of=as_of, indexed_through=IndexedBlock(**tip) if tip else None,
    )


async def public_volume(connection, state: Snapshot) -> PublicVolumeResponse:
    oldest = await connection.fetchrow(
        """SELECT number AS block_number, block_time FROM indexed_blocks
           WHERE chain_id = $1 ORDER BY number LIMIT 1""", state.chain_id,
    )
    rows = await connection.fetch(
        f"""SELECT l.contract_address, {VOLUME_SELECTS}
            FROM volume_events e
            JOIN contract_logs l USING (chain_id, tx_hash, log_index)
            WHERE e.chain_id = $1 AND e.block_time <= $2
            GROUP BY l.contract_address""",
        state.chain_id, state.as_of,
    )
    return PublicVolumeResponse(
        **state.model_dump(), windows=window_totals(rows),
        indexed_from=IndexedBlock(**oldest) if oldest else None,
        pools={row["contract_address"]: window_totals([row]) for row in rows},
    )


async def miner_volume(connection, state: Snapshot, hotkey: str) -> MinerVolumeResponse:
    rows = await connection.fetch(
        f"""SELECT a.evm_address, a.linked_at, {VOLUME_SELECTS}
            FROM miner_addresses a
            LEFT JOIN volume_events e
                ON e.chain_id = a.chain_id AND e.participant = a.evm_address AND e.block_time <= $2
            WHERE a.chain_id = $1 AND a.hotkey = $3
            GROUP BY a.evm_address, a.linked_at
            ORDER BY a.evm_address""",
        state.chain_id, state.as_of, hotkey,
    )
    return MinerVolumeResponse(
        **state.model_dump(), hotkey=hotkey, windows=window_totals(rows),
        addresses=[
            AddressVolume(evm_address=row["evm_address"], linked_at=row["linked_at"], windows=window_totals([row]))
            for row in rows
        ],
    )


async def validator_weights(connection, state: Snapshot) -> WeightsResponse:
    rows = await connection.fetch(
        """WITH recent_volume AS (
               SELECT a.hotkey, sum(e.amount_wei) AS amount
               FROM volume_events e
               JOIN miner_addresses a ON a.chain_id = e.chain_id AND a.evm_address = e.participant
               WHERE e.chain_id = $1 AND e.block_time > $2::timestamptz - interval '24 hours'
                 AND e.block_time <= $2
               GROUP BY a.hotkey
           )
           SELECT miners.hotkey, COALESCE(recent_volume.amount, 0) AS amount
           FROM (SELECT DISTINCT hotkey FROM miner_addresses WHERE chain_id = $1) miners
           LEFT JOIN recent_volume USING (hotkey)
           ORDER BY miners.hotkey""",
        state.chain_id, state.as_of,
    )
    total = sum(int(row["amount"]) for row in rows)
    with localcontext() as context:
        context.prec = 30
        weights = [
            MinerWeight(hotkey=row["hotkey"], weight=format(row["amount"] / Decimal(total), "f") if total else "0")
            for row in rows
        ]
    return WeightsResponse(**state.model_dump(), weights=weights)
