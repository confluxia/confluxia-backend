import asyncio
import json
import os
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode, urlsplit, urlunsplit
from uuid import uuid4

import asyncpg
import sr25519
from eth_account import Account
from eth_account.messages import encode_defunct
from fastapi.testclient import TestClient
from pydantic import TypeAdapter
from scalecodec.utils.ss58 import ss58_encode

from confluxia.abi import calldata
from confluxia.api import create_app
from confluxia.config import IndexerSettings, Settings
from confluxia.db import initialize_schema
from confluxia.indexer import DEPOSIT, WITHDRAWAL, Indexer
from confluxia.relay import WITHDRAW
from confluxia.schemas import RESPONSES

# Every successful answer in any test must have the shape that the API docs show.
CHECKED = set()
send = TestClient.send


def checked_send(client, request, **options):
    response = send(client, request, **options)
    parts = request.url.path.split("/")
    for route, shape in RESPONSES.items():
        method, path = route.split(" ")
        pattern = path.split("/")
        if (response.status_code == 200 and method == request.method and len(pattern) == len(parts)
                and all(a == b or a.startswith("{") for a, b in zip(pattern, parts))):
            TypeAdapter(shape).validate_json(response.content)
            CHECKED.add(route)
            break
    return response


TestClient.send = checked_send

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
POOL = "0xd65cf68d25d5885c74a016ab12eb3c1956437d7d"
OTHER_POOL = "0xa71e2f77e5cd3229ed07f35e518de93d1cd81a3f"
PROXY = "0x" + "02" * 20
CHAIN_ID = 945
DENOMINATION = 10**18
FIRST_BLOCK = 8_658_960
DEPOSIT_BLOCK = 8_658_966
TIP = DEPOSIT_BLOCK + 2


def digest(number: int) -> bytes:
    return number.to_bytes(32, "big")


class SimulatedEvm:
    def __init__(self):
        self.blocks = {}
        self.receipts = {}

    def add_block(self, number, timestamp, block_hash=None):
        self.blocks[number] = {
            "number": number,
            "hash": block_hash or digest(number),
            "parentHash": digest(number - 1),
            "timestamp": int(timestamp.timestamp()), "baseFeePerGas": 10,
            "transactions": [],
        }

    def add_transaction(self, number, sender, destination=POOL, event=None, recipient=None, successful=True,
                        payload=b"\xf3\x40\xfa\x01"):
        block = self.blocks[number]
        tx_index = len(block["transactions"])
        tx_hash = digest(number * 1000 + tx_index)
        block["transactions"].append({
            "hash": tx_hash, "from": sender, "input": payload, "to": destination, "value": 0,
        })
        logs = []
        if event:
            data = b"\x00" * 64
            if recipient:
                data = b"\x00" * 12 + bytes.fromhex(recipient[2:]) + b"\x00" * 64
            topics = [event]
            if event == WITHDRAWAL:
                topics.append(digest(0))
            if event == DEPOSIT:
                leaf = sum(1 for r in self.receipts.values() for log in r["logs"] if log["topics"][0] == DEPOSIT)
                topics.append(digest(leaf + 1))
                data = digest(leaf) + digest(block["timestamp"])
            logs.append({
                "address": POOL, "data": data, "topics": topics, "logIndex": tx_index,
                "blockNumber": number, "blockHash": block["hash"], "transactionHash": tx_hash, "removed": False,
            })
        self.receipts[tx_hash] = {
            "contractAddress": None, "blockHash": block["hash"], "transactionHash": tx_hash,
            "transactionIndex": tx_index, "gasUsed": 22_000, "effectiveGasPrice": 50, "status": int(successful), "logs": logs,
        }
        return tx_hash

    async def get_block(self, number, full_transactions=False):
        return self.blocks[number]

    async def get_logs(self, params):
        return [
            log for number in range(params["fromBlock"], params["toBlock"] + 1)
            for tx in self.blocks[number]["transactions"] for log in self.receipts[tx["hash"]]["logs"]
        ]

    async def get_transaction_receipt(self, tx_hash):
        return self.receipts[tx_hash]


