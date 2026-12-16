import json

from fastapi import HTTPException


def hex_string(value):
    return None if value is None else "0x" + value.hex()


async def activity_page(connection, chain_id, limit, cursor, contract, sender, tx_hash=None):
    params = [chain_id, limit + 1]
    filters = ["t.chain_id = $1"]
    if cursor:
        try:
            height, position, digest = cursor.split(":")
            height, position, digest = int(height), int(position), bytes.fromhex(digest)
            if not (0 <= height < 2**63 and 0 <= position < 2**31 and len(digest) == 32):
                raise ValueError
        except ValueError:
            raise HTTPException(422, "Invalid activity cursor") from None
        params.extend([height, position, digest])
        filters.append("(t.block_number, t.tx_index, t.tx_hash) < ($3, $4, $5)")
    if tx_hash:
        params.append(tx_hash)
        filters.append(f"t.tx_hash = ${len(params)}")
    if sender:
        params.append(sender.lower())
        filters.append(f"t.sender = ${len(params)}")
    if contract:
        params.append(contract.lower())
        slot = f"${len(params)}"
        filters.append(f"""(t.destination = {slot} OR t.created_contract = {slot}
            OR EXISTS (SELECT FROM contract_logs l WHERE l.chain_id = t.chain_id
            AND l.tx_hash = t.tx_hash AND l.contract_address = {slot}))""")

    rows = await connection.fetch(f"""
        WITH page AS MATERIALIZED (
            SELECT t.* FROM contract_transactions t WHERE {' AND '.join(filters)}
            ORDER BY block_number DESC, tx_index DESC, tx_hash DESC LIMIT $2
        )
        SELECT p.*, b.block_time, b.hash AS evm_block_hash,
            (SELECT json_agg(json_build_object(
                'index', l.log_index, 'contract', l.contract_address,
                'name', l.event_name, 'arguments', l.arguments,
                'data', '0x' || encode(l.data, 'hex'),
                'topics', ARRAY(SELECT '0x' || encode(topic, 'hex') FROM unnest(l.topics) topic)
            ) ORDER BY l.log_index) FROM contract_logs l
            WHERE l.chain_id = p.chain_id AND l.tx_hash = p.tx_hash) AS events
        FROM page p JOIN indexed_blocks b ON b.chain_id = p.chain_id AND b.number = p.block_number
        ORDER BY p.block_number DESC, p.tx_index DESC, p.tx_hash DESC
    """, *params)
    items = []
    for row in rows[:limit]:
        item = dict(row)
        item["source"] = "native" if row["native_block_hash"] else "ethereum"
        for key in ("tx_hash", "evm_block_hash", "native_block_hash", "selector", "calldata"):
            item[key] = hex_string(row[key])
        item["value_wei"] = str(int(row["value_wei"]))
        item["arguments"] = json.loads(row["arguments"] or "null")
        item["events"] = json.loads(row["events"] or "[]")
        items.append(item)
    next_cursor = None
    if len(rows) > limit:
        last = rows[limit - 1]
        next_cursor = f"{last['block_number']}:{last['tx_index']}:{last['tx_hash'].hex()}"
    return {"items": items, "next_cursor": next_cursor}
