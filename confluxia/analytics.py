"""Per-epoch miner analytics for the subnet's owners. Only relayer manager admins can read it."""
import hashlib
import json
import secrets
from collections import defaultdict
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Query

from .auth import consume_admin_challenge, is_chain_admin, issue_admin_challenge
from .scoring import allocate, fee_pot, payouts, score
from .views import average_price, EvmQuery, EvmSigned, load_state

PURPOSE = "admin_view_analytics"
SESSION_HOURS = 12


def token_hash(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def epoch_of(block: int, anchor: int, length: int) -> int:
    """The closing block of the epoch that holds a block, on the grid through a known epoch block."""
    return anchor - (anchor - block) // length * length


def results(inputs: dict | None, stored: dict | None) -> tuple[dict, dict] | tuple[None, None]:
    """Score rows and weights of one epoch. What validators received wins over a recalculation."""
    if stored:
        scores = {r["hotkey"]: {k: int(v) for k, v in r.items() if k != "hotkey"} for r in stored["scores"]}
        return scores, {w["hotkey"]: w["weight"] for w in stored["weights"]}
    if inputs:
        scores = score(inputs)
        weights = allocate({k: r["owed_wei"] for k, r in scores.items()}, set(inputs["registered"]),
                           inputs["owner_hotkey"], int(inputs["miner_emission_epoch_wei"]), fee_pot(inputs))
        return scores, weights
    return None, None


def miner_alpha(chain: dict, pool: int | None) -> dict[str, int]:
    """Alpha in rao that each hotkey got as a miner, without validator dividends. Empty if the pool is unknown.

    A neuron without dividends got exactly its emission. Neurons with dividends share the rest of the miners'
    pool by incentive, as do all of them in epochs that stored no dividends.
    """
    if pool is None:
        return {}
    exact = {h: int(n["emission_rao"]) for h, n in chain.items() if n["dividends"] == 0}
    mixed = {h: n["incentive"] for h, n in chain.items() if h not in exact}
    whole, rest = sum(mixed.values()), max(0, pool - sum(exact.values()))
    return {**exact, **{h: rest * incentive // whole if whole else 0 for h, incentive in mixed.items()}}


async def report(db, cfg, count: int) -> dict:
    """The latest `count` epochs, newest first, the one in progress included.

    A value is null when it was never recorded, which is different from zero.
    """
    market = await load_state(db, cfg.chain_id, "subnet")
    anchor, length, owner = (market.get(k) for k in ("last_epoch_block", "epoch_blocks", "owner_hotkey"))
    if not anchor or not length:
        raise HTTPException(503, "The subnet's epoch is unavailable")
    graph = await load_state(db, cfg.chain_id, "metagraph")
    uids = {n["hotkey"]: n["uid"] for n in graph["neurons"]}
    coldkeys = {n["hotkey"]: n["coldkey"] for n in graph["neurons"]}
    first = await db.fetchval("SELECT min(number) FROM indexed_blocks WHERE chain_id=$1", cfg.chain_id)
    tip = await db.fetchval("SELECT max(number) FROM indexed_blocks WHERE chain_id=$1", cfg.chain_id)

    # The epoch in progress, then finished ones back to the start of the index.
    blocks = [anchor + length]
    block = anchor
    while len(blocks) < count and first is not None and block >= first:
        blocks.append(block)
        block -= length
    floor, key = blocks[-1] - length, (cfg.chain_id, cfg.netuid)

    async def stored(table):
        rows = await db.fetch(
            f"SELECT epoch_block, data FROM {table} WHERE chain_id=$1 AND netuid=$2 AND epoch_block > $3", *key, floor)
        return {r["epoch_block"]: json.loads(r["data"]) for r in rows}

    inputs, weighed = await stored("epoch_inputs"), await stored("epoch_weights")
    averages = {}
    for block in blocks:
        if block <= anchor:
            averages[block] = await average_price(db, cfg, block - length, block)
    neurons = defaultdict(dict)
    for row in await db.fetch(
            "SELECT * FROM epoch_neurons WHERE chain_id=$1 AND netuid=$2 AND epoch_block > $3", *key, floor):
        neurons[row["epoch_block"]][row["hotkey"]] = row
    links = {r["evm_address"]: r["hotkey"] for r in await db.fetch(
        "SELECT evm_address, hotkey FROM miner_addresses WHERE chain_id=$1", cfg.chain_id)}

    # Deposits and withdrawals of every user, by epoch and wallet.
    traffic = defaultdict(list)
    for row in await db.fetch(
            """SELECT b.number, e.participant, e.is_deposit, l.contract_address AS pool,
                      sum(e.amount_wei) AS amount, count(*) AS count
               FROM volume_events e JOIN contract_logs l USING (chain_id, tx_hash, log_index)
               JOIN contract_transactions t USING (chain_id, tx_hash)
               JOIN indexed_blocks b ON b.chain_id=t.chain_id AND b.number=t.block_number
               WHERE e.chain_id=$1 AND b.number > $2 GROUP BY 1, 2, 3, 4""", cfg.chain_id, floor):
        traffic[epoch_of(row["number"], anchor, length)].append(row)
    times = {r["number"]: r["block_time"] for r in await db.fetch(
        "SELECT number, block_time FROM indexed_blocks WHERE chain_id=$1 AND number = ANY($2::bigint[])",
        cfg.chain_id, blocks)}

    epochs = []
    for block in blocks:
        used, chain = inputs.get(block), neurons.get(block, {})
        scores, weights = results(used, weighed.get(block))
        paid = None
        if used and scores is not None:
            paid = payouts({k: r["owed_wei"] for k, r in scores.items()}, set(used["registered"]),
                           int(used["miner_emission_epoch_wei"]), fee_pot(used))
        # A hotkey that left the subnet loses its links, so the epoch's own copy is preferred.
        owners = used["links"] if used else links
        volume = defaultdict(lambda: {"deposit_wei": 0, "withdrawal_wei": 0, "deposits": 0, "withdrawals": 0})
        pools = defaultdict(lambda: defaultdict(int))
        total = {"deposit_wei": 0, "withdrawal_wei": 0}
        for row in traffic.get(block, []):
            kind = "deposit" if row["is_deposit"] else "withdrawal"
            total[kind + "_wei"] += int(row["amount"])
            if hotkey := owners.get(row["participant"]):
                volume[hotkey][kind + "_wei"] += int(row["amount"])
                volume[hotkey][kind + "s"] += row["count"]
                if row["is_deposit"]:
                    pools[hotkey][row["pool"]] += int(row["amount"])

        # The alpha that all miners shared. Epochs recorded without it take it from the budget they were scored with.
        pool = next((int(n["miner_pool_rao"]) for n in chain.values() if n["miner_pool_rao"] is not None), None)
        if pool is None and used and int(used["alpha_price_wei"]):
            pool = int(used["miner_emission_epoch_wei"]) * 10**9 // int(used["alpha_price_wei"])
        share = next((n["miner_share"] for n in chain.values() if n["miner_share"] is not None), None)
        earned = miner_alpha(chain, pool)
        hotkeys = set(owners.values()) | set(volume) | set(scores or {}) | set(weights or {})
        hotkeys |= {h for h, n in chain.items() if n["incentive"]}
        # The price the epoch was scored with. An epoch that nobody scored shows the average it would be scored with.
        average, priced = averages.get(block, (0, 0))
        if used:
            market_price, price_block = used["alpha_price_wei"], used.get("alpha_price_block")
            priced = used.get("alpha_price_blocks") or 0
        else:
            market_price, price_block = (str(average), block) if priced else (None, None)
        miners = []
        for hotkey in sorted(hotkeys):
            row = (scores or {}).get(hotkey, {})
            neuron = chain.get(hotkey)
            price = market_price or (neuron and neuron["alpha_price_wei"])

            def scored(field):
                return None if scores is None else str(row.get(field, 0))

            miners.append({
                "hotkey": hotkey, "uid": neuron["uid"] if neuron else uids.get(hotkey),
                # Epochs recorded by the indexer keep their own coldkey. Older ones show today's.
                "coldkey": neuron["coldkey"] if neuron else coldkeys.get(hotkey),
                "evm_addresses": sorted(a for a, h in owners.items() if h == hotkey),
                "deposit_pools": {pool: str(amount) for pool, amount in pools[hotkey].items()},
                **{k: str(v) if k.endswith("_wei") else v for k, v in volume[hotkey].items()},
                "gas_reward_wei": scored("gas_reward_wei"), "fee_reward_wei": scored("fee_reward_wei"),
                "relay_reward_wei": scored("relay_reward_wei"), "score_wei": scored("owed_wei"),
                "payout_wei": None if paid is None else str(paid.get(hotkey, 0)),
                "weight": None if weights is None else weights.get(hotkey, 0),
                "incentive": neuron["incentive"] / 65535 if neuron else None,
                "alpha_rao": str(earned[hotkey]) if hotkey in earned else None,
                "alpha_value_wei": str(earned[hotkey] * int(price) // 10**9) if price and hotkey in earned else None,
            })
        pot = fee_pot(used) if used else weighed.get(block, {}).get("protocol_fees_wei")
        epochs.append({
            "epoch_block": block, "epoch_number": block // length, "in_progress": block > anchor,
            "start_block": block - length + 1, "end_time": times.get(block),
            "partial": first is not None and block - length + 1 < first,
            "protocol_fees_wei": None if pot is None else str(int(pot)),
            # An average over `alpha_price_blocks` blocks up to `alpha_price_block`. Zero blocks means that epochs
            # stored before averaging read the price at that one block.
            "alpha_price_wei": market_price, "alpha_price_block": price_block, "alpha_price_blocks": priced,
            "miner_share": share, "miner_alpha_rao": None if pool is None else str(pool),
            **{k: str(v) for k, v in total.items()}, "miners": miners,
        })
    return {"netuid": cfg.netuid, "epoch_blocks": length, "indexed_through": tip,
            "owner_hotkey": owner, "epochs": epochs}


def register(app, connection, settings):
    Db, Config = Depends(connection), Depends(settings)

    async def session_token(db, cfg, authorization: str | None) -> str:
        scheme, _, token = (authorization or "").partition(" ")
        address = scheme == "Bearer" and await db.fetchval(
            "SELECT evm_address FROM admin_sessions WHERE token_hash=$1 AND chain_id=$2 AND expires_at > now()",
            token_hash(token), cfg.chain_id)
        if not address:
            raise HTTPException(401, "The session expired. Verify the wallet again.")
        # A removed admin loses access at once, not when the session ends.
        if not await is_chain_admin(db, cfg, address):
            raise HTTPException(403, "Admin access denied")
        return token

    @app.post("/v1/admin/analytics/challenge", tags=["Administration"], summary="Request a miner analytics challenge")
    async def challenge(body: EvmQuery, db=Db, cfg=Config):
        """Returns a message for a relayer manager admin wallet to sign before opening a session."""
        return await issue_admin_challenge(db, cfg, PURPOSE, body.evm_address)

    @app.post("/v1/admin/analytics/session", tags=["Administration"], summary="Open a miner analytics session")
    async def session(body: EvmSigned, db=Db, cfg=Config):
        """Returns a read-only `session` token that lasts 12 hours."""
        address = await consume_admin_challenge(db, cfg, PURPOSE, body.challenge_id, body.evm_signature)
        token = secrets.token_urlsafe(32)
        await db.execute("DELETE FROM admin_sessions WHERE expires_at <= now()")
        await db.execute(
            "INSERT INTO admin_sessions VALUES ($1, $2, $3, now() + make_interval(hours => $4))",
            token_hash(token), cfg.chain_id, address, SESSION_HOURS)
        return {"session": token}

    @app.post("/v1/admin/analytics/report", tags=["Administration"], summary="Read miner analytics by epoch")
    async def analytics(
        db=Db, cfg=Config, authorization: Annotated[str | None, Header()] = None,
        epochs: Annotated[int, Query(ge=1, le=500)] = 100,
    ):
        """Send `Authorization: Bearer <session>`. Returns volume, scores, payouts, weights and alpha per miner
        for the latest epochs. A null value was never recorded."""
        await session_token(db, cfg, authorization)
        async with db.transaction(isolation="repeatable_read", readonly=True):
            return await report(db, cfg, epochs)

    @app.post("/v1/admin/analytics/logout", tags=["Administration"], summary="End a miner analytics session")
    async def logout(db=Db, cfg=Config, authorization: Annotated[str | None, Header()] = None):
        """Invalidates the token supplied in `Authorization: Bearer <session>`."""
        _, _, token = (authorization or "").partition(" ")
        await db.execute("DELETE FROM admin_sessions WHERE token_hash=$1", token_hash(token))
        return {"ok": True}
