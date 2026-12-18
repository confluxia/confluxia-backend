"""What each miner is owed for 24 hours, in wei of TAO, and the weights that pay it.

Each epoch pays a share of the previous 24 hours, so an expensive hour is repaid over the following day
instead of being cut off at one epoch's emission.

Traffic:  (protocol fees + gas of pool transactions from linked wallets) * TRAFFIC_REWARD_PERCENT
Supply:    deposit volume of linked wallets * SUPPLY_REWARD_BPS / 10000
Relaying: gas of finalized relays * RELAY_REWARD_PERCENT * min(1, operator's stake / RELAY_FULL_STAKE_TAO)

Only money that leaves the miner counts. Relay fees paid by a miner are left out because they go to
another miner, so one person with two hotkeys could collect a reward on them at no cost. Gas counts
at the block's base fee for the same reason: an inflated gas price is not extra traffic.
"""
from collections import defaultdict

TRAFFIC_GAS = """SELECT m.hotkey, sum(t.gas_cost_wei) AS amount
    FROM contract_transactions t
    JOIN indexed_blocks b ON b.chain_id=t.chain_id AND b.number=t.block_number
    JOIN miner_addresses m ON m.chain_id=t.chain_id AND m.evm_address=t.sender
    WHERE t.chain_id=$1 AND t.successful AND t.destination = ANY($2::text[])
      AND b.number <= $3 AND b.block_time > $4::timestamptz - interval '24 hours'
      AND EXISTS (SELECT FROM contract_logs l WHERE l.chain_id=t.chain_id AND l.tx_hash=t.tx_hash
                  AND l.contract_address=t.destination AND l.event_name IN ('Deposit', 'Withdrawal'))
      AND NOT EXISTS (SELECT FROM relay_jobs j WHERE j.tx=t.tx_hash)
    GROUP BY m.hotkey"""

# A direct call to a pool withdraws once, so its protocol fee belongs to that withdrawal's recipient.
TRAFFIC_FEES = """SELECT m.hotkey, sum((f.arguments->>'amount')::numeric) AS amount
    FROM contract_transactions t
    JOIN indexed_blocks b ON b.chain_id=t.chain_id AND b.number=t.block_number
    JOIN contract_logs w ON w.chain_id=t.chain_id AND w.tx_hash=t.tx_hash
        AND w.contract_address=t.destination AND w.event_name='Withdrawal'
    JOIN contract_logs f ON f.chain_id=t.chain_id AND f.tx_hash=t.tx_hash
        AND f.contract_address=$3 AND f.event_name='ProtocolFeeAccrued' AND f.arguments->>'source'=t.destination
    JOIN miner_addresses m ON m.chain_id=t.chain_id AND m.evm_address=w.arguments->>'to'
    WHERE t.chain_id=$1 AND t.successful AND t.destination = ANY($2::text[])
      AND b.number <= $4 AND b.block_time > $5::timestamptz - interval '24 hours'
    GROUP BY m.hotkey"""

# Deposits of every EVM address linked to the hotkey count, so a miner may link as many as it likes (1:N).
SUPPLY_VOLUME = """SELECT m.hotkey, sum(e.amount_wei) AS amount
    FROM volume_events e
    JOIN miner_addresses m ON m.chain_id=e.chain_id AND m.evm_address=e.participant
    WHERE e.chain_id=$1 AND e.is_deposit
      AND e.block_time <= $2::timestamptz AND e.block_time > $2::timestamptz - interval '24 hours'
    GROUP BY m.hotkey"""

RELAY_GAS = """SELECT j.hotkey, sum(t.gas_cost_wei) AS amount,
        CASE WHEN s.evidence IS NULL AND s.uid IS NOT NULL THEN s.alpha_rao ELSE 0 END AS alpha_rao
    FROM relay_jobs j
    JOIN relay_operators o USING (manager, operator)
    JOIN contract_transactions t ON t.chain_id=$1 AND t.tx_hash=j.tx
    JOIN indexed_blocks b ON b.chain_id=t.chain_id AND b.number=t.block_number
    JOIN operator_state s ON s.chain_id=$1 AND s.operator=j.operator
    WHERE j.manager=$2 AND NOT o.paused AND j.state='finalized'
      AND b.number <= $3 AND b.block_time > $4::timestamptz - interval '24 hours'
      AND NOT EXISTS (SELECT FROM miner_addresses m WHERE m.chain_id=$1 AND m.hotkey=j.hotkey
                      AND m.evm_address=j.recipient)
    GROUP BY j.hotkey, j.operator, s.evidence, s.uid, s.alpha_rao"""


async def reward_scores(db, cfg, pools, manager, alpha_price_wei, block, block_time) -> dict[str, dict]:
    """Return amounts per hotkey for the 24 hours that end at a block. Operators are valued at their current stake."""
    rows = defaultdict(lambda: dict.fromkeys(
        ("traffic_fees_wei", "traffic_gas_wei", "traffic_reward_wei", "supply_volume_wei", "supply_reward_wei",
         "relay_gas_wei", "relay_reward_wei"), 0))
    for row in await db.fetch(TRAFFIC_GAS, cfg.chain_id, pools, block, block_time):
        rows[row["hotkey"]]["traffic_gas_wei"] = int(row["amount"] or 0)
    for row in await db.fetch(TRAFFIC_FEES, cfg.chain_id, pools, manager, block, block_time):
        rows[row["hotkey"]]["traffic_fees_wei"] = int(row["amount"] or 0)
    for row in await db.fetch(SUPPLY_VOLUME, cfg.chain_id, block_time):
        rows[row["hotkey"]]["supply_volume_wei"] = int(row["amount"] or 0)
    full_stake = int(cfg.relay_full_stake_tao * 10**18)
    for row in await db.fetch(RELAY_GAS, cfg.chain_id, manager, block, block_time):
        gas = int(row["amount"] or 0)
        stake = min(full_stake, int(row["alpha_rao"]) * alpha_price_wei // 10**9)
        rows[row["hotkey"]]["relay_gas_wei"] += gas
        rows[row["hotkey"]]["relay_reward_wei"] += gas * cfg.relay_reward_percent * stake // (100 * full_stake)
    for row in rows.values():
        row["traffic_reward_wei"] = (
            (row["traffic_fees_wei"] + row["traffic_gas_wei"]) * cfg.traffic_reward_percent // 100)
        row["supply_reward_wei"] = row["supply_volume_wei"] * cfg.supply_reward_bps // 10_000
        row["owed_wei"] = row["traffic_reward_wei"] + row["supply_reward_wei"] + row["relay_reward_wei"]
    return dict(rows)


def allocate(owed: dict[str, int], registered, owner: str, budget: int) -> dict[str, float]:
    """Weights, adding up to 1, that pay each registered miner what it is owed for the budget's period.

    The subnet owner takes what is left, which the chain burns or recycles. If the budget is too small,
    every miner gets the same fraction.
    """
    payable = {hotkey: amount for hotkey, amount in owed.items() if hotkey in registered and amount > 0}
    total = max(budget, sum(payable.values()))
    weights = {hotkey: amount / total for hotkey, amount in payable.items()}
    rest = total - sum(payable.values())
    if rest:
        weights[owner] = weights.get(owner, 0) + rest / total
    return weights
