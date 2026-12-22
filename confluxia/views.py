"""Indexed data, validator epochs and miner reports and sessions backed by PostgreSQL."""
import hashlib
import json
import secrets
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from .activity import activity_page, hex_string
from .auth import SignedChallenge, consume_challenge, consume_evm_challenge, issue_evm_challenge
from .config import EvmAddress, Hash, load_contracts
from .rewards import allocate, collect_inputs, fee_percent, reward_scores
from .scoring import fee_pot, payouts, score
from .stats import miner_volume, snapshot

# Bittensor produces a block every 12 seconds. Older state than this must not back a relay.
MAX_STATE_AGE = 120


class Nullifiers(BaseModel):
    model_config = ConfigDict(extra="forbid")
    nullifier_hashes: list[Hash] = Field(min_length=1, max_length=100)


async def load_state(db, chain_id, name, *, fresh=False) -> dict:
    """Return one stored snapshot with its block. Set fresh to reject state that stopped updating."""
    row = await db.fetchrow(
        """SELECT block_number, block_time, data, block_time > now() - make_interval(secs => $3) AS fresh
           FROM chain_state WHERE chain_id=$1 AND name=$2""", chain_id, name, MAX_STATE_AGE,
    )
    if row is None:
        raise HTTPException(503, "Waiting for the indexer to reach the chain tip")
    if fresh and not row["fresh"]:
        raise HTTPException(503, "Contract state is out of date")
    return {"block_number": row["block_number"], "block_time": row["block_time"], **json.loads(row["data"])}


def operator_view(row) -> dict:
    return {
        "operator": row["operator"], "shares": str(int(row["shares"])), "alpha_rao": str(int(row["alpha_rao"])),
        "capacity_wei": str(int(row["capacity_wei"])), "unlock_at": row["unlock_at"] or None,
        "frozen": row["evidence"] is not None, "evidence": row["evidence"], "frozen_at": row["frozen_at"] or None,
        "claimable_tao_wei": str(int(row["claimable_tao_wei"])),
    }


def pool_addresses(cfg) -> list[str]:
    return [c.address for c in load_contracts(cfg.contracts_file)[0].values() if c.trading_pool]


async def scores_at(db, cfg, market, block, start_block) -> dict[str, dict]:
    """Amounts owed for the blocks after start_block, up to block."""
    manager = await load_state(db, cfg.chain_id, "manager", fresh=True)
    return await reward_scores(
        db, cfg, pool_addresses(cfg), manager["address"], int(market["alpha_price_wei"] or 0), block, start_block)


async def average_price(db, cfg, after: int, until: int) -> tuple[int, int]:
    """Average alpha price over the blocks after `after` up to `until`, and how many of them have a price."""
    row = await db.fetchrow(
        """SELECT trunc(avg(alpha_price_wei)) AS price, count(*) AS blocks FROM block_prices
           WHERE chain_id=$1 AND netuid=$2 AND block_number > $3 AND block_number <= $4""",
        cfg.chain_id, cfg.netuid, after, until)
    return int(row["price"] or 0), row["blocks"]


