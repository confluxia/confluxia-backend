"""Relay queue for the configured chain and subnet. Nothing here holds a transaction signing key."""
import hashlib
import secrets
import time
from functools import lru_cache
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

import asyncpg
from eth_abi import decode
from eth_account import Account
from eth_account.messages import encode_defunct
from eth_utils import keccak, to_checksum_address
from fastapi import Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from web3.exceptions import ContractLogicError

from .abi import calldata
from .auth import (AdminPurpose, SignedAttachment, SignedChallenge, consume_admin_challenge, consume_challenge,
                   consume_evm_challenge, issue_admin_challenge, issue_evm_challenge)
from .config import EvmAddress, hotkey_public_key, load_contracts
from .indexer import open_rpc
from .views import load_state

WITHDRAW = 'withdraw(bytes,bytes32,bytes32,address,address,uint256,uint256)'
BPS = 5


class Quote(BaseModel):
    model_config = ConfigDict(extra='forbid')
    pool: EvmAddress
    recipient: EvmAddress
    operator: EvmAddress | None = None  # The relayer the user chose. Without it one is picked.


class Ticket(BaseModel):
    model_config = ConfigDict(extra='forbid')
    token: str = Field(pattern=r'^[a-f0-9]{64}$')


class Proof(Ticket):
    proof: str = Field(pattern=r'^0x[a-fA-F0-9]{512}$')
    root: str = Field(pattern=r'^0x[a-fA-F0-9]{64}$')
    nullifier: str = Field(pattern=r'^0x[a-fA-F0-9]{64}$')


class Acceptance(BaseModel):
    id: UUID
    recipient: EvmAddress
    signature: str = Field(pattern=r'^0x[a-fA-F0-9]{130}$')


@lru_cache
def pools(path: Path):
    return frozenset(k for k, v in load_contracts(path)[0].items() if v.trading_pool)


def ticket(token):
    return hashlib.sha256(token.encode()).digest()


def message(job, recipient, chain_id):
    return '|'.join(('Confluxia relay v1', str(chain_id), job['manager'], str(job['id']), job['pool'],
                     job['nullifier'], recipient.lower(), job['operator'], str(int(job['fee'])),
                     str(int(job['deadline'].timestamp())), job['digest'].hex()))


def check(ok, detail='Relay unavailable', status=409):
    if not ok:
        raise HTTPException(status, detail)


async def head(w, chain_id):
    check(await w.eth.chain_id == chain_id, status=503)
    block = await w.eth.get_block('finalized')
    check(-30 <= time.time() - block.timestamp <= 120, 'Stale chain', 503)
    return block.number


async def read(w, block, address, sig, *args, types=('uint256',)):
    raw = await w.eth.call({'to': to_checksum_address(address), 'data': calldata(sig, *args)}, block)
    return decode(types, raw)[0]


async def current_manager(db, cfg):
    """Confirm that the indexer is following this manager and its stored state is recent."""
    state = await load_state(db, cfg.chain_id, 'manager', fresh=True)
    check(state['address'] == cfg.relay_manager.lower() and state['netuid'] == cfg.netuid,
          'Incorrect relayer manager', 503)


async def available(db, chain_id, manager, operator):
    """Unreserved collateral at the latest indexed block, or -1 if unregistered or without usable stake."""
    capacity = await db.fetchval("""SELECT capacity_wei FROM operator_state
        WHERE chain_id=$1 AND operator=$2 AND uid IS NOT NULL""", chain_id, operator)
    if not capacity:
        return -1
    reserved = await db.fetchval("""SELECT coalesce(sum(amount),0) FROM relay_jobs
        WHERE manager=$1 AND operator=$2 AND state IN ('quoted','ready','accepted')
        """, manager, operator)
    return int(capacity) - int(reserved)


async def relaying_open(db, chain_id):
    """False once an admin has switched relaying off for all miners."""
    return await db.fetchval('SELECT enabled FROM relay_settings WHERE chain_id=$1', chain_id) is not False


async def relay_mode(db, chain_id):
    """('private', our relayer's address or None) or ('public', ...). Private until an admin says otherwise."""
    row = await db.fetchrow('SELECT mode, private_relayer FROM relay_settings WHERE chain_id=$1', chain_id)
    return (row['mode'], row['private_relayer']) if row else ('private', None)


