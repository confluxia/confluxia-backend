import json

from fastapi import HTTPException


def hex_string(value):
    return None if value is None else "0x" + value.hex()


async def activity_page(connection, chain_id, limit, cursor=None, *, method=None, caller=None,
                        pool=None, recipient=None, block_number=None, tx_hash=None):
    params = [chain_id, limit + 1]
    filters = ["t.chain_id = $1"]

    def bind(value):
        params.append(value)
        return f"${len(params)}"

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
    if tx_hash is not None:
        filters.append(f"t.tx_hash = {bind(tx_hash)}")
    if block_number is not None:
        filters.append(f"t.block_number = {bind(block_number)}")
    if caller:
        filters.append(f"t.sender = {bind(caller.lower())}")

    pool_slot = bind(pool.lower()) if pool else None
    if method in ("deposit", "withdraw"):
        # Direct calls include reverted attempts. A proxy call can only be identified
        # by a pool event. Match the pool and recipient on the same event in a batch.
        direct = [f"t.method = {bind(method)}"]
        event = ["v.chain_id = t.chain_id", "v.tx_hash = t.tx_hash",
                 "v.is_deposit" if method == "deposit" else "NOT v.is_deposit"]
        if pool_slot:
            direct.append(f"t.destination = {pool_slot}")
            event.append(f"l.contract_address = {pool_slot}")
        if recipient:
            address = bind(recipient.lower())
            direct.append(f"t.arguments->>'_recipient' = {address}")
            event.append(f"v.participant = {address}")
        filters.append(f"""(({' AND '.join(direct)}) OR EXISTS (
            SELECT FROM volume_events v JOIN contract_logs l USING (chain_id, tx_hash, log_index)
            WHERE {' AND '.join(event)}))""")
    else:
        if method:
            filters.append(f"t.method = {bind(method)}")
        if pool_slot:
            filters.append(f"""(t.destination = {pool_slot} OR t.created_contract = {pool_slot}
                OR EXISTS (SELECT FROM contract_logs l WHERE l.chain_id = t.chain_id
                AND l.tx_hash = t.tx_hash AND l.contract_address = {pool_slot}))""")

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