async def epoch_inputs(db, cfg) -> dict:
    """The inputs of the latest finished epoch's rewards.

    They are collected once and stored, so that everyone calculates from the same ones.
    """
    market = await load_state(db, cfg.chain_id, "subnet", fresh=True)
    # .get covers state that an older indexer stored.
    epoch, owner, budget, length = (market.get(k) for k in (
        "last_epoch_block", "owner_hotkey", "miner_emission_epoch_wei", "epoch_blocks"))
    if not epoch or not owner or not length or not int(budget or 0):
        raise HTTPException(503, "The subnet's epoch, owner or miner emission is unavailable")
    stored = "SELECT data FROM epoch_inputs WHERE chain_id=$1 AND netuid=$2 AND epoch_block=$3"
    key = cfg.chain_id, cfg.netuid, epoch
    if (data := await db.fetchval(stored, *key)) is None:
        async with db.transaction(isolation="repeatable_read", readonly=True):
            block_time = await db.fetchval(
                "SELECT block_time FROM indexed_blocks WHERE chain_id=$1 AND number=$2", cfg.chain_id, epoch)
            if block_time is None:
                raise HTTPException(503, "The latest epoch is not indexed")
            graph = await load_state(db, cfg.chain_id, "metagraph")
            registered = sorted(n["hotkey"] for n in graph["neurons"])
            if owner not in registered:
                raise HTTPException(503, "The subnet owner hotkey is not registered")
            manager = await load_state(db, cfg.chain_id, "manager", fresh=True)
            spot = int(market["alpha_price_wei"] or 0)
            average, priced = await average_price(db, cfg, epoch - length, epoch)
            price, price_block = (average, epoch) if priced else (spot, market["block_number"])
            if priced and spot:
                # The indexer values the emission at the current price.
                budget = int(budget) * price // spot
            inputs = await collect_inputs(db, cfg, pool_addresses(cfg), manager["address"], price, epoch, epoch - length)
        data = json.dumps({
            "chain_id": cfg.chain_id, "netuid": cfg.netuid, "epoch_block": epoch, "epoch_blocks": length,
            "epoch_number": epoch // length, "alpha_price_block": price_block, "alpha_price_blocks": priced, "owner_hotkey": owner, "miner_emission_epoch_wei": str(budget),
            "registered": registered, **inputs,
        })
        await db.execute("INSERT INTO epoch_inputs VALUES ($1, $2, $3, $4) ON CONFLICT DO NOTHING", *key, data)
        data = await db.fetchval(stored, *key)
    return json.loads(data)


async def epoch_weights(db, cfg) -> dict:
    """Weights for the subnet's latest finished epoch, calculated from its inputs.

    The leaderboard shows them, and validators that do not calculate their own submit them.
    """
    market = await load_state(db, cfg.chain_id, "subnet", fresh=True)
    stored = "SELECT data FROM epoch_weights WHERE chain_id=$1 AND netuid=$2 AND epoch_block=$3"
    key = cfg.chain_id, cfg.netuid, market.get("last_epoch_block")
    if (data := await db.fetchval(stored, *key)) is None:
        inputs = await epoch_inputs(db, cfg)
        key = cfg.chain_id, cfg.netuid, inputs["epoch_block"]
        rows = score(inputs)
        budget = int(inputs["miner_emission_epoch_wei"])
        weights = allocate({k: row["owed_wei"] for k, row in rows.items()}, set(inputs["registered"]),
                           inputs["owner_hotkey"], budget, fee_pot(inputs))
        data = json.dumps({
            **{k: inputs[k] for k in ("chain_id", "netuid", "epoch_block", "epoch_blocks", "epoch_number",
                                      "owner_hotkey", "miner_emission_epoch_wei")},
            "window": "epoch", "protocol_fees_wei": str(fee_pot(inputs)),
            # Validators installed before epoch windows read this field. Only a log line uses it.
            "miner_emission_24h_wei": str(market.get("miner_emission_24h_wei") or 0),
            "fee_reward_percent": inputs["fee_percent"], "relay_reward_percent": inputs["relay_percent"],
            "relay_full_stake_tao": str(cfg.relay_full_stake_tao),
            "weights": [{"hotkey": hotkey, "weight": weight} for hotkey, weight in sorted(weights.items())],
            "scores": [{"hotkey": hotkey, **{k: str(v) for k, v in row.items()}} for hotkey, row in sorted(rows.items())],
        })
        await db.execute("INSERT INTO epoch_weights VALUES ($1, $2, $3, $4) ON CONFLICT DO NOTHING", *key, data)
        data = await db.fetchval(stored, *key)
    answer = json.loads(data)
    # Weights stored before that field existed get it now.
    answer.setdefault("miner_emission_24h_wei", str(market.get("miner_emission_24h_wei") or 0))
    return answer