async def relayer_enabled(db, chain_id, hotkey):
    return await relaying_open(db, chain_id) and bool(await db.fetchval(
        'SELECT relayer_enabled FROM miner_settings WHERE chain_id=$1 AND hotkey=$2', chain_id, hotkey))


async def fresh(db, chain_id):
    check(await db.fetchval("""SELECT block_time > now()-interval '120 seconds'
        FROM indexed_blocks WHERE chain_id=$1 ORDER BY number DESC LIMIT 1""", chain_id), 'Indexer behind', 503)


def register(app, connection, settings):
    def enabled(cfg=Depends(settings)):
        check(cfg.relay_manager, 'Relays disabled', 503)
        return cfg

    class AdminChallenge(BaseModel):
        model_config = ConfigDict(extra='forbid')
        evm_address: EvmAddress
        enabled: bool

    class AdminSigned(BaseModel):
        model_config = ConfigDict(extra='forbid')
        challenge_id: UUID
        evm_signature: str = Field(pattern=r'^0x[a-fA-F0-9]{130}$')

    class ModeChallenge(BaseModel):
        model_config = ConfigDict(extra='forbid')
        evm_address: EvmAddress
        mode: Literal['private', 'public']
        private_relayer: EvmAddress | None = None

    class ModeSigned(AdminSigned):
        mode: Literal['private', 'public']
        private_relayer: EvmAddress | None = None

    class PrivateChallenge(BaseModel):
        model_config = ConfigDict(extra='forbid')
        evm_address: EvmAddress

    class PercentChallenge(BaseModel):
        model_config = ConfigDict(extra='forbid')
        evm_address: EvmAddress
        percent: int = Field(ge=100, le=200)

    class PercentSigned(AdminSigned):
        percent: int = Field(ge=100, le=200)

    class ValidatorChange(BaseModel):
        model_config = ConfigDict(extra='forbid')
        hotkey: str = Field(pattern=r'^5[1-9A-HJ-NP-Za-km-z]{47}$')
        add: bool

    class ValidatorChallenge(ValidatorChange):
        evm_address: EvmAddress

    class ValidatorSigned(AdminSigned, ValidatorChange):
        pass

    def check_hotkey(hotkey):
        try:
            hotkey_public_key(hotkey)
        except ValueError:
            raise HTTPException(422, 'Use a Bittensor SS58 address') from None

    def validator_purpose(body):
        return f"admin_validator_{'add' if body.add else 'remove'}_{body.hotkey}"

    @app.get("/v1/validators", tags=["Protocol & subnet"], summary="Get validator access settings")
    async def validators(db=Depends(connection), cfg=Depends(settings)):
        """Lists configured and admin-added hotkeys and the `permit_access` flag. Hotkeys admitted by permit
        alone are not enumerated."""
        added = await db.fetch('SELECT hotkey, added_at FROM validator_hotkeys WHERE chain_id=$1 ORDER BY added_at',
                               cfg.chain_id)
        return dict(configured=sorted(cfg.validator_hotkeys), added=[dict(row) for row in added],
                    permit_access=cfg.validator_permit_access)

    @app.post(
        "/v1/admin/validators/challenge", tags=["Administration"],
        summary="Request a validator access challenge",
    )
    async def validator_challenge(body: ValidatorChallenge, db=Depends(connection), cfg=Depends(settings)):
        """Specify the validator hotkey and whether to add or remove it.
        Sign the returned message for `POST /v1/admin/validators/change`."""
        check_hotkey(body.hotkey)
        return await issue_admin_challenge(db, cfg, validator_purpose(body), body.evm_address)

    @app.post(
        "/v1/admin/validators/change", tags=["Administration"],
        summary="Add or remove a validator allowlist entry",
    )
    async def validator_change(body: ValidatorSigned, db=Depends(connection), cfg=Depends(settings)):
        """Updates the database allowlist immediately. Environment settings and validator permit access remain
        independent."""
        check_hotkey(body.hotkey)
        async with db.transaction():
            admin = await consume_admin_challenge(db, cfg, validator_purpose(body), body.challenge_id, body.evm_signature)
            if body.add:
                await db.execute("""INSERT INTO validator_hotkeys(chain_id,hotkey,added_by) VALUES($1,$2,$3)
                    ON CONFLICT DO NOTHING""", cfg.chain_id, body.hotkey, admin)
            else:
                await db.execute('DELETE FROM validator_hotkeys WHERE chain_id=$1 AND hotkey=$2', cfg.chain_id, body.hotkey)
        return await validators(db, cfg)

    @app.get("/v1/rewards", tags=["Protocol & subnet"], summary="Get the withdrawal fee reward multiplier")
    async def rewards_config(db=Depends(connection), cfg=Depends(settings)):
        """Returns `fee_reward_percent` and its allowed range. This percentage applies to protocol fees on
        withdrawals to linked wallets. Direct transaction gas is scored separately."""
        from .rewards import fee_percent
        return dict(fee_reward_percent=await fee_percent(db, cfg), min_percent=100, max_percent=200)

    # The percentage is part of the purpose, which the signed message names, so a signature fixes the value.
    @app.post("/v1/admin/rewards/challenge", tags=["Administration"], summary="Request a fee reward challenge")
    async def percent_challenge(body: PercentChallenge, db=Depends(connection), cfg=Depends(settings)):
        """Specify the new withdrawal fee reward percentage.
        Sign the returned message for `POST /v1/admin/rewards/percent`."""
        return await issue_admin_challenge(db, cfg, f'admin_fee_percent_{body.percent}', body.evm_address)

    @app.post(
        "/v1/admin/rewards/percent", tags=["Administration"],
        summary="Set the withdrawal fee reward multiplier",
    )
    async def set_percent(body: PercentSigned, db=Depends(connection), cfg=Depends(settings)):
        """Sets the multiplier for eligible protocol fees to 100–200 percent. This does not change the fee
        charged to users or the direct gas reward."""
        async with db.transaction():
            admin = await consume_admin_challenge(db, cfg, f'admin_fee_percent_{body.percent}',
                                                  body.challenge_id, body.evm_signature)
            await db.execute("""INSERT INTO reward_settings(chain_id,traffic_percent,updated_by) VALUES($1,$2,$3)
                ON CONFLICT(chain_id) DO UPDATE SET traffic_percent=$2,updated_by=$3,updated_at=now()""",
                             cfg.chain_id, body.percent, admin)
        return dict(fee_reward_percent=body.percent)

    @app.post(
        "/v1/admin/relaying/challenge", tags=["Administration"],
        summary="Request a public relaying switch challenge",
    )
    async def admin_challenge(body: AdminChallenge, db=Depends(connection), cfg=Depends(settings)):
        """Set `enabled` to match the intended enable or disable action and sign the returned message."""
        purpose: AdminPurpose = 'admin_enable_relaying' if body.enabled else 'admin_disable_relaying'
        return await issue_admin_challenge(db, cfg, purpose, body.evm_address)

    async def admin_switch(body, cfg, db, value):
        purpose: AdminPurpose = 'admin_enable_relaying' if value else 'admin_disable_relaying'
        async with db.transaction():
            admin = await consume_admin_challenge(db, cfg, purpose, body.challenge_id, body.evm_signature)
            await db.execute("""INSERT INTO relay_settings(chain_id,enabled,updated_by) VALUES($1,$2,$3)
                ON CONFLICT(chain_id) DO UPDATE SET enabled=$2,updated_by=$3,updated_at=now()""",
                             cfg.chain_id, value, admin)
        return dict(relaying_enabled=value)

    @app.post(
        "/v1/admin/relaying/enable", tags=["Administration"],
        summary="Enable public relaying across miners",
    )
    async def admin_enable(body: AdminSigned, db=Depends(connection), cfg=Depends(settings)):
        """Allows opted-in miners to relay when the service is in public mode. Does not change the selected
        mode."""
        return await admin_switch(body, cfg, db, True)

    @app.post(
        "/v1/admin/relaying/disable", tags=["Administration"],
        summary="Disable public relaying across miners",
    )
    async def admin_disable(body: AdminSigned, db=Depends(connection), cfg=Depends(settings)):
        """Stops new public assignments. Private mode and settlement of accepted jobs are unaffected."""
        return await admin_switch(body, cfg, db, False)

    @app.get("/v1/relay", tags=["Relayed withdrawals"], summary="Check relay availability and fees")
    async def info(db=Depends(connection), cfg=Depends(settings)):
        """Returns the mode and fee in basis points. `configured` indicates a relay manager, `open` is the
        miner switch and `enabled` reflects the selected mode. Check `private_online` separately in private
        mode."""
        open_ = await relaying_open(db, cfg.chain_id)
        mode, ours = await relay_mode(db, cfg.chain_id)
        online = mode == 'private' and bool(await db.fetchval(
            """SELECT 1 FROM relay_operators WHERE manager=$1 AND operator=$2 AND NOT paused
               AND seen>now()-interval '30 seconds'""", (cfg.relay_manager or '').lower(), ours))
        # The on/off switch is for the miners' relayers. Private relaying works while an address is set.
        enabled_ = bool(cfg.relay_manager) and (bool(ours) if mode == 'private' else open_)
        return dict(enabled=enabled_, configured=bool(cfg.relay_manager), open=open_,
                    netuid=cfg.netuid, fee_bps=BPS, mode=mode, private_relayer=ours, private_online=online)

    def mode_purpose(body):
        return f"admin_relay_mode_{body.mode}_{(body.private_relayer or '-').lower()}"

    @app.post(
        "/v1/admin/relaying/mode/challenge", tags=["Administration"],
        summary="Request a relay mode challenge",
    )
    async def mode_challenge(body: ModeChallenge, db=Depends(connection), cfg=Depends(settings)):
        """Choose `public` or `private`. Private mode requires `private_relayer`. Sign the returned message for
        `POST /v1/admin/relaying/mode`."""
        check(body.mode == 'public' or body.private_relayer, 'Private mode needs a relayer address', 422)
        return await issue_admin_challenge(db, cfg, mode_purpose(body), body.evm_address)

    @app.post("/v1/admin/relaying/mode", tags=["Administration"], summary="Select public or private relaying")
    async def set_mode(body: ModeSigned, db=Depends(connection), cfg=Depends(settings)):
        """Selects staked miner operators or the designated private relayer. The public relaying switch is
        managed separately."""
        address = body.private_relayer and body.private_relayer.lower()
        async with db.transaction():
            admin = await consume_admin_challenge(db, cfg, mode_purpose(body), body.challenge_id, body.evm_signature)
            await db.execute("""INSERT INTO relay_settings(chain_id,mode,private_relayer,updated_by) VALUES($1,$2,$3,$4)
                ON CONFLICT(chain_id) DO UPDATE SET mode=$2,private_relayer=coalesce($3,relay_settings.private_relayer),
                updated_by=$4,updated_at=now()""", cfg.chain_id, body.mode, address, admin)
        mode, ours = await relay_mode(db, cfg.chain_id)
        return dict(mode=mode, private_relayer=ours)

    @app.get("/v1/relay/totals", tags=["Analytics"], summary="Get 24-hour relay totals")
    async def totals(db=Depends(connection), cfg=Depends(enabled)):
        """Counts jobs finalized in the last 24 hours and sums their volume, relayer fees and protocol fees in
        wei. Requires a configured relay manager and a current index."""
        await fresh(db, cfg.chain_id)
        row = await db.fetchrow("""SELECT count(*) AS jobs, coalesce(sum(amount),0)::text AS volume,
            coalesce(sum(fee),0)::text AS relay, coalesce(sum(protocol_fee),0)::text AS protocol
            FROM relay_jobs WHERE manager=$1 AND state='finalized' AND settled>now()-interval '24 hours'""",
                                cfg.relay_manager.lower())
        return dict(netuid=cfg.netuid, **row)

    async def switch(body, cfg, db, purpose, value):
        hotkey = (await consume_challenge(db, cfg, purpose, body))['hotkey']
        await db.execute("""INSERT INTO miner_settings(chain_id,hotkey,relayer_enabled) VALUES($1,$2,$3)
            ON CONFLICT(chain_id,hotkey) DO UPDATE SET relayer_enabled=$3,updated_at=now()""",
                         cfg.chain_id, hotkey, value)
        return dict(hotkey=hotkey, relayer_enabled=value)

    @app.post("/v1/miner/relayer/enable", tags=["Miner accounts"], summary="Opt a miner into public relaying")
    async def enable_relayer(body: SignedChallenge, db=Depends(connection), cfg=Depends(settings)):
        """Use `enable_relayer` to let eligible operators linked to this hotkey poll for public jobs."""
        return await switch(body, cfg, db, 'enable_relayer', True)

    @app.post("/v1/miner/relayer/disable", tags=["Miner accounts"], summary="Opt a miner out of public relaying")
    async def disable_relayer(body: SignedChallenge, db=Depends(connection), cfg=Depends(settings)):
        """Use `disable_relayer` to stop new assignments to this hotkey's operators. Accepted jobs may still
        settle."""
        return await switch(body, cfg, db, 'disable_relayer', False)

    async def next_job(db, manager, op):
        job = await db.fetchrow("""SELECT * FROM relay_jobs WHERE manager=$1 AND operator=$2
            AND state='ready' AND deadline>clock_timestamp()+interval '15 seconds'
            ORDER BY created LIMIT 1""", manager, op)
        if not job:
            return None
        return dict(id=str(job['id']), pool=job['pool'], recipient=job['recipient'],
                    nullifier=job['nullifier'], digest=job['digest'].hex(), fee=str(int(job['fee'])),
                    deadline=int(job['deadline'].timestamp()), manager=manager)

    @app.post("/v1/relay/private/challenge", tags=["Relayer jobs"], summary="Request a private relayer challenge")
    async def private_challenge(body: PrivateChallenge, db=Depends(connection), cfg=Depends(enabled)):
        """Sign the message with the configured private relayer's EVM key before calling
        `POST /v1/relay/private/poll`."""
        mode, ours = await relay_mode(db, cfg.chain_id)
        check(mode == 'private' and body.evm_address.lower() == ours, 'Not the private relayer', 403)
        return await issue_evm_challenge(db, cfg, 'relay_private_poll', body.evm_address)

    @app.post("/v1/relay/private/poll", tags=["Relayer jobs"], summary="Poll for a private relayer job")
    async def private_poll(body: AdminSigned, db=Depends(connection), cfg=Depends(enabled)):
        """Returns the designated private relayer's next ready job or null. Private polling uses only the
        relayer's EVM signature."""
        op = await consume_evm_challenge(db, cfg, 'relay_private_poll', body.challenge_id, body.evm_signature)
        mode, ours = await relay_mode(db, cfg.chain_id)
        check(mode == 'private' and op == ours, 'Not the private relayer', 403)
        await current_manager(db, cfg)
        manager = cfg.relay_manager.lower()
        async with db.transaction():
            row = await db.fetchrow("""INSERT INTO relay_operators(manager,operator,hotkey) VALUES($1,$2,'-')
                ON CONFLICT(manager,operator) DO UPDATE SET seen=now() RETURNING *""", manager, op)
            check(not row['paused'], 'Paused', 403)
            return await next_job(db, manager, op)

    @app.post("/v1/relay/poll", tags=["Relayer jobs"], summary="Poll for a public relayer job")
    async def poll(body: SignedAttachment, db=Depends(connection), cfg=Depends(enabled)):
        """Use `POST /v1/auth/challenge` with `relay_poll` and the linked operator address. Supply both
        signatures. Returns the next ready job or null."""
        auth = await consume_challenge(db, cfg, 'relay_poll', body)
        op, key, manager = auth['evm_address'], auth['hotkey'], cfg.relay_manager.lower()
        check(await db.fetchval('SELECT 1 FROM miner_addresses WHERE chain_id=$3 AND evm_address=$1 AND hotkey=$2',
                                op, key, cfg.chain_id), 'Link operator first', 403)
        check((await relay_mode(db, cfg.chain_id))[0] == 'public', 'Relaying is private', 403)
        check(await relayer_enabled(db, cfg.chain_id, key), 'Relaying is disabled for this miner', 403)
        await current_manager(db, cfg)
        async with db.transaction():
            # A row that the private relayer made has no hotkey yet.
            row = await db.fetchrow("""INSERT INTO relay_operators(manager,operator,hotkey)
                VALUES($1,$2,$3) ON CONFLICT(manager,operator) DO UPDATE SET seen=now(),
                hotkey=CASE WHEN relay_operators.hotkey='-' THEN $3 ELSE relay_operators.hotkey END
                RETURNING *""", manager, op, key)
            check(not row['paused'] and row['hotkey'] == key, 'Paused', 403)
            check(await available(db, cfg.chain_id, manager, op) >= 0, 'Registration or stake required')
            return await next_job(db, manager, op)

    @app.post("/v1/relay/quote", tags=["Relayed withdrawals"], summary="Reserve a relayer for a withdrawal")
    async def quote(body: Quote, db=Depends(connection), cfg=Depends(enabled)):
        """Returns a quote `token`, operator address and fee in wei for the pool and recipient. In public mode,
        pass `operator` to request a specific relayer."""
        pool, recipient, manager = body.pool.lower(), body.recipient.lower(), cfg.relay_manager.lower()
        check(pool in pools(cfg.contracts_file) and int(recipient, 16), 'Invalid pool or recipient', 422)
        if (await relay_mode(db, cfg.chain_id))[0] == 'public':
            check(await relaying_open(db, cfg.chain_id), 'Relaying is switched off', 503)
        await current_manager(db, cfg)
        state = (await load_state(db, cfg.chain_id, 'pools', fresh=True)).get(pool)
        check(state and state['manager'] == manager, 'Pool uses another manager', 503)
        async with db.transaction():
            amount = int(state['denomination_wei'])
            check(amount > 0, 'Invalid pool denomination', 503)
            fee = amount * BPS // 10000
            async def reserve(op, key):
                token = secrets.token_hex(32)
                await db.execute("""INSERT INTO relay_jobs
                    (id,ticket,manager,operator,hotkey,pool,recipient,amount,fee)
                    VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)""",
                    uuid4(), ticket(token), manager, op, key, pool, recipient, amount, fee)
                return dict(token=token, operator=op, fee=str(fee))

            mode, ours = await relay_mode(db, cfg.chain_id)
            chosen = body.operator and body.operator.lower()
            if mode == 'private':
                check(chosen in (None, ours), 'That relayer is not available', 503)
                check(ours != recipient and await db.fetchval(
                    """SELECT 1 FROM relay_operators WHERE manager=$1 AND operator=$2 AND NOT paused
                       AND seen>now()-interval '30 seconds'""", manager, ours), 'The relayer is offline', 503)
                return await reserve(ours, '-')
            # A random order in which a relayer comes first with a chance in proportion to its staked alpha.
            candidates = await db.fetch("""SELECT o.* FROM relay_operators o
                JOIN miner_settings g ON g.chain_id=$3 AND g.hotkey=o.hotkey AND g.relayer_enabled
                JOIN operator_state s ON s.chain_id=$3 AND s.operator=o.operator AND s.alpha_rao>0
                WHERE o.manager=$1 AND NOT o.paused
                AND o.seen>now()-interval '30 seconds' AND o.operator<>$2 AND ($4::text IS NULL OR o.operator=$4)
                ORDER BY -ln(1-random())/s.alpha_rao::float8 LIMIT 8""", manager, recipient, cfg.chain_id, chosen)
            for miner in candidates:
                op, key = miner['operator'], miner['hotkey']
                if not await db.fetchval("""SELECT 1 FROM relay_operators WHERE manager=$1 AND operator=$2
                        AND NOT paused FOR UPDATE SKIP LOCKED""", manager, op):
                    continue
                if await available(db, cfg.chain_id, manager, op) < amount:
                    continue
                return await reserve(op, key)
            raise HTTPException(503, 'No miner with available collateral')

    @app.post("/v1/relay/proof", tags=["Relayed withdrawals"], summary="Submit the withdrawal proof")
    async def submit(body: Proof, db=Depends(connection), cfg=Depends(enabled)):
        """Simulates the withdrawal against finalized chain state. A successful check marks the job ready for
        the relayer. This request does not broadcast a transaction."""
        async with db.transaction(), open_rpc(cfg.rpc_url) as w:
            j = await db.fetchrow("""SELECT * FROM relay_jobs WHERE ticket=$1 AND manager=$2 AND state='quoted'
                AND deadline>clock_timestamp() FOR UPDATE""", ticket(body.token), cfg.relay_manager.lower())
            check(j, 'Expired or invalid quote')
            data = calldata(WITHDRAW, *[bytes.fromhex(x[2:]) for x in (body.proof, body.root, body.nullifier)],
                            j['recipient'], j['operator'], int(j['fee']), 0)
            try:
                await w.eth.call({'to': to_checksum_address(j['pool']), 'from': to_checksum_address(j['operator']),
                                  'data': data}, await head(w, cfg.chain_id))
            except ContractLogicError:
                raise HTTPException(422, 'Invalid or spent withdrawal') from None
            try:
                check(await db.fetchval("""UPDATE relay_jobs SET state='ready', nullifier=$2,calldata=$3,digest=$4
                    WHERE id=$1 AND deadline>clock_timestamp() RETURNING true""",
                    j['id'], body.nullifier.lower(), data, keccak(data)))
            except asyncpg.UniqueViolationError:
                raise HTTPException(409, 'Duplicate withdrawal') from None
        return dict(state='ready')

    @app.post("/v1/relay/accept", tags=["Relayer jobs"], summary="Accept a job and obtain calldata")
    async def accept(body: Acceptance, db=Depends(connection), cfg=Depends(enabled)):
        """The assigned operator signs the job acceptance. A successful acceptance returns the withdrawal
        calldata for the operator to submit."""
        async with db.transaction():
            manager = cfg.relay_manager.lower()
            j = await db.fetchrow("""SELECT * FROM relay_jobs WHERE manager=$1 AND id=$2
                AND state IN ('ready','accepted','quarantined') FOR UPDATE""", manager, body.id)
            check(j)
            try:
                signer = Account.recover_message(encode_defunct(text=message(j, body.recipient, cfg.chain_id)),
                                                 signature=body.signature)
            except Exception:
                raise HTTPException(403, 'Invalid signature') from None
            check(signer.lower() == j['operator'], 'Wrong operator', 403)
            op = j['operator']
            if body.recipient.lower() != j['recipient']:
                check(j['acceptance'] and not j['conflict'], 'Incorrect or duplicate conflict')
                await db.execute("""UPDATE relay_jobs SET conflict=$2,conflict_recipient=$3 WHERE id=$1""",
                                 body.id, body.signature, body.recipient.lower())
                await db.execute('UPDATE relay_operators SET paused=true WHERE manager=$1 AND operator=$2', manager, op)
                return dict(state='quarantined')
            check(j['state'] == 'ready')
            await current_manager(db, cfg)
            check(await db.fetchval("""SELECT 1 FROM relay_operators WHERE manager=$1 AND operator=$2
                AND NOT paused FOR UPDATE""", manager, op))
            mode, ours = await relay_mode(db, cfg.chain_id)
            if j['hotkey'] == '-':
                check(mode == 'private' and op == ours, 'No longer the private relayer', 403)
            else:
                check(mode == 'public', 'Relaying is private', 403)
                check(await available(db, cfg.chain_id, manager, op) >= 0)
                check(await relayer_enabled(db, cfg.chain_id, j['hotkey']), 'Relaying is disabled for this miner', 403)
            check(await db.fetchval("""UPDATE relay_jobs SET state='accepted',acceptance=$2
                WHERE id=$1 AND deadline>clock_timestamp()+interval '10 seconds' RETURNING true""",
                body.id, body.signature))
            return dict(calldata='0x'+j['calldata'].hex())

    @app.post("/v1/relay/status", tags=["Relayed withdrawals"], summary="Track the withdrawal job")
    async def status(body: Ticket, db=Depends(connection), cfg=Depends(enabled)):
        """Returns the state of the job associated with the quote `token` and the transaction hash once known."""
        j = await db.fetchrow("""SELECT state,tx FROM relay_jobs WHERE ticket=$1 AND manager=$2""",
                              ticket(body.token), cfg.relay_manager.lower())
        check(j, status=404)
        return dict(state=j['state'], tx='0x'+j['tx'].hex() if j['tx'] else None)
