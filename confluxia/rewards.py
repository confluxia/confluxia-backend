"""What each miner is owed for the last 24 hours, in wei of TAO.

Validators turn these amounts into weights against the subnet's actual miner emission.

Traffic:  (protocol fees + gas of pool transactions from linked wallets) * TRAFFIC_REWARD_PERCENT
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
      AND b.block_time > now() - interval '24 hours'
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
      AND b.block_time > now() - interval '24 hours'
    GROUP BY m.hotkey"""

RELAY_GAS = """SELECT j.hotkey, sum(t.gas_cost_wei) AS amount,
        CASE WHEN s.evidence IS NULL AND s.uid IS NOT NULL THEN s.alpha_rao ELSE 0 END AS alpha_rao
    FROM relay_jobs j
    JOIN relay_operators o USING (manager, operator)
    JOIN contract_transactions t ON t.chain_id=$1 AND t.tx_hash=j.tx
    JOIN operator_state s ON s.chain_id=$1 AND s.operator=j.operator
    WHERE j.manager=$2 AND NOT o.paused AND j.state='finalized' AND j.settled > now() - interval '24 hours'
      AND NOT EXISTS (SELECT FROM miner_addresses m WHERE m.chain_id=$1 AND m.hotkey=j.hotkey
                      AND m.evm_address=j.recipient)
    GROUP BY j.hotkey, j.operator, s.evidence, s.uid, s.alpha_rao"""


async def reward_scores(db, cfg, pools, manager, alpha_price_wei) -> dict[str, dict]:
    """Return amounts per hotkey. Operators are valued at their current stake."""
    rows = defaultdict(lambda: dict.fromkeys(
        ("traffic_fees_wei", "traffic_gas_wei", "traffic_reward_wei", "relay_gas_wei", "relay_reward_wei"), 0))
    for row in await db.fetch(TRAFFIC_GAS, cfg.chain_id, pools):
        rows[row["hotkey"]]["traffic_gas_wei"] = int(row["amount"] or 0)
    for row in await db.fetch(TRAFFIC_FEES, cfg.chain_id, pools, manager):
        rows[row["hotkey"]]["traffic_fees_wei"] = int(row["amount"] or 0)
    full_stake = int(cfg.relay_full_stake_tao * 10**18)
    for row in await db.fetch(RELAY_GAS, cfg.chain_id, manager):
        gas = int(row["amount"] or 0)
        stake = min(full_stake, int(row["alpha_rao"]) * alpha_price_wei // 10**9)
        rows[row["hotkey"]]["relay_gas_wei"] += gas
        rows[row["hotkey"]]["relay_reward_wei"] += gas * cfg.relay_reward_percent * stake // (100 * full_stake)
    for row in rows.values():
        row["traffic_reward_wei"] = (
            (row["traffic_fees_wei"] + row["traffic_gas_wei"]) * cfg.traffic_reward_percent // 100)
        row["owed_wei"] = row["traffic_reward_wei"] + row["relay_reward_wei"]
    return dict(rows)
