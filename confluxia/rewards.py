"""Collects the inputs of one epoch's rewards from the database. scoring.py has the formula."""
from .scoring import allocate, score

__all__ = ["allocate", "collect_inputs", "fee_percent", "reward_scores"]

TRAFFIC_GAS = """SELECT t.tx_hash AS tx, t.sender AS wallet, t.gas_cost_wei AS amount
    FROM contract_transactions t
    JOIN indexed_blocks b ON b.chain_id=t.chain_id AND b.number=t.block_number
    JOIN miner_addresses m ON m.chain_id=t.chain_id AND m.evm_address=t.sender
    WHERE t.chain_id=$1 AND t.successful AND t.destination = ANY($2::text[])
      AND b.number <= $3 AND b.number > $4
      AND EXISTS (SELECT FROM contract_logs l WHERE l.chain_id=t.chain_id AND l.tx_hash=t.tx_hash
                  AND l.contract_address=t.destination AND l.event_name IN ('Deposit', 'Withdrawal'))
      AND NOT EXISTS (SELECT FROM relay_jobs j WHERE j.tx=t.tx_hash)
    ORDER BY b.number, t.tx_hash"""

# A direct call to a pool withdraws once, so its protocol fee belongs to that withdrawal's recipient.
TRAFFIC_FEES = """SELECT t.tx_hash AS tx, w.arguments->>'to' AS wallet, (f.arguments->>'amount')::numeric AS amount
    FROM contract_transactions t
    JOIN indexed_blocks b ON b.chain_id=t.chain_id AND b.number=t.block_number
    JOIN contract_logs w ON w.chain_id=t.chain_id AND w.tx_hash=t.tx_hash
        AND w.contract_address=t.destination AND w.event_name='Withdrawal'
    JOIN contract_logs f ON f.chain_id=t.chain_id AND f.tx_hash=t.tx_hash
        AND f.contract_address=$3 AND f.event_name='ProtocolFeeAccrued' AND f.arguments->>'source'=t.destination
    JOIN miner_addresses m ON m.chain_id=t.chain_id AND m.evm_address=w.arguments->>'to'
    WHERE t.chain_id=$1 AND t.successful AND t.destination = ANY($2::text[])
      AND b.number <= $4 AND b.number > $5
    ORDER BY b.number, t.tx_hash"""

# Jobs of the private relayer have no miner ('-') and earn no subnet reward.
RELAY_GAS = """SELECT j.tx, j.hotkey, j.operator, j.recipient, t.gas_cost_wei AS amount,
        CASE WHEN s.evidence IS NULL AND s.uid IS NOT NULL THEN s.alpha_rao ELSE 0 END AS alpha_rao
    FROM relay_jobs j
    JOIN relay_operators o USING (manager, operator)
    JOIN contract_transactions t ON t.chain_id=$1 AND t.tx_hash=j.tx
    JOIN indexed_blocks b ON b.chain_id=t.chain_id AND b.number=t.block_number
    JOIN operator_state s ON s.chain_id=$1 AND s.operator=j.operator
    WHERE j.manager=$2 AND NOT o.paused AND j.state='finalized' AND j.hotkey<>'-'
      AND b.number <= $3 AND b.number > $4
    ORDER BY b.number, j.tx"""


# Every user's fee counts toward the total that miners share.
PROTOCOL_FEES = """SELECT l.tx_hash AS tx, (l.arguments->>'amount')::numeric AS amount
    FROM contract_logs l
    JOIN contract_transactions t ON t.chain_id=l.chain_id AND t.tx_hash=l.tx_hash
    JOIN indexed_blocks b ON b.chain_id=t.chain_id AND b.number=t.block_number
    WHERE l.chain_id=$1 AND t.successful AND l.contract_address=$2 AND l.event_name='ProtocolFeeAccrued'
      AND b.number <= $3 AND b.number > $4
    ORDER BY b.number, l.tx_hash"""


async def fee_percent(db, cfg) -> int:
    """The owner's rate for the fee reward, from 100 to 200 percent. The column keeps its old name."""
    value = await db.fetchval("SELECT traffic_percent FROM reward_settings WHERE chain_id=$1", cfg.chain_id)
    return value if value is not None else cfg.fee_reward_percent


def _hex(value):
    return "0x" + bytes(value).hex() if isinstance(value, (bytes, memoryview)) else value


async def collect_inputs(db, cfg, pools, manager, alpha_price_wei, block, start_block) -> dict:
    """Everything scoring.score needs for the blocks after start_block, up to block. Operators are valued at their current stake."""
    links = await db.fetch(
        "SELECT evm_address, hotkey FROM miner_addresses WHERE chain_id=$1 ORDER BY hotkey, evm_address", cfg.chain_id)
    traffic = await db.fetch(TRAFFIC_GAS, cfg.chain_id, pools, block, start_block)
    fees = await db.fetch(TRAFFIC_FEES, cfg.chain_id, pools, manager, block, start_block)
    relays = await db.fetch(RELAY_GAS, cfg.chain_id, manager, block, start_block)
    collected = await db.fetch(PROTOCOL_FEES, cfg.chain_id, manager, block, start_block)
    return {
        "protocol_fees": [{"tx": _hex(r["tx"]), "fee_wei": str(int(r["amount"] or 0))} for r in collected],
        "fee_percent": await fee_percent(db, cfg), "relay_percent": cfg.relay_reward_percent,
        "full_stake_wei": str(int(cfg.relay_full_stake_tao * 10**18)), "alpha_price_wei": str(alpha_price_wei),
        "links": {r["evm_address"]: r["hotkey"] for r in links},
        "traffic": [{"tx": _hex(r["tx"]), "wallet": r["wallet"], "gas_wei": str(int(r["amount"] or 0))} for r in traffic],
        "fees": [{"tx": _hex(r["tx"]), "wallet": r["wallet"], "fee_wei": str(int(r["amount"] or 0))} for r in fees],
        "relays": [{"tx": _hex(r["tx"]), "hotkey": r["hotkey"], "operator": r["operator"], "recipient": r["recipient"],
                    "gas_wei": str(int(r["amount"] or 0)), "alpha_rao": str(int(r["alpha_rao"] or 0))} for r in relays],
    }


async def reward_scores(db, cfg, pools, manager, alpha_price_wei, block, start_block) -> dict[str, dict]:
    """Return amounts per hotkey for the blocks after start_block, up to block."""
    return score(await collect_inputs(db, cfg, pools, manager, alpha_price_wei, block, start_block))