async def relay_activity(db, cfg, manager) -> dict:
    """Relayed withdrawals per operator from public pool events, and whether the operator is polling for jobs."""
    rows = await db.fetch(
        """SELECT s.operator, count(e.fee) AS relays, coalesce(sum(e.fee), 0)::text AS fees_wei,
                  count(e.fee) FILTER (WHERE e.recent) AS relays_24h,
                  coalesce(sum(e.fee) FILTER (WHERE e.recent), 0)::text AS fees_wei_24h,
                  EXISTS (SELECT FROM relay_operators r WHERE r.manager=$2 AND r.operator=s.operator
                          AND NOT r.paused AND r.seen > now() - interval '30 seconds'
                          AND EXISTS (SELECT FROM miner_settings g WHERE g.chain_id=$1 AND g.hotkey=r.hotkey
                                      AND g.relayer_enabled)
                          AND coalesce((SELECT enabled AND mode='public' FROM relay_settings WHERE chain_id=$1), false)) AS online
           FROM operator_state s LEFT JOIN (
               SELECT l.arguments->>'relayer' AS relayer, (l.arguments->>'fee')::numeric AS fee,
                      b.block_time > now() - interval '24 hours' AS recent
               FROM contract_logs l JOIN contract_transactions t USING (chain_id, tx_hash)
               JOIN indexed_blocks b ON b.chain_id=t.chain_id AND b.number=t.block_number
               WHERE l.chain_id=$1 AND l.contract_address = ANY($3::text[]) AND l.event_name='Withdrawal'
                 AND (l.arguments->>'fee')::numeric > 0
           ) e ON e.relayer=s.operator
           WHERE s.chain_id=$1 GROUP BY s.operator""", cfg.chain_id, manager, pool_addresses(cfg))
    return {row["operator"]: {k: v for k, v in row.items() if k != "operator"} for row in rows}


SESSION_HOURS = 24 * 7


class EvmQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    evm_address: EvmAddress


class EvmSigned(BaseModel):
    model_config = ConfigDict(extra="forbid")
    challenge_id: UUID
    evm_signature: str = Field(pattern=r"^0x[a-fA-F0-9]{130}$")


