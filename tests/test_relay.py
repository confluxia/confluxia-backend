import json
import os
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch, AsyncMock
from uuid import uuid4

import asyncpg
from test_backend import Signer
from confluxia.freezer import evidence, confirms
from eth_abi import encode
from eth_utils import keccak
from eth_account.messages import encode_defunct
from fastapi.testclient import TestClient

from confluxia.api import create_app
from confluxia.config import Settings
from confluxia.db import initialize_schema
from confluxia.relay import message, pools
from confluxia.settlement import reconcile

URL = os.getenv('TEST_DATABASE_URL')
CONTRACTS = Path(__file__).with_name('contracts.json')


@asynccontextmanager
async def rpc(_):
    yield AsyncMock()


@unittest.skipUnless(URL, 'Postgres required')
class RelayTest(unittest.IsolatedAsyncioTestCase):
    async def test_reserve_release_settle(self):
        await self.relay(945, 727)

    async def test_other_chain_and_subnet(self):
        await self.relay(964, 42)

    async def relay(self, chain, netuid):
        db = await asyncpg.connect(URL)
        self.addAsyncCleanup(db.close)
        schema = 'test_' + uuid4().hex
        await db.execute(f'CREATE SCHEMA {schema}')
        self.addAsyncCleanup(db.execute, f'DROP SCHEMA {schema} CASCADE')
        await db.execute(f'SET search_path={schema}')
        await initialize_schema(db)
        manager, recipient = '0x'+'01'*20, '0x'+'02'*20
        miner, validator, owner = Signer(), Signer(), Signer()
        wallet = miner.wallet
        op = wallet.address.lower()
        await db.execute(f"""INSERT INTO indexed_chains VALUES({chain},'');
            INSERT INTO indexed_blocks VALUES({chain},1,'',now())""")
        cfg = Settings(database_url=URL+('&' if '?' in URL else '?')+'search_path='+schema,
                       auth_audience='https://test', relay_manager=manager, validator_hotkeys={validator.hotkey},
                       chain_id=chain, netuid=netuid, contracts_file=CONTRACTS)
        pool = sorted(pools(cfg.contracts_file))[0]
        async def put(name, data, age=0):
            await db.execute("""INSERT INTO chain_state VALUES($1,$2,1,now()-make_interval(secs=>$4),$3)
                ON CONFLICT(chain_id,name) DO UPDATE SET block_time=EXCLUDED.block_time,data=EXCLUDED.data""",
                             chain, name, json.dumps(data), age)
        async def stake(capacity, uid=3):
            await db.execute("""INSERT INTO operator_state VALUES($1,$2,1,1,1,$3,0,NULL,0,$4)
                ON CONFLICT(chain_id,operator) DO UPDATE SET capacity_wei=$3,uid=$4""", chain, op, capacity, uid)
        state = dict(address=manager, netuid=netuid, admins=[owner.wallet.address])
        await put('manager', state)
        await put('pools', {pool: dict(manager=manager, denomination_wei=str(10**18))})
        await put('metagraph', dict(neurons=[dict(uid=3, hotkey=miner.hotkey, validator_permit=False)]))
        await stake(10**18)
        await db.execute("INSERT INTO relay_settings(chain_id,updated_by,mode) VALUES($1,'test','public')", chain)
        with (TestClient(create_app(cfg)) as client, patch('confluxia.relay.open_rpc',rpc),
              patch('confluxia.relay.head',return_value=1)):
            def post(path, **args):
                return client.post('/v1/relay/'+path,json=args)
            self.assertEqual(post('poll', **miner.proof(client, 'relay_poll', True)).status_code,403)
            client.post('/v1/miner/addresses',json=miner.proof(client,'attach_address',True)).raise_for_status()
            def switch(path):
                return client.post('/v1/miner/relayer/'+path, json=miner.proof(client, path+'_relayer'))
            # Miners are supply makers until they opt in to relaying.
            self.assertEqual(post('poll', **miner.proof(client, 'relay_poll', True)).status_code, 403)
            self.assertEqual(switch('enable').json(), dict(hotkey=miner.hotkey, relayer_enabled=True))
            for setup, code in [((10**18, None), 409), ((0, 3), 409)]:
                await stake(*setup)
                self.assertEqual(post('poll', **miner.proof(client, 'relay_poll', True)).status_code, code)
            await stake(10**18)
            await put('manager', state, age=600)
            self.assertEqual(post('poll', **miner.proof(client, 'relay_poll', True)).status_code, 503)
            await put('manager', dict(state, address='0x'+'09'*20))
            self.assertEqual(post('poll', **miner.proof(client, 'relay_poll', True)).status_code, 503)
            await put('manager', state)
            signed_poll = miner.proof(client,'relay_poll',True)
            self.assertIsNone(post('poll',**signed_poll).json())
            self.assertEqual(post('poll',**signed_poll).status_code,401)
            q = post('quote',pool=pool,recipient=recipient).json()
            self.assertEqual(q['fee'],str(5*10**14))
            self.assertEqual(post('quote',pool=pool,recipient=recipient).status_code,503)
            n = '0x'+'ab'*32
            self.assertEqual(post('proof',token=q['token'],nullifier=n,root=n,proof='0x'+'00'*256).status_code,200)
            j = await db.fetchrow('SELECT * FROM relay_jobs')
            polled = post('poll',**miner.proof(client,'relay_poll',True)).json()
            # Plain digits, not the database's 5.00E+14: the relayer reads the fee as an integer.
            self.assertEqual((polled['id'], polled['fee']), (str(j['id']), q['fee']))
            self.assertIn('|' + q['fee'] + '|', message(j, recipient, chain))
            sig = wallet.sign_message(encode_defunct(text=message(j,recipient,chain)))
            body = dict(id=str(j['id']),recipient=recipient,signature='0x'+bytes(sig.signature).hex())
            self.assertEqual(post('accept',**body).json()['calldata'],'0x'+j['calldata'].hex())
            self.assertEqual(post('accept',**body).status_code,409)
            await db.execute("""INSERT INTO contract_transactions(chain_id,tx_hash,block_number,tx_index,
                sender,destination,selector,value_wei,successful,gas_used,calldata)
                VALUES($4,'x',1,0,$1,$2,'',0,true,50000,$3)""",op,pool,j['calldata'],chain)
            await db.execute("""INSERT INTO contract_logs VALUES($3,'x',0,$1,'{}','','Withdrawal',$2)""",
                             pool,json.dumps(dict(nullifierHash=n,to=recipient,relayer=op,fee=q['fee'])),chain)
            await db.execute("""INSERT INTO contract_logs VALUES($3,'x',1,$1,'{}','','ProtocolFeeAccrued',$2)""",
                             manager,json.dumps(dict(source=pool,amount='17')),chain)
            await reconcile(db,chain)
            await reconcile(db,chain)
            self.assertEqual(post('status',token=q['token']).json()['state'],'finalized')
            settled = dict(await db.fetchrow('SELECT * FROM relay_jobs'))
            self.assertIsNone(evidence(settled,cfg))
            other = '0x'+'03'*20
            settled.update(conflict_recipient=other,conflict=body['signature'])
            self.assertIsNone(evidence(settled,cfg))
            signed = wallet.sign_message(encode_defunct(text=message(j,other,chain)))
            settled['conflict']='0x'+bytes(signed.signature).hex()
            self.assertEqual(len(evidence(settled,cfg)),32)
            log = dict(address=pool,topics=[keccak(text='Withdrawal(address,bytes32,address,uint256)'),bytes(32)],
                       data=encode(['address','bytes32','uint256'],[other,bytes.fromhex(n[2:]),int(q['fee'])]))
            receipt = {'status':1,'to':pool,'from':op,'logs':[log]}
            self.assertTrue(confirms(settled,receipt))
            receipt['from']=other
            self.assertFalse(confirms(settled,receipt))
            totals=client.get('/v1/relay/totals').json()
            self.assertEqual(totals,dict(netuid=netuid,jobs=1,volume=str(10**18),relay=q['fee'],protocol='17'))
            abandoned=post('quote',pool=pool,recipient=recipient).json()
            # Disabling stops new quotes and acceptance, and enabling restores them.
            self.assertEqual(switch('disable').json()['relayer_enabled'], False)
            self.assertEqual(post('quote',pool=pool,recipient=recipient).status_code,503)
            self.assertEqual(post('poll', **miner.proof(client, 'relay_poll', True)).status_code, 403)
            self.assertEqual(switch('enable').json()['relayer_enabled'], True)
            # Only on-chain admins of the manager can switch relaying off for everyone, by signing with their EVM key.
            def admin(path, who):
                challenge = client.post('/v1/admin/relaying/challenge',
                                        json=dict(evm_address=who.wallet.address, enabled=path == 'enable'))
                if challenge.status_code != 200:
                    return challenge
                signed = who.wallet.sign_message(encode_defunct(text=challenge.json()['message']))
                return client.post('/v1/admin/relaying/'+path, json=dict(
                    challenge_id=challenge.json()['challenge_id'], evm_signature='0x'+bytes(signed.signature).hex()))
            self.assertEqual(admin('disable', validator).status_code, 403)
            self.assertEqual(admin('disable', miner).status_code, 403)
            forged = client.post('/v1/admin/relaying/challenge',
                                 json=dict(evm_address=owner.wallet.address, enabled=False)).json()
            other_sig = validator.wallet.sign_message(encode_defunct(text=forged['message']))
            self.assertEqual(client.post('/v1/admin/relaying/disable', json=dict(
                challenge_id=forged['challenge_id'], evm_signature='0x'+bytes(other_sig.signature).hex())).status_code, 401)
            self.assertEqual(admin('disable', owner).json(), dict(relaying_enabled=False))
            self.assertEqual(post('quote',pool=pool,recipient=recipient).status_code,503)
            self.assertEqual(post('poll', **miner.proof(client, 'relay_poll', True)).status_code, 403)
            self.assertEqual(client.get('/v1/relay').json()['open'], False)
            self.assertFalse(client.get('/v1/relay').json()['enabled'])
            self.assertEqual(admin('enable', owner).json(), dict(relaying_enabled=True))
            # The owner sets the fee reward rate from 100 to 200 percent, by signing a message that names it.
            def percent(who, value, signed=None):
                challenge = client.post('/v1/admin/rewards/challenge', json=dict(evm_address=who.wallet.address, percent=value))
                if challenge.status_code != 200:
                    return challenge
                sig = who.wallet.sign_message(encode_defunct(text=challenge.json()['message']))
                return client.post('/v1/admin/rewards/percent', json=dict(
                    challenge_id=challenge.json()['challenge_id'], percent=signed or value,
                    evm_signature='0x'+bytes(sig.signature).hex()))
            self.assertEqual(client.get('/v1/rewards').json()['fee_reward_percent'], 150)
            self.assertEqual(percent(owner, 99).status_code, 422)
            self.assertEqual(percent(owner, 201).status_code, 422)
            self.assertEqual(percent(miner, 120).status_code, 403)
            self.assertEqual(percent(owner, 120, signed=190).status_code, 401)
            self.assertEqual(client.get('/v1/rewards').json()['fee_reward_percent'], 150)
            self.assertEqual(percent(owner, 175).json(), dict(fee_reward_percent=175))
            self.assertEqual(client.get('/v1/rewards').json()['fee_reward_percent'], 175)
            self.assertEqual(percent(owner, 150).json(), dict(fee_reward_percent=150))
            # Admins add and remove validator hotkeys without a restart.
            late = Signer()
            def late_may_fetch():
                return client.post('/v1/auth/challenge', json=dict(hotkey=late.hotkey, purpose='validator_weights')).status_code == 200
            def change(who, add, hotkey=None):
                body = dict(hotkey=hotkey or late.hotkey, add=add)
                challenge = client.post('/v1/admin/validators/challenge', json=dict(body, evm_address=who.wallet.address))
                if challenge.status_code != 200:
                    return challenge
                sig = who.wallet.sign_message(encode_defunct(text=challenge.json()['message']))
                return client.post('/v1/admin/validators/change', json=dict(
                    body, challenge_id=challenge.json()['challenge_id'], evm_signature='0x'+bytes(sig.signature).hex()))
            self.assertFalse(late_may_fetch())
            self.assertEqual(change(miner, True).status_code, 403)
            self.assertEqual(change(owner, True, hotkey='not-a-hotkey').status_code, 422)
            added = change(owner, True).json()
            self.assertEqual([row['hotkey'] for row in added['added']], [late.hotkey])
            self.assertTrue(late_may_fetch())
            self.assertEqual(client.get('/v1/validators').json()['configured'], [validator.hotkey])
            self.assertEqual(change(owner, False).json()['added'], [])
            self.assertFalse(late_may_fetch())
            # Private mode: an admin names our relayer, and every quote goes to it. Miners get none.
            ours = Signer()
            our_address = ours.wallet.address.lower()
            def set_mode(who, mode, relayer=None, sent=None):
                challenge = client.post('/v1/admin/relaying/mode/challenge', json=dict(
                    evm_address=who.wallet.address, mode=mode, private_relayer=relayer))
                if challenge.status_code != 200:
                    return challenge
                sig = who.wallet.sign_message(encode_defunct(text=challenge.json()['message']))
                return client.post('/v1/admin/relaying/mode', json=dict(
                    challenge_id=challenge.json()['challenge_id'], mode=mode, private_relayer=sent or relayer,
                    evm_signature='0x'+bytes(sig.signature).hex()))
            def private_poll(who):
                challenge = post('private/challenge', evm_address=who.wallet.address)
                if challenge.status_code != 200:
                    return challenge
                sig = who.wallet.sign_message(encode_defunct(text=challenge.json()['message']))
                return post('private/poll', challenge_id=challenge.json()['challenge_id'],
                            evm_signature='0x'+bytes(sig.signature).hex())
            self.assertEqual(set_mode(miner, 'private', our_address).status_code, 403)
            self.assertEqual(set_mode(owner, 'private').status_code, 422)
            self.assertEqual(set_mode(owner, 'private', our_address, sent=op).status_code, 401)
            self.assertEqual(private_poll(ours).status_code, 403)
            self.assertEqual(set_mode(owner, 'private', our_address).json(),
                             dict(mode='private', private_relayer=our_address))
            self.assertEqual(post('poll', **miner.proof(client, 'relay_poll', True)).status_code, 403)
            self.assertEqual(private_poll(miner).status_code, 403)
            self.assertEqual(post('quote', pool=pool, recipient=recipient).status_code, 503)  # Ours is offline.
            self.assertIsNone(private_poll(ours).json())
            self.assertTrue(client.get('/v1/relay').json()['private_online'])
            quoted = post('quote', pool=pool, recipient=recipient).json()
            self.assertEqual(quoted['operator'], our_address)
            n2 = '0x'+'cd'*32
            self.assertEqual(post('proof', token=quoted['token'], nullifier=n2, root=n2, proof='0x'+'00'*256).status_code, 200)
            job = await db.fetchrow("SELECT * FROM relay_jobs WHERE operator=$1", our_address)
            self.assertEqual(private_poll(ours).json()['id'], str(job['id']))
            sig = ours.wallet.sign_message(encode_defunct(text=message(job, recipient, chain)))
            accepted = post('accept', id=str(job['id']), recipient=recipient, signature='0x'+bytes(sig.signature).hex())
            self.assertEqual(accepted.json()['calldata'], '0x'+job['calldata'].hex())
            # Switching relaying off is about miners' relayers. Private withdrawals go on.
            self.assertEqual(admin('disable', owner).json(), dict(relaying_enabled=False))
            self.assertTrue(client.get('/v1/relay').json()['enabled'])
            self.assertIsNone(private_poll(ours).json())
            self.assertEqual(post('quote', pool=pool, recipient=recipient).status_code, 200)
            self.assertEqual(set_mode(owner, 'public').json()['mode'], 'public')
            self.assertFalse(client.get('/v1/relay').json()['enabled'])
            self.assertEqual(post('quote', pool=pool, recipient=recipient).status_code, 503)
            self.assertEqual(admin('enable', owner).json(), dict(relaying_enabled=True))
            self.assertEqual(private_poll(ours).status_code, 403)
            # Public mode: the chance to be picked follows the stake.
            big = '0x'+'0b'*20
            await db.execute("INSERT INTO relay_operators(manager,operator,hotkey) VALUES($1,$2,$3)", manager, big, miner.hotkey)
            await db.execute("""INSERT INTO operator_state VALUES($1,$2,1,99,1,$3,0,NULL,0,3)""", chain, big, 10**24)
            await stake(10**24)
            await db.execute("UPDATE relay_operators SET seen=now()+interval '1 hour', paused=false")
            await db.execute("UPDATE operator_state SET alpha_rao=99 WHERE operator=$1", big)
            picked = [post('quote', pool=pool, recipient=recipient).json()['operator'] for _ in range(60)]
            self.assertGreater(picked.count(big), 45)
            self.assertNotIn(our_address, picked)
            # A user can choose the relayer. One that cannot take the job is not replaced by another.
            chosen = [post('quote', pool=pool, recipient=recipient, operator=op).json()['operator'] for _ in range(10)]
            self.assertEqual(set(chosen), {op})
            self.assertEqual(post('quote', pool=pool, recipient=recipient, operator='0x'+'0c'*20).status_code, 503)
            # A hotkey cannot act as admin, even a configured validator.
            self.assertEqual(client.post('/v1/auth/challenge', json=dict(
                hotkey=validator.hotkey, purpose='admin_disable_relaying')).status_code, 422)
            self.assertIsNone(post('poll', **miner.proof(client, 'relay_poll', True)).json())
            await db.execute("UPDATE relay_jobs SET deadline=now()-interval '5 minutes' WHERE state='quoted'")
            await reconcile(db,chain)
            self.assertEqual(post('status',token=abandoned['token']).json()['state'],'expired')
            self.assertEqual(post('quote',pool=pool,recipient=recipient).status_code,200)
