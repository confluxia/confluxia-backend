import json
import os
import tempfile
import unittest
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import asyncpg
from eth_account.messages import encode_defunct
from eth_abi import encode
from eth_utils import keccak
from fastapi.testclient import TestClient
from test_backend import Signer

from confluxia import state
from confluxia import scoring
from confluxia.scoring import score
from confluxia.api import create_app
from confluxia.config import IndexerSettings, Settings, hotkey_public_key, load_contracts
from confluxia.db import initialize_schema
from confluxia.indexer import Indexer
from confluxia.rewards import allocate

URL = os.getenv("TEST_DATABASE_URL")
CHAIN, NETUID = 945, 727
MANAGER, POOL, ADMIN = "0x" + "01" * 20, "0x" + "02" * 20, "0x" + "0a" * 20
GONE, HASH = "0x" + "0b" * 20, "0x" + "cd" * 32


class Node:
    """Answers batched eth_calls by selector. A missing answer is a revert."""

    def __init__(self, answers, epoch=20, owner=b"\x05" * 32, tempo=15):
        self.requests = 0
        self.epoch, self.owner = epoch.to_bytes(8, "little"), owner
        self.tempo = tempo.to_bytes(2, "little")
        self.answers = {}
        for signature, value in answers.items():
            end = signature.index(")") + 1
            self.answers[keccak(text=signature[:end])[:4].hex()] = signature[end + 1:-1].split(","), value
        self.w3 = SimpleNamespace(provider=SimpleNamespace(make_batch_request=self.batch, make_request=self.storage))

    async def storage(self, method, params):
        if method == "chain_getBlockHash":
            return {"result": HASH}
        value = (self.epoch if params[0].startswith(state.LAST_EPOCH_BLOCK)
                 else self.tempo if params[0].startswith(state.TEMPO) else self.owner)
        assert params[0].endswith("d702") and params[1] == HASH
        return {"result": value and "0x" + value.hex()}

    async def batch(self, items):
        self.requests += 1
        return [self.answer(call["data"][2:], block) for _, (call, block) in items]

    def answer(self, data, block):
        types, value = self.answers.get(data[:8], (None, None))
        if callable(value):
            value = value(data[8:])
        if value is None:
            return {"error": {"code": -32603, "message": "revert"}}
        return {"result": "0x" + encode(types, value if isinstance(value, tuple) else (value,)).hex()}