def register(app, connection, settings):
    Db, Config = Depends(connection), Depends(settings)

    @app.get("/v1/status", tags=["Service & indexing"], summary="Check chain and index status")
    async def status(db=Db, cfg=Config):
        """Returns the chain, subnet, tracked contracts and index freshness. `relays_enabled` indicates manager
        configuration. Use `GET /v1/relay` to check the current relay mode and availability."""
        index = await db.fetchrow(
            """SELECT min(number) AS indexed_from, max(number) AS indexed_through, max(block_time) AS block_time,
                      extract(epoch FROM now() - max(block_time))::int AS age_seconds
               FROM indexed_blocks WHERE chain_id=$1""", cfg.chain_id)
        state_block = await db.fetchval(
            "SELECT block_number FROM chain_state WHERE chain_id=$1 AND name='pools'", cfg.chain_id)
        contracts, _ = load_contracts(cfg.contracts_file)
        age = index["age_seconds"]
        return {
            "chain_id": cfg.chain_id, "netuid": cfg.netuid, **index, "state_block": state_block,
            "synced": age is not None and age <= MAX_STATE_AGE and state_block is not None,
            "relays_enabled": bool(cfg.relay_manager),
            "contracts": [c.model_dump() for c in contracts.values()],
        }

    @app.get("/v1/pools", tags=["Pools & notes"], summary="List pools and balances")
    async def pools(db=Db, cfg=Config):
        """Returns denominations, balances, deposit and withdrawal counts, estimated unspent notes and Merkle
        roots. Check `history_complete` before rebuilding a tree from indexed deposits."""
        state = await load_state(db, cfg.chain_id, "pools")
        block, block_time = state.pop("block_number"), state.pop("block_time")
        counts = {row["contract_address"]: row for row in await db.fetch(
            """SELECT l.contract_address, count(*) FILTER (WHERE l.event_name='Deposit') AS deposits,
                      count(*) FILTER (WHERE l.event_name='Withdrawal') AS withdrawals
               FROM contract_logs l JOIN contract_transactions t USING (chain_id, tx_hash)
               WHERE l.chain_id=$1 AND t.block_number <= $2 AND l.event_name IN ('Deposit', 'Withdrawal')
               GROUP BY l.contract_address""", cfg.chain_id, block)}
        contracts, _ = load_contracts(cfg.contracts_file)
        items = []
        for address, pool in sorted(state.items(), key=lambda item: int(item[1]["denomination_wei"])):
            found = counts.get(address, {"deposits": 0, "withdrawals": 0})
            items.append({
                "address": address, "name": contracts[address].name if address in contracts else "", **pool,
                "deposits": pool["next_index"], "withdrawals": found["withdrawals"],
                "unspent": max(0, pool["next_index"] - found["withdrawals"]),
                # False means that this index lacks deposits needed to rebuild the Merkle tree.
                "history_complete": found["deposits"] == pool["next_index"],
            })
        return {"chain_id": cfg.chain_id, "block_number": block, "block_time": block_time, "items": items}

    @app.post("/v1/pools/{address}/spent", tags=["Pools & notes"], summary="Check whether nullifiers were spent")
    async def spent(address: EvmAddress, body: Nullifiers, db=Db, cfg=Config):
        """Checks 1 to 100 `nullifier_hashes` against indexed withdrawals. Returns one boolean per hash in
        input order."""
        rows = await db.fetch(
            """SELECT arguments->>'nullifierHash' AS hash FROM contract_logs
               WHERE chain_id=$1 AND contract_address=$2 AND event_name='Withdrawal'
                 AND arguments->>'nullifierHash' = ANY($3::text[])""",
            cfg.chain_id, address.lower(), [value.lower() for value in body.nullifier_hashes])
        found = {row["hash"] for row in rows}
        return {"spent": [value.lower() in found for value in body.nullifier_hashes]}

    @app.get("/v1/manager", tags=["Protocol & subnet"], summary="Get relayer manager state")
    async def manager(db=Db, cfg=Config):
        """Returns protocol fees, treasury, pending changes, exit delay, role members and collateral custody at
        the indexed block."""
        return await load_state(db, cfg.chain_id, "manager")

    @app.get("/v1/relayers", tags=["Relayer directory"], summary="List relayer positions")
    async def relayers(db=Db, cfg=Config):
        """Returns operators ordered by capacity, including stake, freeze and exit status, claimable TAO,
        recent relays and fees."""
        state = await load_state(db, cfg.chain_id, "manager")
        rows = await db.fetch(
            "SELECT * FROM operator_state WHERE chain_id=$1 ORDER BY capacity_wei DESC, alpha_rao DESC, operator",
            cfg.chain_id)
        activity = await relay_activity(db, cfg, state["address"])
        return {"block_number": state["block_number"], "block_time": state["block_time"], "netuid": state["netuid"],
                "total_shares": state["total_shares"],
                "items": [{**operator_view(row), **activity[row["operator"]]} for row in rows]}

    @app.get("/v1/relayers/{operator}", tags=["Relayer directory"], summary="Get a relayer position by operator")
    async def relayer(operator: EvmAddress, db=Db, cfg=Config):
        """Returns one operator's position, relay activity and exit delay. Returns 404 if the index has no
        position for that address."""
        state = await load_state(db, cfg.chain_id, "manager")
        row = await db.fetchrow(
            "SELECT * FROM operator_state WHERE chain_id=$1 AND operator=$2", cfg.chain_id, operator.lower())
        if row is None:
            raise HTTPException(404, "No stake for this operator")
        return {"block_number": state["block_number"], "block_time": state["block_time"],
                "exit_delay": state["exit_delay"], **operator_view(row),
                **(await relay_activity(db, cfg, state["address"]))[row["operator"]]}

    @app.get("/v1/subnet", tags=["Protocol & subnet"], summary="Get subnet and metagraph state")
    async def subnet(db=Db, cfg=Config):
        """Returns alpha prices, subnet hyperparameters and neurons by UID. `metagraph_block` identifies the
        separately refreshed metagraph snapshot."""
        market = await load_state(db, cfg.chain_id, "subnet")
        graph = await load_state(db, cfg.chain_id, "metagraph")
        return {**market, "metagraph_block": graph["block_number"],
                "hyperparameters": graph["hyperparameters"], "neurons": graph["neurons"]}

    @app.get("/v1/events", tags=["Transactions & events"], summary="Browse contract events")
    async def events(
        db=Db, cfg=Config,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        cursor: Annotated[str | None, Query(max_length=120)] = None,
        contract: EvmAddress | None = None,
        name: Annotated[str | None, Query(max_length=64, pattern=r"^\w+$")] = None,
        operator: EvmAddress | None = None,
    ):
        """Returns indexed logs, newest first. Filter by `contract`, event `name` or `operator`. Pass
        `next_cursor` as `cursor` for older pages."""
        params, filters = [cfg.chain_id, limit + 1], ["l.chain_id=$1"]
        for column, value in (("l.contract_address", contract and contract.lower()), ("l.event_name", name),
                              ("l.arguments->>'operator'", operator and operator.lower())):
            if value:
                params.append(value)
                filters.append(f"{column}=${len(params)}")
        if operator:
            filters.append("l.arguments ? 'operator'")
        if cursor:
            try:
                height, position, digest, index = cursor.split(":")
                height, position, digest, index = int(height), int(position), bytes.fromhex(digest), int(index)
                if not (0 <= height < 2**63 and 0 <= position < 2**31 and 0 <= index < 2**31 and len(digest) == 32):
                    raise ValueError
            except ValueError:
                raise HTTPException(422, "Invalid event cursor") from None
            first = len(params) + 1
            params.extend([height, position, digest, index])
            filters.append(f"(t.block_number, t.tx_index, t.tx_hash, l.log_index) < "
                           f"(${first}, ${first + 1}, ${first + 2}, ${first + 3})")
        rows = await db.fetch(
            f"""SELECT t.block_number, b.block_time, t.tx_index, t.tx_hash, l.log_index,
                       l.contract_address AS contract, l.event_name AS name, l.arguments
                FROM contract_logs l JOIN contract_transactions t USING (chain_id, tx_hash)
                JOIN indexed_blocks b ON b.chain_id=t.chain_id AND b.number=t.block_number
                WHERE {' AND '.join(filters)}
                ORDER BY t.block_number DESC, t.tx_index DESC, t.tx_hash DESC, l.log_index DESC LIMIT $2""", *params)
        items = [{**row, "tx_hash": hex_string(row["tx_hash"]), "arguments": json.loads(row["arguments"] or "null")}
                 for row in rows[:limit]]
        last = rows[limit - 1] if len(rows) > limit else None
        return {"items": items, "next_cursor": last and
                f"{last['block_number']}:{last['tx_index']}:{last['tx_hash'].hex()}:{last['log_index']}"}

    @app.get(
        "/v1/transactions/{tx_hash}", tags=["Transactions & events"],
        summary="Look up a transaction by hash",
    )
    async def transaction(tx_hash: Hash, db=Db, cfg=Config):
        """Returns one indexed transaction and its events. A missing record returns 404, including when a
        transaction is pending or outside the indexed history."""
        page = await activity_page(db, cfg.chain_id, 1, tx_hash=bytes.fromhex(tx_hash[2:]))
        if not page["items"]:
            raise HTTPException(404, "Not finalized, or not a Confluxia transaction")
        return page["items"][0]

    @app.post(
        "/v1/validators/weights", tags=["Validator epochs"],
        summary="Get the latest finished epoch's weights",
    )
    async def validator_weights(body: SignedChallenge, db=Db, cfg=Config):
        """Returns weights by hotkey, scores and the emission and protocol fee totals used to allocate them."""
        await consume_challenge(db, cfg, "validator_weights", body)
        return await epoch_weights(db, cfg)

    async def miner_report(db, cfg, hotkey):
        state = await load_state(db, cfg.chain_id, "manager")
        graph = await load_state(db, cfg.chain_id, "metagraph")
        manager = state["address"]
        rows = await db.fetch(
            """SELECT m.evm_address, s.*, r.seen, coalesce(r.paused, false) AS paused,
                      (SELECT coalesce(sum(amount), 0) FROM relay_jobs j WHERE j.manager=$3
                       AND j.operator=m.evm_address AND j.state IN ('quoted','ready','accepted')) AS reserved
               FROM miner_addresses m
               LEFT JOIN operator_state s ON s.chain_id=m.chain_id AND s.operator=m.evm_address
               LEFT JOIN relay_operators r ON r.manager=$3 AND r.operator=m.evm_address
               WHERE m.chain_id=$1 AND m.hotkey=$2 ORDER BY m.evm_address""", cfg.chain_id, hotkey, manager)
        operators = []
        for row in rows:
            staked = row["operator"] is not None
            operators.append({
                "evm_address": row["evm_address"], "registered": row["uid"] is not None, "uid": row["uid"],
                "position": operator_view(row) if staked else None,
                "reserved_wei": str(int(row["reserved"])),
                "available_wei": str(int(max(0, row["capacity_wei"] - row["reserved"]))) if staked else "0",
                "paused": row["paused"], "last_poll": row["seen"],
            })
        earnings = await db.fetchrow(
            """SELECT count(*) AS jobs, coalesce(sum(fee), 0)::text AS fee_wei,
                      count(*) FILTER (WHERE settled > now() - interval '24 hours') AS jobs_24h,
                      coalesce(sum(fee) FILTER (WHERE settled > now() - interval '24 hours'), 0)::text AS fee_wei_24h
               FROM relay_jobs WHERE manager=$1 AND hotkey=$2 AND state='finalized'""", manager, hotkey)
        jobs = await db.fetch(
            """SELECT id, operator, pool, amount::text AS amount_wei, fee::text AS fee_wei, state, created, deadline,
                      settled, tx FROM relay_jobs WHERE manager=$1 AND hotkey=$2 ORDER BY created DESC LIMIT 20""",
            manager, hotkey)
        market = await load_state(db, cfg.chain_id, "subnet", fresh=True)
        # The epoch in progress: everything after the last epoch's block. Validators pay it at the next epoch.
        since = market.get("last_epoch_block") or market["block_number"]
        length = market.get("epoch_blocks")
        # Epochs are Tempo blocks apart, so the closing block divided by the length counts them.
        closed = length and since // length
        manager_address = (await load_state(db, cfg.chain_id, "manager", fresh=True))["address"]
        registered = {n["hotkey"] for n in graph["neurons"]}

        async def reward(block, start):
            """This miner's score in a window and its share of the fees collected in it."""
            inputs = await collect_inputs(db, cfg, pool_addresses(cfg), manager_address,
                                          int(market["alpha_price_wei"] or 0), block, start)
            rows = score(inputs)
            if hotkey not in rows:
                return None, fee_pot(inputs)
            paid = payouts({k: row["owed_wei"] for k, row in rows.items()}, registered,
                           int(market.get("miner_emission_epoch_wei") or 0), fee_pot(inputs))
            return {**rows[hotkey], "payout_wei": paid.get(hotkey, 0)}, fee_pot(inputs)

        owed, fees = await reward(market["block_number"], since)
        # The epoch that finished last. Validators pay it with the weights of its closing block.
        previous, previous_fees = await reward(since, since - length) if length else (None, 0)
        traffic = await miner_volume(db, await snapshot(db, cfg.chain_id), hotkey)
        relayer_enabled = bool(await db.fetchval(
            "SELECT relayer_enabled FROM miner_settings WHERE chain_id=$1 AND hotkey=$2", cfg.chain_id, hotkey))
        return {
            "hotkey": hotkey, "chain_id": cfg.chain_id, "relayer_enabled": relayer_enabled, "netuid": cfg.netuid, "block_number": state["block_number"],
            "neuron": next((n for n in graph["neurons"] if n["hotkey"] == hotkey), None),
            "metagraph_block": graph["block_number"], "operators": operators, "earnings": dict(earnings),
            "reward_epoch": owed and {k: str(v) for k, v in owed.items()},
            "epoch_fees_wei": str(fees), "last_epoch_fees_wei": str(previous_fees),
            "fee_reward_percent": await fee_percent(db, cfg),
            "epoch_since_block": since, "epoch_blocks": length,
            "epoch_number": closed and closed + 1, "last_epoch_number": closed,
            "reward_last_epoch": previous and {k: str(v) for k, v in previous.items()},
            "traffic": traffic.model_dump(include={"windows", "addresses"}),
            "recent_jobs": [{**job, "tx": hex_string(job["tx"])} for job in jobs],
        }

    @app.post("/v1/rewards/epoch", tags=["Validator epochs"], summary="Get reward inputs for a finished epoch")
    async def rewards_epoch(body: SignedChallenge, db=Db, cfg=Config, epoch_block: int | None = None):
        """Returns the inputs used to calculate epoch scores, including wallet links and transaction data.
        Defaults to the latest finished epoch. Use `epoch_block` for a stored earlier epoch."""
        await consume_challenge(db, cfg, "validator_weights", body)
        if epoch_block is None:
            return await epoch_inputs(db, cfg)
        data = await db.fetchval("SELECT data FROM epoch_inputs WHERE chain_id=$1 AND netuid=$2 AND epoch_block=$3",
                                 cfg.chain_id, cfg.netuid, epoch_block)
        if data is None:
            raise HTTPException(404, "No inputs are stored for that epoch block")
        return json.loads(data)

    @app.post("/v1/miner/status", tags=["Miner accounts"], summary="Get a miner report by hotkey")
    async def miner_status(body: SignedChallenge, db=Db, cfg=Config):
        """Use `miner_status` for registration, linked operators, available collateral, relay earnings, recent
        jobs, traffic and epoch scores."""
        hotkey = (await consume_challenge(db, cfg, "miner_status", body))["hotkey"]
        return await miner_report(db, cfg, hotkey)

    @app.post(
        "/v1/miner/evm/challenge", tags=["Miner wallet sessions"],
        summary="Request a miner wallet challenge",
    )
    async def miner_evm_challenge(body: EvmQuery, db=Db, cfg=Config):
        """Returns a message for the specified EVM wallet to sign before calling `POST /v1/miner/evm/status`."""
        return await issue_evm_challenge(db, cfg, "evm_miner_status", body.evm_address)

    async def evm_view(db, cfg, address):
        hotkey = await db.fetchval(
            "SELECT hotkey FROM miner_addresses WHERE chain_id=$1 AND evm_address=$2", cfg.chain_id, address)
        if hotkey is None:
            return {"linked": False, "registered": False}
        graph = await load_state(db, cfg.chain_id, "metagraph")
        if not any(n["hotkey"] == hotkey for n in graph["neurons"]):
            return {"linked": True, "registered": False, "hotkey": hotkey}
        return {"linked": True, "registered": True, **await miner_report(db, cfg, hotkey)}

    def token_hash(token: str) -> bytes:
        return hashlib.sha256(token.encode()).digest()

    async def session_address(db, cfg, authorization: str | None) -> str:
        scheme, _, token = (authorization or "").partition(" ")
        address = scheme == "Bearer" and await db.fetchval(
            """SELECT evm_address FROM evm_sessions WHERE token_hash=$1 AND chain_id=$2 AND expires_at > now()""",
            token_hash(token), cfg.chain_id)
        if not address:
            raise HTTPException(401, "The session expired. Verify the wallet again.")
        return address

    @app.post(
        "/v1/miner/evm/status", tags=["Miner wallet sessions"],
        summary="Verify a wallet and open a session",
    )
    async def miner_evm_status(body: EvmSigned, db=Db, cfg=Config):
        """Returns link and registration status, the miner report when registered, and a seven-day `session`
        with its expiry."""
        address = await consume_evm_challenge(db, cfg, "evm_miner_status", body.challenge_id, body.evm_signature)
        token = secrets.token_urlsafe(32)
        await db.execute("DELETE FROM evm_sessions WHERE expires_at <= now()")
        expires = await db.fetchval(
            """INSERT INTO evm_sessions (token_hash, chain_id, evm_address, expires_at)
               VALUES ($1, $2, $3, now() + make_interval(hours => $4)) RETURNING expires_at""",
            token_hash(token), cfg.chain_id, address, SESSION_HOURS)
        return {**await evm_view(db, cfg, address), "session": token, "session_expires_at": expires}

    @app.post("/v1/miner/evm/report", tags=["Miner wallet sessions"], summary="Read the miner report by session")
    async def miner_evm_report(db=Db, cfg=Config, authorization: Annotated[str | None, Header()] = None):
        """Send `Authorization: Bearer <session>` to retrieve current link and registration status and the
        report when available."""
        return await evm_view(db, cfg, await session_address(db, cfg, authorization))

    @app.post("/v1/miner/evm/logout", tags=["Miner wallet sessions"], summary="End a miner wallet session")
    async def miner_evm_logout(db=Db, cfg=Config, authorization: Annotated[str | None, Header()] = None):
        """Invalidates the token supplied in `Authorization: Bearer <session>`."""
        _, _, token = (authorization or "").partition(" ")
        await db.execute("DELETE FROM evm_sessions WHERE token_hash=$1", token_hash(token))
        return {"ok": True}
