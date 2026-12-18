"""What each miner is owed for one epoch, in wei of TAO, and the weights that pay it.

Gas reward:  gas of pool deposits and withdrawals from linked wallets * the owner's percentage (100-200, default 150)
Relaying:    gas of finalized relays * RELAY_REWARD_PERCENT * min(1, operator's stake / RELAY_FULL_STAKE_TAO)
Total:       gas reward + relaying

Protocol fees are tracked for information only. They earn nothing for now.

An epoch lasts Tempo blocks. The window is the blocks after the previous epoch's block, up to and
including this epoch's block.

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
      AND b.number <= $3 AND b.number > $4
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
      AND b.number <= $4 AND b.number > $5
    GROUP BY m.hotkey"""

RELAY_GAS = """SELECT j.hotkey, sum(t.gas_cost_wei) AS amount,
        CASE WHEN s.evidence IS NULL AND s.uid IS NOT NULL THEN s.alpha_rao ELSE 0 END AS alpha_rao
    FROM relay_jobs j
    JOIN relay_operators o USING (manager, operator)
    JOIN contract_transactions t ON t.chain_id=$1 AND t.tx_hash=j.tx
    JOIN indexed_blocks b ON b.chain_id=t.chain_id AND b.number=t.block_number
    JOIN operator_state s ON s.chain_id=$1 AND s.operator=j.operator
    WHERE j.manager=$2 AND NOT o.paused AND j.state='finalized'
      AND b.number <= $3 AND b.number > $4
      AND NOT EXISTS (SELECT FROM miner_addresses m WHERE m.chain_id=$1 AND m.hotkey=j.hotkey
                      AND m.evm_address=j.recipient)
    GROUP BY j.hotkey, j.operator, s.evidence, s.uid, s.alpha_rao"""


async def fee_percent(db, cfg) -> int:
    """The owner's rate for the fee reward, from 100 to 200 percent. The column keeps its old name."""
    value = await db.fetchval("SELECT traffic_percent FROM reward_settings WHERE chain_id=$1", cfg.chain_id)
    return value if value is not None else cfg.fee_reward_percent


async def reward_scores(db, cfg, pools, manager, alpha_price_wei, block, start_block) -> dict[str, dict]:
    """Return amounts per hotkey for the blocks after start_block, up to block. Operators are valued at their current stake."""
    percent = await fee_percent(db, cfg)
    rows = defaultdict(lambda: dict.fromkeys(
        ("traffic_fees_wei", "traffic_gas_wei", "gas_reward_wei", "fee_reward_wei", "traffic_reward_wei",
         "relay_gas_wei", "relay_reward_wei"), 0))
    for row in await db.fetch(TRAFFIC_GAS, cfg.chain_id, pools, block, start_block):
        rows[row["hotkey"]]["traffic_gas_wei"] = int(row["amount"] or 0)
    for row in await db.fetch(TRAFFIC_FEES, cfg.chain_id, pools, manager, block, start_block):
        rows[row["hotkey"]]["traffic_fees_wei"] = int(row["amount"] or 0)
    full_stake = int(cfg.relay_full_stake_tao * 10**18)
    for row in await db.fetch(RELAY_GAS, cfg.chain_id, manager, block, start_block):
        gas = int(row["amount"] or 0)
        stake = min(full_stake, int(row["alpha_rao"]) * alpha_price_wei // 10**9)
        rows[row["hotkey"]]["relay_gas_wei"] += gas
        rows[row["hotkey"]]["relay_reward_wei"] += gas * cfg.relay_reward_percent * stake // (100 * full_stake)
    for row in rows.values():
        row["gas_reward_wei"] = row["traffic_gas_wei"]
        row["fee_reward_wei"] = row["traffic_fees_wei"] * percent // 100
        row["traffic_reward_wei"] = row["gas_reward_wei"] + row["fee_reward_wei"]
        row["owed_wei"] = row["traffic_reward_wei"] + row["relay_reward_wei"]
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
