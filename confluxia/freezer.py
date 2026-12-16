"""Optional, isolated signer. Requires two operator signatures and a finalized withdrawal."""
import asyncio
import logging
from pathlib import Path

import asyncpg
from eth_abi import decode
from eth_account import Account
from eth_account.messages import encode_defunct
from eth_utils import keccak, to_checksum_address
from web3.exceptions import ContractLogicError, TransactionNotFound

from .config import Settings
from .indexer import open_rpc
from .relay import calldata, head, message, pools, read


def evidence(job, cfg):
    if (job['pool'] not in pools(cfg.contracts_file) or not job['conflict_recipient']
            or job['recipient'] == job['conflict_recipient']):
        return None
    signatures = []
    for field, sig in [('recipient', 'acceptance'), ('conflict_recipient', 'conflict')]:
        signed = encode_defunct(text=message(job, job[field], cfg.chain_id))
        if Account.recover_message(signed, signature=job[sig]).lower() != job['operator']:
            return None
        signatures.append(bytes.fromhex(job[sig][2:]))
    return keccak(job['id'].bytes + job['tx'] + b''.join(signatures))


def confirms(job, receipt):
    if receipt['status'] != 1 or receipt['from'].lower() != job['operator'] or (
            receipt['to'] or '').lower() != job['pool']:
        return False
    for log in receipt['logs']:
        topics = log['topics']
        if (log['address'].lower() != job['pool'] or len(topics) != 2 or
                topics[0] != keccak(text='Withdrawal(address,bytes32,address,uint256)')):
            continue
        recipient, nullifier, fee = decode(['address', 'bytes32', 'uint256'], log['data'])
        if '0x'+nullifier.hex() == job['nullifier'] and recipient == job['conflict_recipient']:
            return True
    return False


async def process(db, w, signer, cfg):
    manager = cfg.relay_manager.lower()
    block = await head(w, cfg.chain_id)
    if (await read(w, block, manager, 'NETUID()') != cfg.netuid or
            not await read(w, block, manager, 'hasRole(bytes32,address)',
                           keccak(text='FREEZER_ROLE'), signer.address, types=('bool',))):
        raise RuntimeError('Unexpected role or subnet')
    jobs = await db.fetch("""SELECT * FROM relay_jobs WHERE manager=$1 AND state='quarantined'
        AND conflict IS NOT NULL AND NOT freeze_finalized ORDER BY created""", manager)
    for job in jobs:
        case = evidence(job, cfg)
        if not case:
            continue
        op = job['operator']
        if await read(w, block, manager, 'usedEvidence(bytes32)', case, types=('bool',)):
            await db.execute('UPDATE relay_jobs SET freeze_finalized=true WHERE id=$1', job['id'])
            continue
        if job['freeze_tx']:
            # Never blindly retry a pending, dropped or reverted freeze.
            continue
        try:
            receipt = await w.eth.get_transaction_receipt(job['tx'])
        except TransactionNotFound:
            continue
        if receipt.blockNumber > block or not confirms(job, receipt):
            continue
        if (await w.eth.get_block(receipt.blockNumber)).hash != receipt.blockHash:
            continue
        tx = dict(to=to_checksum_address(manager), chainId=cfg.chain_id, value=0,
                  data=calldata('freeze(address,bytes32)', op, case),
                  nonce=await w.eth.get_transaction_count(signer.address, 'pending'),
                  gasPrice=await w.eth.gas_price)
        try:
            tx['gas'] = await w.eth.estimate_gas({**tx, 'from': signer.address})
        except ContractLogicError:
            # The operator is already frozen, has left, or cannot be frozen again yet. Other cases must not wait.
            logging.warning('The manager rejects a freeze for job %s. Retrying later', job['id'])
            continue
        if tx['gas'] > 300000 or tx['gas'] * tx['gasPrice'] > 10**16:
            raise RuntimeError('Freeze gas cap exceeded')
        signed = signer.sign_transaction(tx)
        await db.execute('UPDATE relay_jobs SET freeze_tx=$2 WHERE id=$1', job['id'], signed.hash)
        await w.eth.send_raw_transaction(signed.raw_transaction)
        return


async def main():
    cfg = Settings()
    if not cfg.relay_manager:
        raise RuntimeError('Missing RELAY_MANAGER')
    signer = Account.from_key(Path('/run/secrets/relay_freezer').read_text().strip())
    db = await asyncpg.connect(cfg.database_url)
    try:
        if not await db.fetchval('SELECT pg_try_advisory_lock(945727)'):
            raise RuntimeError('Freezer already active')
        async with open_rpc(cfg.rpc_url) as w:
            while True:
                try:
                    await process(db, w, signer, cfg)
                except Exception as exc:
                    logging.error('Freeze reconciliation failed (%s)', type(exc).__name__)
                await asyncio.sleep(15)
    finally:
        await db.close()


if __name__ == '__main__':
    asyncio.run(main())