@unittest.skipUnless(URL, "Set TEST_DATABASE_URL to run against PostgreSQL")
class StateTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = await asyncpg.connect(URL)
        self.addAsyncCleanup(self.db.close)
        self.schema = "test_" + uuid4().hex
        await self.db.execute(f"CREATE SCHEMA {self.schema}")
        self.addAsyncCleanup(self.db.execute, f"DROP SCHEMA {self.schema} CASCADE")
        await self.db.execute(f"SET search_path={self.schema}")
        await initialize_schema(self.db)
        self.url = URL + ("&" if "?" in URL else "?") + "search_path=" + self.schema
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = Path(folder.name) / "contracts.json"
        self.file.write_text(json.dumps([
            dict(address=MANAGER, start_block=1, relayer_manager=True, name="ConfluxiaRelayerManager"),
            dict(address=POOL, start_block=1, trading_pool=True, name="TAOConfluxia_1"),
        ]))
        self.miner, self.validator = Signer(), Signer()
        self.operator = self.miner.wallet.address.lower()
        await self.db.execute("INSERT INTO indexed_chains VALUES ($1, 'old')", CHAIN)
        self.logs = 0
        for block in (1, 2):
            await self.db.execute("INSERT INTO indexed_blocks VALUES ($1, $2, $3, now())", CHAIN, block, bytes([block]) * 32)
        await self.log(1, MANAGER, "Staked", operator=self.operator, alpha="100", units="1000")
        await self.log(1, MANAGER, "Staked", operator=GONE, alpha="5", units="50")
        await self.log(2, MANAGER, "Exited", operator=GONE, alpha="5")
        await self.log(1, POOL, "Deposit", commitment=HASH, leafIndex="0", timestamp="1")
        await self.log(1, POOL, "Deposit", commitment="0x" + "ce" * 32, leafIndex="1", timestamp="1")
        await self.log(2, POOL, "Withdrawal", to=ADMIN, nullifierHash=HASH, relayer=ADMIN, fee="0")
        await self.log(2, POOL, "Withdrawal", to=ADMIN, nullifierHash="0x" + "dd" * 32, relayer=self.operator, fee=str(5 * 10**14))
        # Only pool events count, whatever a transaction to another contract emits.
        await self.log(2, MANAGER, "Withdrawal", to=ADMIN, nullifierHash="0x" + "ee" * 32, relayer=self.operator, fee="9")
        await self.db.execute("INSERT INTO miner_addresses VALUES ($1, $2, $3)", CHAIN, self.operator, self.miner.hotkey)
        hotkeys = [hotkey_public_key(s.hotkey) for s in (self.miner, self.validator)]
        self.answers = {
            "NETUID()(uint16)": NETUID, "delegate()(bytes32)": hotkeys[1], "withdrawalFeeBps()(uint16)": 5,
            "MAX_WITHDRAWAL_FEE_BPS()(uint16)": 10, "WITHDRAWAL_FEE_DELAY()(uint64)": 86400,
            "EXECUTION_WINDOW()(uint64)": 604800, "MAX_FREEZE()(uint64)": 2592000, "settlementUnit()(uint256)": 10**9,
            "feeTreasury()(address)": ADMIN, "accruedProtocolFees()(uint256)": 10**20, "surplusTao()(uint256)": 0,
            "totalShares()(uint256)": 1000, "recordedCustody()(uint256)": 100, "exitDelay()(uint64)": 604800,
            "pendingWithdrawalFeeUpdate()(uint16,uint64)": (7, 5000), "pendingExitDelay()(uint64,uint64)": (0, 0),
            "pendingDelegateUpdate()(bytes32,uint64)": (bytes(32), 0), "balance()(uint256)": 100,
            "getRoleMembers(bytes32)(address[])": lambda data: ([] if int(data, 16) else [ADMIN],),
            "shares(address)(uint256)": 1000, "unlockAt(address)(uint256)": 0, "frozen(address)(bytes32)": bytes(32),
            "frozenAt(address)(uint256)": 0, "alpha(address)(uint256)": 100, "capacity(address)(uint256)": 10**19,
            "claimableTao(address)(uint256)": 7 * 10**9 + 5, "getUid(uint16,bytes32)(bool,uint16)": (True, 0),
            "feeManager()(address)": MANAGER, "denomination()(uint256)": 10**18, "levels()(uint32)": 20,
            "nextIndex()(uint32)": 2, "getLastRoot()(bytes32)": b"\x0f" * 32, "ZERO_VALUE()(uint256)": 2**250,
            "getFreeBalance(bytes32)(uint256)": 10**9, "getAlphaPrice(uint16)(uint256)": 10**15,
            "getMovingAlphaPrice(uint16)(uint256)": 0, "getTaoInPool(uint16)(uint64)": 1,
            "getAlphaInPool(uint16)(uint64)": 2, "getAlphaOutPool(uint16)(uint64)": 3,
            "getAlphaOutEmission(uint16)(uint256)": 10**9,
            "getSubnetEmissionWeights(uint16)(uint64[],bool)": ([0, 0, 0, 0, (2**64 - 1) // 2], False),
            "getUidCount(uint16)(uint16)": 2, "getMinAllowedWeights(uint16)(uint16)": 1,
            "getHotkey(uint16,uint16)(bytes32)": lambda data: hotkeys[int(data[64:], 16)],
            "getColdkey(uint16,uint16)(bytes32)": b"\x05" * 32,
            "getValidatorStatus(uint16,uint16)(bool)": lambda data: int(data[64:], 16) == 1,
            "getIsActive(uint16,uint16)(bool)": True, "getStake(uint16,uint16)(uint64)": 9,
            "getEmission(uint16,uint16)(uint64)": 8, "getIncentive(uint16,uint16)(uint16)": 7,
            "getDividends(uint16,uint16)(uint16)": 6, "getConsensus(uint16,uint16)(uint16)": 5,
            "getVtrust(uint16,uint16)(uint16)": 4, "getLastUpdate(uint16,uint16)(uint64)": 3,
        }
        self.indexer = Indexer(IndexerSettings(
            _env_file=None, database_url=self.url, rpc_url="http://localhost", contracts_file=self.file, rpc_rate=0))

    async def log(self, block, contract, name, **arguments):
        self.logs += 1
        tx_hash = bytes([self.logs]) * 32
        await self.db.execute(
            """INSERT INTO contract_transactions (chain_id, tx_hash, block_number, tx_index, sender, selector,
               value_wei, successful) VALUES ($1, $2, $3, $4, '', '', 1e19, true)""", CHAIN, tx_hash, block, self.logs)
        await self.db.execute("INSERT INTO contract_logs VALUES ($1, $2, 0, $3, '{}', '', $4, $5)",
                              CHAIN, tx_hash, contract, name, json.dumps(arguments))

    async def refresh(self, node, block=2):
        await self.indexer.state.refresh(self.db, node, block, datetime.now(UTC))

    def client(self, **options):
        return TestClient(create_app(Settings(_env_file=None, database_url=self.url, auth_audience="http://testserver",
                                              contracts_file=self.file, relay_manager=MANAGER, **options)))

    async def test_api_serves_indexed_state_without_rpc(self):
        node = Node(self.answers)
        with patch("confluxia.relay.open_rpc", side_effect=AssertionError("API used the node")), self.client() as client:
            self.assertEqual(client.get("/v1/pools").status_code, 503)
            self.assertFalse(client.get("/v1/status").json()["synced"])
        await self.refresh(node)
        self.assertEqual(node.requests, 2)
        with self.client() as client:
            status = client.get("/v1/status").json()
            self.assertTrue(status["synced"])
            self.assertEqual([c["name"] for c in status["contracts"]], ["ConfluxiaRelayerManager", "TAOConfluxia_1"])
            pool, = client.get("/v1/pools").json()["items"]
            self.assertEqual((pool["deposits"], pool["withdrawals"], pool["unspent"]), (2, 2, 0))
            self.assertTrue(pool["history_complete"])
            self.assertEqual(pool["balance_wei"], str(10**18))
            spent = client.post(f"/v1/pools/{POOL}/spent", json={"nullifier_hashes": [HASH.upper().replace("X", "x"), "0x" + "00" * 32]})
            self.assertEqual(spent.json(), {"spent": [True, False]})
            manager = client.get("/v1/manager").json()
            self.assertEqual(manager["accrued_fees_wei"], str(10**20))
            self.assertEqual(manager["pending_fee"], {"fee_bps": 7, "execute_after": 5000, "expires_at": 609800})
            self.assertEqual((manager["admins"], manager["freezers"]), ([ADMIN], []))
            self.assertEqual(manager["delegate"], self.validator.hotkey)
            self.assertFalse(manager["custody_lost"])
            # The first deployed manager has neither getter.
            self.assertEqual((manager["winding_down"], manager["subnet_replaced"]), (None, None))
            relayers = client.get("/v1/relayers").json()
            self.assertEqual([r["operator"] for r in relayers["items"]], [self.operator])
            # The wallet link is private, and a UID would reveal it.
            self.assertNotIn(self.miner.hotkey, json.dumps(relayers))
            self.assertNotIn("uid", relayers["items"][0])
            self.assertEqual({k: relayers["items"][0][k] for k in ("relays", "fees_wei", "relays_24h", "online")},
                             {"relays": 1, "fees_wei": str(5 * 10**14), "relays_24h": 1, "online": False})
            self.assertEqual(client.get("/v1/relayers/" + self.operator).json()["capacity_wei"], str(10**19))
            # Whole rao only, like the payment.
            self.assertEqual(relayers["items"][0]["claimable_tao_wei"], str(7 * 10**9))
            self.assertEqual(client.get("/v1/relayers/" + GONE).status_code, 404)
            subnet = client.get("/v1/subnet").json()
            self.assertEqual([n["hotkey"] for n in subnet["neurons"]], [self.miner.hotkey, self.validator.hotkey])
            self.assertIsNone(subnet["hyperparameters"]["immunity_period"])

            page = client.get("/v1/events", params={"limit": 4}).json()
            rest = client.get("/v1/events", params={"cursor": page["next_cursor"]}).json()
            self.assertEqual((len(page["items"]), len(rest["items"]), rest["next_cursor"]), (4, 4, None))
            found = client.get("/v1/events", params={"operator": GONE, "contract": MANAGER}).json()["items"]
            self.assertEqual([e["name"] for e in found], ["Exited", "Staked"])
            self.assertEqual(client.get("/v1/events?cursor=bad").status_code, 422)
            tx = found[0]["tx_hash"]
            self.assertEqual(client.get("/v1/transactions/" + tx).json()["events"][0]["name"], "Exited")
            self.assertEqual(client.get("/v1/transactions/" + tx).json()["value_wei"], str(10**19))
            self.assertEqual(client.get("/v1/transactions/" + HASH).status_code, 404)

            proof = self.miner.proof(client, "miner_status")
            mine = client.post("/v1/miner/status", json=proof).json()
            self.assertEqual(mine["neuron"]["uid"], 0)
            self.assertTrue(mine["operators"][0]["registered"])
            self.assertEqual([a["evm_address"] for a in mine["traffic"]["addresses"]], [self.operator])
            self.assertEqual(mine["traffic"]["windows"]["24h"]["total_wei"], "0")
            self.assertEqual(mine["operators"][0]["available_wei"], str(10**19))
            self.assertEqual(client.post("/v1/miner/status", json=proof).status_code, 401)
            stranger = client.post("/v1/miner/status", json=Signer().proof(client, "miner_status")).json()
            self.assertEqual((stranger["neuron"], stranger["operators"]), (None, []))

            # The web app signs with a linked EVM wallet instead. Unlinked wallets and deregistered hotkeys are told apart.
            def evm_report(who):
                challenge = client.post("/v1/miner/evm/challenge", json={"evm_address": who.wallet.address}).json()
                signed = who.wallet.sign_message(encode_defunct(text=challenge["message"]))
                return client.post("/v1/miner/evm/status", json={
                    "challenge_id": challenge["challenge_id"], "evm_signature": "0x" + bytes(signed.signature).hex()})
            def without_session(data):
                return {k: v for k, v in data.items() if not k.startswith("session")}
            report = evm_report(self.miner)
            self.assertEqual(report.status_code, 200)
            self.assertEqual((report.json()["linked"], report.json()["registered"], report.json()["hotkey"]),
                             (True, True, self.miner.hotkey))
            self.assertEqual(report.json()["neuron"]["uid"], 0)
            # The signature opens a session, so a refresh does not ask for another one.
            token = report.json()["session"]
            again = client.post("/v1/miner/evm/report", headers={"Authorization": "Bearer " + token})
            self.assertEqual((again.status_code, again.json()["hotkey"]), (200, self.miner.hotkey))
            for headers in ({}, {"Authorization": "Bearer nope"}, {"Authorization": token}):
                self.assertEqual(client.post("/v1/miner/evm/report", headers=headers).status_code, 401)
            await self.db.execute("UPDATE evm_sessions SET expires_at = now() - interval '1 second'")
            self.assertEqual(client.post("/v1/miner/evm/report", headers={"Authorization": "Bearer " + token}).status_code, 401)
            fresh = evm_report(self.miner).json()["session"]
            self.assertEqual(client.post("/v1/miner/evm/logout", headers={"Authorization": "Bearer " + fresh}).status_code, 200)
            self.assertEqual(client.post("/v1/miner/evm/report", headers={"Authorization": "Bearer " + fresh}).status_code, 401)
            self.assertEqual(without_session(evm_report(Signer()).json()), {"linked": False, "registered": False})
            bad = Signer()
            await self.db.execute("INSERT INTO miner_addresses VALUES ($1, $2, $3)", CHAIN, bad.wallet.address.lower(), bad.hotkey)
            self.assertEqual(without_session(evm_report(bad).json()), {"linked": True, "registered": False, "hotkey": bad.hotkey})
            forged = client.post("/v1/miner/evm/challenge", json={"evm_address": self.miner.wallet.address}).json()
            wrong = bad.wallet.sign_message(encode_defunct(text=forged["message"]))
            self.assertEqual(client.post("/v1/miner/evm/status", json={
                "challenge_id": forged["challenge_id"], "evm_signature": "0x" + bytes(wrong.signature).hex()}).status_code, 401)

    async def test_admin_analytics(self):
        await self.db.execute("""INSERT INTO volume_events
            SELECT chain_id, tx_hash, log_index, now(), $1, true, 10 FROM contract_logs WHERE event_name='Deposit'""",
                              self.operator)
        # The epoch of blocks 6 to 20 is the last one, and block 2 belongs to the one before it.
        await self.refresh(Node(self.answers, epoch=20, tempo=15), 2)
        stored = await self.db.fetch("SELECT epoch_block, hotkey, incentive, emission_rao FROM epoch_neurons")
        self.assertEqual({(r["epoch_block"], r["incentive"], int(r["emission_rao"])) for r in stored}, {(20, 7, 8)})
        self.assertEqual(len(stored), 2)
        admin, other = Signer(), Signer()
        await self.db.execute("""UPDATE chain_state SET data = jsonb_set(data, '{admins}', to_jsonb(ARRAY[$1::text]))
            WHERE name='manager'""", admin.wallet.address.lower())
        base = "/v1/admin/analytics/"
        with self.client() as client:
            def open_session(who):
                challenge = client.post(base + "challenge", json={"evm_address": who.wallet.address})
                if challenge.status_code != 200:
                    return challenge
                signed = who.wallet.sign_message(encode_defunct(text=challenge.json()["message"]))
                return client.post(base + "session", json={
                    "challenge_id": challenge.json()["challenge_id"],
                    "evm_signature": "0x" + bytes(signed.signature).hex()})

            self.assertEqual(open_session(other).status_code, 403)
            headers = {"Authorization": "Bearer " + open_session(admin).json()["session"]}
            self.assertEqual(client.post(base + "report").status_code, 401)
            answer = client.post(base + "report", headers=headers)
            self.assertEqual(answer.status_code, 200)
            running, last, earlier = answer.json()["epochs"]
            self.assertEqual((running["epoch_block"], running["in_progress"], last["epoch_block"]), (35, True, 20))
            self.assertEqual((earlier["epoch_block"], earlier["partial"], earlier["deposit_wei"]), (5, True, "20"))
            miner = next(m for m in earlier["miners"] if m["hotkey"] == self.miner.hotkey)
            self.assertEqual((miner["deposit_wei"], miner["deposits"]), ("20", 2))
            # Never recorded is null, not zero.
            self.assertEqual((miner["score_wei"], miner["alpha_rao"], miner["weight"]), (None, None, None))
            miner = next(m for m in last["miners"] if m["hotkey"] == self.miner.hotkey)
            # Half of 15 blocks' alpha, split evenly by two neurons that also get dividends.
            self.assertEqual((miner["alpha_rao"], miner["incentive"], miner["deposit_wei"]), ("3749999999", 7 / 65535, "0"))
            self.assertEqual((round(last["miner_share"], 6), last["miner_alpha_rao"]), (0.5, "7499999999"))
            self.assertEqual((miner["coldkey"][0], miner["evm_addresses"]), ("5", [self.operator]))
            miner = next(m for m in earlier["miners"] if m["hotkey"] == self.miner.hotkey)
            self.assertEqual(miner["deposit_pools"], {POOL: "20"})
            # Not scored yet: the average of the prices stored so far. The indexer read blocks 1 and 2 here.
            self.assertEqual((last["alpha_price_wei"], last["alpha_price_blocks"]), (None, 0))
            self.assertEqual((earlier["alpha_price_wei"], earlier["alpha_price_block"], earlier["alpha_price_blocks"]),
                             (str(10**15), 5, 2))
            await self.db.execute("INSERT INTO epoch_inputs VALUES ($1, $2, 20, $3)", CHAIN, NETUID, json.dumps({
                "links": {}, "traffic": [], "fees": [], "relays": [], "protocol_fees": [], "registered": [],
                "owner_hotkey": self.validator.hotkey, "miner_emission_epoch_wei": "1", "alpha_price_wei": "123",
                "alpha_price_block": 21, "fee_percent": 150, "relay_percent": 120, "full_stake_wei": "1"}))
            scored = client.post(base + "report", headers=headers).json()["epochs"][1]
            self.assertEqual((scored["alpha_price_wei"], scored["alpha_price_block"]), ("123", 21))

            await self.db.execute("UPDATE chain_state SET data = jsonb_set(data, '{admins}', '[]') WHERE name='manager'")
            self.assertEqual(client.post(base + "report", headers=headers).status_code, 403)
            self.assertEqual(client.post(base + "logout", headers=headers).status_code, 200)
            self.assertEqual(client.post(base + "report", headers=headers).status_code, 401)

    async def test_registration_shows_before_the_next_full_read(self):
        registered = False

        def uid_of(data):
            new = data.endswith(hotkey_public_key(self.validator.hotkey).hex())
            return (registered, 1 if registered else 0) if new else (True, 0)

        answers = {**self.answers, "getUidCount(uint16)(uint16)": lambda data: 2 if registered else 1,
                   "getUid(uint16,bytes32)(bool,uint16)": uid_of}
        await self.db.execute("INSERT INTO miner_addresses VALUES ($1, $2, $3)", CHAIN, "0x" + "0c" * 20, self.validator.hotkey)

        async def stored():
            row = await self.db.fetchrow("SELECT block_number, data FROM chain_state WHERE name='metagraph'")
            return row["block_number"], len(json.loads(row["data"])["neurons"])

        await self.refresh(Node(answers), 2)
        await self.refresh(Node(answers), 3)
        self.assertEqual(await stored(), (2, 1))
        registered = True
        await self.refresh(Node(answers), 4)
        self.assertEqual(await stored(), (4, 2))

    async def test_deregistered_hotkey_is_forgotten(self):
        waiting = Signer()  # Linked before it ever registered.
        await self.db.execute("INSERT INTO miner_addresses VALUES ($1, $2, $3)", CHAIN, waiting.wallet.address.lower(), waiting.hotkey)
        await self.db.execute("INSERT INTO miner_settings VALUES ($1, $2, true)", CHAIN, self.miner.hotkey)
        await self.db.execute("INSERT INTO evm_sessions VALUES ('t', $1, $2, now() + interval '1 hour')", CHAIN, self.operator)
        await self.db.execute("INSERT INTO relay_operators VALUES ($1, $2, $3)", MANAGER, self.operator, self.miner.hotkey)
        await self.refresh(Node(self.answers), 2)
        self.assertEqual(await self.db.fetchval("SELECT count(*) FROM miner_addresses"), 2)

        # The miner's UID now belongs to the other hotkey.
        replaced = hotkey_public_key(self.validator.hotkey)
        await self.refresh(Node({**self.answers, "getHotkey(uint16,uint16)(bytes32)": replaced}), 40)
        self.assertEqual([r["hotkey"] for r in await self.db.fetch("SELECT hotkey FROM miner_addresses")], [waiting.hotkey])
        for table in ("miner_settings", "evm_sessions"):
            self.assertEqual(await self.db.fetchval(f"SELECT count(*) FROM {table}"), 0, table)
        self.assertEqual(await self.db.fetchval("SELECT hotkey FROM relay_operators"), "-")

    async def test_wallet_leaves_an_unregistered_hotkey(self):
        old, new = Signer(), Signer()
        new.wallet = old.wallet
        with self.client() as client:
            def attach(who):
                challenge = client.post("/v1/auth/challenge", json={
                    "hotkey": who.hotkey, "purpose": "attach_address", "evm_address": who.wallet.address})
                if challenge.status_code != 200:
                    return challenge.status_code
                return client.post("/v1/miner/addresses", json=who.proof(client, "attach_address", True)).status_code

            self.assertEqual(attach(old), 200)
            # Without a metagraph nobody can be told to have left.
            self.assertEqual(attach(new), 409)
            await self.refresh(Node(self.answers))
            self.assertEqual(attach(new), 200)
            self.assertEqual([r["hotkey"] for r in await self.db.fetch(
                "SELECT hotkey FROM miner_addresses WHERE evm_address=$1", old.wallet.address.lower())], [new.hotkey])
            # A registered hotkey keeps its wallet.
            taken = Signer()
            taken.wallet = self.miner.wallet
            self.assertEqual(attach(taken), 409)

    async def test_failures_do_not_overstate_collateral(self):
        failing = {k: v for k, v in self.answers.items() if not k.startswith(("capacity", "balance", "surplusTao"))}
        await self.refresh(Node({**failing, "getUid(uint16,bytes32)(bool,uint16)": (False, 0)}))
        row = await self.db.fetchrow("SELECT * FROM operator_state")
        self.assertEqual((int(row["capacity_wei"]), row["uid"]), (0, None))
        manager = json.loads(await self.db.fetchval("SELECT data FROM chain_state WHERE name='manager'"))
        self.assertTrue(manager["custody_lost"])
        self.assertEqual(manager["surplus_wei"], "0")
        # A required value that cannot be read leaves the previous state untouched.
        with self.assertRaises(state.CallFailed):
            await self.refresh(Node({k: v for k, v in self.answers.items() if not k.startswith("totalShares")}), 3)
        self.assertEqual(await self.db.fetchval("SELECT max(block_number) FROM chain_state"), 2)

    async def test_replaced_subnet(self):
        for current, replaced in ((50, False), (90, True), (None, None)):
            await self.refresh(Node({
                **self.answers, "windingDown()(bool)": False, "subnetRegisteredAt()(uint64)": 50,
                "getNetworkRegistrationBlock(uint16)(uint64)": current}))
            manager = json.loads(await self.db.fetchval("SELECT data FROM chain_state WHERE name='manager'"))
            self.assertEqual((manager["winding_down"], manager["subnet_replaced"]), (False, replaced))

    async def test_metagraph_interval_and_missing_stakes(self):
        node = Node(self.answers)
        await self.refresh(node, 2)
        await self.refresh(node, 3)
        self.assertEqual(node.requests, 3)
        await self.refresh(node, 27)
        self.assertEqual(node.requests, 5)
        with self.assertLogs("confluxia.state", "ERROR"):
            await self.refresh(Node({**self.answers, "totalShares()(uint256)": 9999}), 28)

    async def pay(self, number, sender, gas, *, age="1 hour", **logs):
        """Add one direct pool transaction in its own block."""
        tx_hash = bytes([200 + number]) * 32
        await self.db.execute("INSERT INTO indexed_blocks VALUES ($1, $2, $3, now() - $4::text::interval)",
                              CHAIN, number, tx_hash, age)
        await self.db.execute(
            """INSERT INTO contract_transactions (chain_id, tx_hash, block_number, tx_index, sender, destination,
               selector, value_wei, successful, gas_cost_wei) VALUES ($1, $2, $3, 0, $4, $5, '', 0, true, $6)""",
            CHAIN, tx_hash, number, sender, POOL, gas)
        for index, (name, arguments) in enumerate(logs.items()):
            await self.db.execute(
                "INSERT INTO contract_logs VALUES ($1, $2, $3, $4, '{}', '', $5, $6)", CHAIN, tx_hash, index,
                MANAGER if name == "ProtocolFeeAccrued" else POOL, name, json.dumps(arguments))
        return tx_hash

    async def test_rewards(self):
        other = Signer()
        wallet = other.wallet.address.lower()
        await self.db.execute("INSERT INTO miner_addresses VALUES ($1, $2, $3)", CHAIN, wallet, other.hotkey)
        await self.db.execute("INSERT INTO relay_operators VALUES ($1, $2, $3)", MANAGER, self.operator, self.miner.hotkey)

        def withdrawal(recipient):
            return {"to": recipient, "nullifierHash": HASH, "relayer": self.operator, "fee": "777"}

        fee = {"source": POOL, "amount": "500"}
        await self.pay(10, wallet, 1000, Deposit={"leafIndex": "7"})
        await self.pay(11, wallet, 2000, ProtocolFeeAccrued=fee, Withdrawal=withdrawal(wallet))
        # None of these earn anything: before the epoch (it has 15 blocks), no pool event, or an unlinked sender and recipient.
        await self.pay(3, wallet, 9999, Deposit={"leafIndex": "8"})
        await self.pay(13, wallet, 9999)
        await self.pay(14, ADMIN, 9999, ProtocolFeeAccrued=fee, Withdrawal=withdrawal(ADMIN))
        # One relay for another miner's wallet, and one for the relayer's own wallet.
        for number, recipient in ((15, wallet), (16, self.operator)):
            tx = await self.pay(number, self.operator, 10_000, ProtocolFeeAccrued=fee, Withdrawal=withdrawal(recipient))
            await self.db.execute(
                """INSERT INTO relay_jobs (id, ticket, manager, operator, hotkey, pool, recipient, amount, fee, state, tx, settled)
                   VALUES ($1, $2, $3, $4, $5, $6, $7, 1, 1, 'finalized', $2, now())""",
                uuid4(), tx, MANAGER, self.operator, self.miner.hotkey, POOL, recipient)

        await self.pay(20, ADMIN, 0)  # The epoch's block.
        # Later activity belongs to the next epoch, but a miner already sees it in its own report.
        await self.pay(21, wallet, 5000, age="0 hours", Deposit={"leafIndex": "9"})

        async def scores(alpha_rao, **options):
            await self.db.execute("DELETE FROM epoch_weights")
            await self.db.execute("DELETE FROM epoch_inputs")
            node = Node({**self.answers, "alpha(address)(uint256)": alpha_rao}, owner=hotkey_public_key(self.validator.hotkey))
            await self.refresh(node, 30)
            with self.client(validator_hotkeys={self.validator.hotkey}, **options) as client:
                response = client.post("/v1/validators/weights", json=self.validator.proof(client, "validator_weights"))
                mine = client.post("/v1/miner/status", json=self.miner.proof(client, "miner_status")).json()
                theirs = client.post("/v1/miner/status", json=other.proof(client, "miner_status")).json()
            self.assertEqual(response.json()["epoch_block"], 20)
            rows = {row["hotkey"]: row for row in response.json()["scores"]}
            # A miner's own report is the epoch in progress: what comes after the last epoch's block.
            # Only the other miner's wallet paid gas after block 20.
            self.assertEqual((mine["epoch_since_block"], mine["reward_epoch"]), (20, None))
            self.assertEqual((mine["epoch_number"], mine["last_epoch_number"]), (2, 1))
            # The epoch before it is in the report too: blocks 6 to 20 with 15-block epochs.
            self.assertEqual(mine["reward_last_epoch"]["traffic_gas_wei"], "0") if mine["reward_last_epoch"] else None
            self.assertEqual(theirs["reward_last_epoch"]["traffic_gas_wei"], "3000")
            self.assertEqual((theirs["reward_epoch"]["traffic_gas_wei"], theirs["reward_epoch"]["gas_reward_wei"]),
                             ("5000", "5000"))
            self.assertIn(theirs["fee_reward_percent"], (150, 200))
            return rows

        # At 0.001 TAO per alpha, 50,000 alpha is worth 50 TAO: half of the full stake.
        rows = await scores(50_000 * 10**9)
        self.assertEqual({k: int(v) for k, v in rows[other.hotkey].items() if k != "hotkey"}, {
            "traffic_fees_wei": 1000, "traffic_gas_wei": 3000, "gas_reward_wei": 3000, "fee_reward_wei": 1500,
            "traffic_reward_wei": 4500, "relay_gas_wei": 0, "relay_reward_wei": 0, "owed_wei": 4500})
        # Gas counts in full. The owner's rate, from 100 to 200, scales the fee.
        await self.db.execute("INSERT INTO reward_settings(chain_id, traffic_percent) VALUES ($1, 200)", CHAIN)
        self.assertEqual((await scores(50_000 * 10**9))[other.hotkey]["fee_reward_wei"], "2000")
        await self.db.execute("DELETE FROM reward_settings")
        mine = rows[self.miner.hotkey]
        self.assertEqual((mine["relay_gas_wei"], mine["relay_reward_wei"]), ("10000", "6000"))
        self.assertEqual((mine["traffic_fees_wei"], mine["traffic_gas_wei"]), ("500", "0"))
        # Stake beyond the limit earns no more. The limit is configurable.
        self.assertEqual((await scores(10**18))[self.miner.hotkey]["relay_reward_wei"], "12000")
        rows = await scores(5 * 10**9, relay_full_stake_tao=Decimal("0.01"))
        self.assertEqual(rows[self.miner.hotkey]["relay_reward_wei"], "6000")
        await self.db.execute("UPDATE relay_operators SET paused=true")
        self.assertEqual((await scores(10**18))[self.miner.hotkey]["relay_reward_wei"], "0")

    async def test_epoch_weights(self):
        await self.pay(10, self.operator, 15 * 10**14, Deposit={"leafIndex": "7"})
        owner = hotkey_public_key(self.validator.hotkey)

        async def weights(node, block=30):
            await self.refresh(node, block)
            with self.client(validator_hotkeys={self.validator.hotkey}) as client:
                return client.post("/v1/validators/weights", json=self.validator.proof(client, "validator_weights"))

        with self.assertLogs("confluxia.state", "ERROR"):
            self.assertEqual((await weights(Node(self.answers, owner=None))).status_code, 503)
        # The epoch's block must be indexed, or every miner would look idle.
        self.assertEqual((await weights(Node(self.answers, owner=owner))).status_code, 503)
        # Another user's fee. Miners share all fees of the epoch.
        await self.pay(12, ADMIN, 0, ProtocolFeeAccrued={"source": POOL, "amount": str(3 * 10**15)})
        await self.pay(20, ADMIN, 0)
        first = (await weights(Node(self.answers, owner=owner))).json()
        # One alpha per block at 0.001 TAO, over the epoch's 15 blocks. Miners get half, which is 0.0075 TAO,
        # and the only scoring miner gets the 0.003 TAO of fees.
        self.assertEqual((first["epoch_blocks"], first["window"]), (15, "epoch"))
        self.assertEqual(first["epoch_number"], 1)
        self.assertAlmostEqual(int(first["miner_emission_epoch_wei"]) / 10**18, 0.0075)
        found = {row["hotkey"]: row["weight"] for row in first["weights"]}
        self.assertEqual(found.keys(), {self.miner.hotkey, self.validator.hotkey})
        self.assertAlmostEqual(found[self.miner.hotkey], 0.4)
        self.assertAlmostEqual(found[self.validator.hotkey], 0.6)
        # A validator can read the inputs and reach the same scores. Nobody else can.
        with self.client(validator_hotkeys={self.validator.hotkey}) as client:
            self.assertEqual(client.get("/v1/rewards/epoch").status_code, 405)
            self.assertEqual(client.post("/v1/rewards/epoch").status_code, 422)
            inputs = client.post("/v1/rewards/epoch", json=self.validator.proof(client, "validator_weights")).json()
            proof = self.validator.proof(client, "validator_weights")
            self.assertEqual(client.post("/v1/rewards/epoch?epoch_block=1", json=proof).status_code, 404)
        self.assertEqual({k: str(v["owed_wei"]) for k, v in score(inputs).items()},
                         {row["hotkey"]: row["owed_wei"] for row in first["scores"]})
        copy = Path(__file__).parents[3] / "bittensor" / "validator" / "confluxia_validator" / "scoring.py"
        if copy.is_file():
            self.assertEqual(copy.read_text(), Path(scoring.__file__).read_text())
        # A finished epoch never changes, even if prices do. The next one is calculated again.
        cheap = {**self.answers, "getAlphaPrice(uint16)(uint256)": 10**14}
        self.assertEqual((await weights(Node(cheap, owner=owner), 31)).json(), first)
        await self.pay(35, self.operator, 15 * 10**14, Deposit={"leafIndex": "8"})
        await self.pay(36, ADMIN, 0, ProtocolFeeAccrued={"source": POOL, "amount": str(10**18)})
        await self.pay(40, ADMIN, 0)
        later = (await weights(Node(cheap, epoch=40, owner=owner), 41)).json()
        self.assertEqual([(r["hotkey"], r["weight"]) for r in later["weights"]], [(self.miner.hotkey, 1)])

    async def test_epoch_price_is_the_average_of_its_blocks(self):
        owner = hotkey_public_key(self.validator.hotkey)
        await self.pay(20, ADMIN, 0)
        node = Node(self.answers, owner=owner)
        # Each block has its own price: the block number in units of 10**14 wei.
        plain = node.answer
        price = keccak(text="getAlphaPrice(uint16)")[:4].hex()
        node.answer = lambda data, block: (
            {"result": "0x" + encode(["uint256"], [int(block, 16) * 10**14]).hex()}
            if data.startswith(price) else plain(data, block))
        await self.refresh(node, 12)
        await self.refresh(node, 30)  # Every block since the last refresh is read, not only this one.
        self.assertEqual(await self.db.fetchval("SELECT count(*) FROM block_prices"), 30)
        with self.client(validator_hotkeys={self.validator.hotkey}) as client:
            inputs = client.post("/v1/rewards/epoch", json=self.validator.proof(client, "validator_weights")).json()
        # Blocks 6 to 20 average 13. The emission is valued at that price instead of the current 30.
        self.assertEqual((inputs["alpha_price_wei"], inputs["alpha_price_block"], inputs["alpha_price_blocks"]),
                         (str(13 * 10**14), 20, 15))
        self.assertAlmostEqual(int(inputs["miner_emission_epoch_wei"]) / 10**18, 15 * 13 * 10**-4 / 2)

    def test_allocation(self):
        registered = {"owner", "a", "b"}
        self.assertEqual(allocate({"a": 20, "b": 5, "gone": 70}, registered, "owner", 100, 50), {"a": 0.4, "b": 0.1, "owner": 0.5})
        self.assertEqual(allocate({}, registered, "owner", 100, 50), {"owner": 1})
        self.assertEqual(allocate({"a": 3, "b": 1}, registered, "owner", 100, 0), {"owner": 1})
        # Fees above the emission are capped at it.
        self.assertEqual(allocate({"a": 3, "b": 1}, registered, "owner", 100, 500), {"a": 0.75, "b": 0.25})
        self.assertEqual(allocate({"owner": 10}, registered, "owner", 100, 40), {"owner": 1})

    async def test_validator_permit_access(self):
        await self.refresh(Node(self.answers))
        body = {"hotkey": self.validator.hotkey, "purpose": "validator_weights"}
        with self.client() as client:
            self.assertEqual(client.post("/v1/auth/challenge", json=body).status_code, 403)
        with self.client(validator_permit_access=True) as client:
            self.assertEqual(client.post("/v1/auth/challenge", json=body).status_code, 200)
            self.assertEqual(client.post("/v1/auth/challenge", json={**body, "hotkey": self.miner.hotkey}).status_code, 403)
            await self.db.execute("UPDATE chain_state SET block_time = now() - interval '1 hour'")
            self.assertEqual(client.post("/v1/auth/challenge", json=body).status_code, 403)

    async def test_reindex_keeps_linked_wallets(self):
        await self.refresh(Node(self.answers))
        await self.indexer.reindex()
        for table, count in (("indexed_blocks", 0), ("contract_logs", 0), ("chain_state", 0), ("miner_addresses", 1)):
            self.assertEqual(await self.db.fetchval(f"SELECT count(*) FROM {table}"), count)

    def test_name_is_not_part_of_the_fingerprint(self):
        before = load_contracts(self.file)[1]
        self.file.write_text(self.file.read_text().replace("TAOConfluxia_1", "renamed"))
        self.assertEqual(load_contracts(self.file)[1], before)
