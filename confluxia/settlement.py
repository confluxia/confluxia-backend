"""Reconcile against the local finalized index, including native EVM calls."""


async def reconcile(db, chain_id):
    async with db.transaction():
        await db.execute("""WITH matches AS (
            SELECT j.id,t.tx_hash,t.gas_used,b.block_time,
              CASE WHEN t.sender=j.operator AND t.destination=j.pool AND t.calldata=j.calldata
                AND lower(l.arguments->>'to')=j.recipient
                AND lower(l.arguments->>'relayer')=j.operator
                AND (l.arguments->>'fee')::numeric=j.fee AND j.conflict IS NULL
                AND b.block_time<=j.deadline THEN 'finalized'
                WHEN t.sender=j.operator AND lower(l.arguments->>'to')<>j.recipient THEN 'quarantined'
                ELSE 'uncredited' END AS result,
              (SELECT coalesce(sum((p.arguments->>'amount')::numeric),0) FROM contract_logs p
                WHERE p.chain_id=$1 AND p.tx_hash=t.tx_hash AND p.contract_address=j.manager
                  AND p.event_name='ProtocolFeeAccrued' AND lower(p.arguments->>'source')=j.pool) AS protocol
            FROM relay_jobs j JOIN contract_logs l ON l.chain_id=$1 AND l.contract_address=j.pool
                AND l.event_name='Withdrawal' AND l.arguments->>'nullifierHash'=j.nullifier
            JOIN contract_transactions t USING(chain_id,tx_hash)
            JOIN indexed_blocks b ON b.chain_id=$1 AND b.number=t.block_number
            WHERE j.state='accepted' AND t.successful AND b.block_time>=j.created-interval '30 seconds')
            UPDATE relay_jobs j SET state=m.result,tx=m.tx_hash,settled=m.block_time,
                protocol_fee=m.protocol,gas_used=m.gas_used,calldata=NULL
            FROM matches m WHERE m.id=j.id AND j.state='accepted'""", chain_id)
        await db.execute("""UPDATE relay_operators o SET paused=true WHERE NOT paused AND EXISTS
            (SELECT 1 FROM relay_jobs j WHERE j.manager=o.manager AND j.operator=o.operator
             AND j.state='quarantined')""")
        await db.execute("""UPDATE relay_jobs SET state='expired',calldata=NULL
            WHERE state IN ('quoted','ready','accepted') AND deadline <
            (SELECT block_time FROM indexed_blocks WHERE chain_id=$1 ORDER BY number DESC LIMIT 1)""", chain_id)