class Signer:
    def __init__(self):
        self.wallet = Account.create()
        self.keypair = sr25519.pair_from_seed(os.urandom(32))
        self.hotkey = ss58_encode(self.keypair[0], ss58_format=42)

    def proof(self, client, purpose, include_wallet=False):
        body = {"hotkey": self.hotkey, "purpose": purpose}
        if include_wallet:
            body["evm_address"] = self.wallet.address
        challenge = client.post("/v1/auth/challenge", json=body)
        challenge.raise_for_status()
        message = challenge.json()["message"].encode()
        proof = {
            "challenge_id": challenge.json()["challenge_id"],
            "hotkey_signature": "0x" + sr25519.sign(self.keypair, message).hex(),
        }
        if include_wallet:
            signature = self.wallet.sign_message(encode_defunct(primitive=message)).signature
            proof["evm_signature"] = "0x" + signature.hex().removeprefix("0x")
        return proof


@unittest.skipUnless(TEST_DATABASE_URL, "Set TEST_DATABASE_URL to run against PostgreSQL")
class BackendTest(unittest.TestCase):
    async def provision(self):
        connection = await asyncpg.connect(TEST_DATABASE_URL)
        try:
            await connection.execute(f'CREATE SCHEMA "{self.schema}"')
        finally:
            await connection.close()

        connection = await asyncpg.connect(self.database_url)
        try:
            await initialize_schema(connection)
            await connection.execute("INSERT INTO indexed_chains VALUES ($1, $2)", CHAIN_ID, self.indexer.fingerprint)
            pools = {POOL: DENOMINATION, OTHER_POOL: 2 * DENOMINATION}
            await self.indexer.index_batch(connection, self.evm, pools, FIRST_BLOCK, TIP, None)
            return await connection.fetchrow(
                """SELECT count(*) AS transactions, count(*) FILTER (WHERE NOT successful) AS reverted,
                          min(gas_cost_wei)::bigint AS gas_cost
                   FROM contract_transactions""",
            )
        finally:
            await connection.close()

    async def drop_schema(self):
        connection = await asyncpg.connect(TEST_DATABASE_URL)
        try:
            await connection.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')
        finally:
            await connection.close()

    async def reorganize(self):
        connection = await asyncpg.connect(self.database_url)
        try:
            tip = await connection.fetchrow("SELECT number, hash FROM indexed_blocks ORDER BY number DESC LIMIT 1")
            self.evm.add_block(TIP, datetime.now(UTC), block_hash=digest(TIP + 100))
            await self.indexer.rewind(connection, self.evm, tip)
            await self.indexer.index_batch(connection, self.evm, {POOL: DENOMINATION}, TIP, TIP, digest(TIP - 1))
        finally:
            await connection.close()

    def setUp(self):
        self.schema = "confluxia_test_" + uuid4().hex
        parsed = urlsplit(TEST_DATABASE_URL)
        query = "&".join(filter(None, [parsed.query, urlencode({"search_path": self.schema})]))
        self.database_url = urlunsplit(parsed._replace(query=query))
        self.addCleanup(lambda: asyncio.run(self.drop_schema()))

        self.deployment = Path(__file__).with_name("deployment.json")
        self.indexer = Indexer(IndexerSettings(
            database_url=self.database_url, rpc_url="http://localhost:8545", contracts_file=self.deployment,
        ))
        self.evm = SimulatedEvm()
        now = datetime.now(UTC)
        for number in range(FIRST_BLOCK, DEPOSIT_BLOCK + 1):
            self.evm.add_block(number, now - timedelta(days=2, minutes=DEPOSIT_BLOCK - number))
        self.evm.add_block(TIP - 1, now - timedelta(hours=2))
        self.evm.add_block(TIP, now - timedelta(minutes=2))

    def test_activity_filters(self):
        caller, recipient = Account.create().address, Account.create().address
        withdraw = calldata(WITHDRAW, b"", digest(1), digest(2), recipient, caller, 0, 0)
        self.evm.add_transaction(TIP - 1, caller, payload=withdraw, successful=False)
        self.evm.add_transaction(TIP, recipient, event=DEPOSIT, payload=calldata("deposit(bytes32)", digest(3)))
        self.evm.add_transaction(TIP, caller, event=WITHDRAWAL, recipient=recipient, payload=withdraw)
        proxy = self.evm.add_transaction(TIP, caller, PROXY, event=WITHDRAWAL, recipient=recipient)
        # A second withdrawal in the same transaction pays a different wallet from a different pool.
        logs = self.evm.receipts[proxy]["logs"]
        logs.append({**logs[0], "address": OTHER_POOL, "logIndex": 3,
                     "data": bytes(12) + bytes.fromhex(caller[2:]) + bytes(64)})
        asyncio.run(self.provision())
        config = Settings(database_url=self.database_url, auth_audience="http://testserver",
                          contracts_file=self.deployment)
        with TestClient(create_app(config)) as client:
            def activity(**params):
                result = client.get("/v1/activity", params=params)
                self.assertEqual(result.status_code, 200, result.text)
                return result.json()

            filters = dict(method="withdraw", caller=caller, pool=POOL, recipient=recipient, block_number=TIP)
            first = activity(**filters, limit=1)
            item, = first["items"]
            self.assertEqual(item["tx_hash"], "0x" + proxy.hex())
            self.assertEqual(client.get("/v1/transactions/" + item["tx_hash"]).json(), item)
            second = activity(**filters, limit=1, cursor=first["next_cursor"])
            self.assertIsNone(second["next_cursor"])
            self.assertEqual(second["items"][0]["arguments"]["_recipient"], recipient.lower())
            self.assertEqual(len(activity(recipient=recipient)["items"]), 3)
            self.assertFalse(activity(method="withdraw", block_number=TIP - 1)["items"][0]["successful"])
            self.assertEqual(len(activity(method="deposit", caller=recipient)["items"]), 1)
            self.assertEqual(activity(pool=OTHER_POOL, recipient=recipient)["items"], [])
            self.assertEqual(len(activity(pool=OTHER_POOL, recipient=caller)["items"]), 1)
            self.assertEqual(activity(method="withdraw", caller=recipient)["items"], [])
            self.assertEqual(activity(block_number=0)["items"], [])
            self.assertEqual(activity(tx_hash="0x" + proxy.hex())["items"], [item])
            self.assertEqual(activity(tx_hash="0x" + proxy.hex().upper(), caller=recipient)["items"], [])
            self.assertEqual(activity(tx_hash="0x" + "00" * 32)["items"], [])
            self.assertEqual(activity(pool=POOL, caller=caller), activity(contract=POOL, sender=caller))

            for params in (dict(method="deposit", recipient=recipient), dict(recipient="invalid"),
                           dict(caller="invalid"), dict(pool="invalid"), dict(block_number=-1),
                           dict(block_number=2**63), dict(caller=caller, sender=recipient), dict(tx_hash="0x12"),
                           dict(pool=POOL, contract=OTHER_POOL)):
                with self.subTest(params=params):
                    self.assertEqual(client.get("/v1/activity", params=params).status_code, 422)

    def test_indexing_volume_signatures_and_privacy(self):
        alice, bob, validator = Signer(), Signer(), Signer()
        self.evm.add_transaction(DEPOSIT_BLOCK, alice.wallet.address, event=DEPOSIT)
        self.evm.add_transaction(TIP - 1, bob.wallet.address, event=DEPOSIT)
        self.evm.add_transaction(TIP, alice.wallet.address, event=DEPOSIT)
        self.evm.add_transaction(TIP, bob.wallet.address, PROXY, event=WITHDRAWAL, recipient=alice.wallet.address)
        self.evm.add_transaction(TIP, bob.wallet.address, successful=False)
        counts = asyncio.run(self.provision())
        self.assertEqual(dict(counts), {"transactions": 5, "reverted": 1, "gas_cost": 220_000})

        config = Settings(
            database_url=self.database_url, auth_audience="http://testserver", validator_hotkeys={validator.hotkey},
            contracts_file=self.deployment,
        )
        attachment = "/v1/miner/addresses"
        query_addresses = "/v1/miner/addresses/query"
        with TestClient(create_app(config)) as client:
            path = f"/v1/pools/{POOL}/deposits"
            self.assertEqual(client.get(path + "?start=1&limit=1").json(),
                             [{"leafIndex": 1, "commitment": "0x" + digest(2).hex()}])
            self.assertEqual(client.get(path + "?start=3").json(), [])
            self.assertEqual(client.get(path + "?limit=2049").status_code, 422)
            page = client.get("/v1/activity", params={"limit": 2, "contract": POOL}).json()
            self.assertEqual(len(page["items"]), 2)
            self.assertFalse(page["items"][0]["successful"])
            self.assertEqual(page["items"][1]["events"][0]["name"], "Withdrawal")
            second = client.get("/v1/activity", params={"cursor": page["next_cursor"]}).json()
            self.assertEqual(len(second["items"]), 3)
            self.assertIsNone(second["next_cursor"])
            self.assertEqual(client.get("/v1/activity?cursor=bad").status_code, 422)
            self.assertEqual(len(client.get("/v1/activity", params={"sender": bob.wallet.address})
                                 .json()["items"]), 3)
            response = client.get("/v1/volume").json()
            self.assertEqual(response["indexed_through"]["block_number"], TIP)
            self.assertEqual(len(response["series"]), 24)
            self.assertEqual(sum(r["transactions"] for r in response["series"]), 3)
            for period in ("1h", "24h", "7d", "30d", "all"):
                data = client.get("/v1/volume", params={"period": period}).json()
                for key in ("deposit_wei", "withdrawal_wei"):
                    self.assertEqual(sum(int(r[key]) for r in data["series"]), int(data["windows"][period][key]))
            self.assertEqual(response["indexed_from"]["block_number"], FIRST_BLOCK)
            self.assertEqual(response["pools"][POOL], response["windows"])
            self.assertEqual(response["windows"]["1h"]["total_wei"], str(2 * DENOMINATION))
            self.assertEqual(response["windows"]["24h"]["total_wei"], str(3 * DENOMINATION))
            self.assertEqual(response["windows"]["all"]["total_wei"], str(4 * DENOMINATION))
            self.assertNotIn(alice.wallet.address.lower(), json.dumps(response))

            alice_proof = alice.proof(client, "attach_address", include_wallet=True)
            bob_proof = bob.proof(client, "attach_address", include_wallet=True)
            invalid_proof = {**alice_proof, "evm_signature": bob_proof["evm_signature"]}
            self.assertEqual(client.post(attachment, json=invalid_proof).status_code, 401)
            self.assertEqual(client.post(attachment, json=alice_proof).status_code, 200)
            self.assertEqual(client.post(attachment, json=alice_proof).status_code, 401)
            self.assertEqual(client.post(attachment, json=bob_proof).status_code, 200)
            board = client.get("/v1/leaderboard").json()
            self.assertEqual([int(row["volume_wei"]) for row in board["items"]], [2 * DENOMINATION, DENOMINATION])
            self.assertEqual([row["hotkey"] for row in board["items"]], [alice.hotkey, bob.hotkey])
            self.assertTrue(all(set(row) == {"hotkey", "volume_wei", "uid", "reward_wei", "actual_reward_wei"} for row in board["items"]))
            self.assertNotIn(alice.wallet.address.lower(), json.dumps(board).lower())
            self.assertEqual(client.get("/v1/miner/addresses/query").status_code, 405)
            self.assertEqual(client.post("/v1/miner/addresses/query", json={"hotkey": alice.hotkey}).status_code, 422)
            self.assertNotIn(bob.wallet.address.lower(), json.dumps(board))
            self.assertEqual(len(client.get("/v1/leaderboard?limit=1").json()["items"]), 1)
            duplicate_claim = Signer()
            duplicate_claim.wallet = alice.wallet
            refused = client.post("/v1/auth/challenge", json={
                "hotkey": duplicate_claim.hotkey, "purpose": "attach_address", "evm_address": alice.wallet.address})
            self.assertEqual(refused.status_code, 409)

            alice_query = alice.proof(client, "list_addresses")
            self.assertEqual(client.post("/v1/miner/status", json=alice_query).status_code, 401)
            forged = {**alice_query, "hotkey_signature": bob_proof["hotkey_signature"]}
            self.assertEqual(client.post(query_addresses, json=forged).status_code, 401)
            result = client.post(query_addresses, json=alice_query)
            self.assertEqual(result.headers["Cache-Control"], "no-store")
            self.assertEqual([address["evm_address"] for address in result.json()["addresses"]], [alice.wallet.address.lower()])
            self.assertEqual(result.json()["windows"]["24h"]["total_wei"], str(2 * DENOMINATION))
            result = client.post(query_addresses, json=bob.proof(client, "list_addresses")).json()
            self.assertEqual([address["evm_address"] for address in result["addresses"]], [bob.wallet.address.lower()])

            refused = client.post("/v1/auth/challenge", json={"hotkey": bob.hotkey, "purpose": "validator_weights"})
            self.assertEqual(refused.status_code, 403)

            asyncio.run(self.reorganize())
            self.assertEqual(client.get("/v1/volume").json()["windows"]["1h"]["total_wei"], "0")
