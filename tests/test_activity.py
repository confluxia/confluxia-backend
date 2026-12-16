import json
import unittest
from pathlib import Path

from eth_abi import encode
from eth_utils import keccak

from confluxia.abi import unpack
from confluxia.native import native_records

DEPLOYMENT = Path(__file__).with_name("deployment.json")


class ActivityTest(unittest.TestCase):
    def test_decoding(self):
        commitment = bytes.fromhex("aa" * 32)
        name, arguments = unpack(keccak(text="deposit(bytes32)")[:4], commitment)
        self.assertEqual(name, "deposit")
        self.assertIn("0x" + commitment.hex(), json.loads(arguments).values())
        name, arguments = unpack(keccak(text="Deposit(bytes32,uint32,uint256)"),
                                 encode(["uint32", "uint256"], [3, 2**80]), [commitment])
        self.assertEqual(json.loads(arguments)["timestamp"], str(2**80))
        self.assertEqual(json.loads(arguments)["leafIndex"], "3")
        self.assertEqual(unpack(b"abcd", b""), (None, None))

    def test_native_outcome_and_phase(self):
        ext = dict(extrinsic_hash="0x" + "01" * 32, address="native signer")
        args = dict(source="0x" + "11" * 20, target="0x" + "22" * 20, input="0xff", value=10)
        calls = [(3, ext, args)]
        block = "0x" + "33" * 32
        log = dict(address=args["target"], topics=[], data="0xab")
        events = [
            dict(extrinsic_idx=2, module_id="EVM", event_id="ExecutedFailed"),
            dict(extrinsic_idx=3, module_id="EVM", event_id="Log", attributes={"log": log}),
            dict(extrinsic_idx=3, module_id="EVM", event_id="Executed"),
            dict(extrinsic_idx=3, module_id="System", event_id="ExtrinsicSuccess"),
        ]
        record, = native_records(calls, events, block)
        self.assertTrue(record["successful"])
        self.assertEqual(record["logs"][0]["data"], b"\xab")
        self.assertEqual(record["signer"], ext["address"])
        events[2]["event_id"] = "ExecutedFailed"
        record, = native_records(calls, events, block)
        self.assertFalse(record["successful"])
        self.assertEqual(record["logs"], [])
        with self.assertRaises(ValueError):
            list(native_records(calls, [], block))


class LoadTest(unittest.IsolatedAsyncioTestCase):
    async def test_receipt_window(self):
        import asyncio
        from confluxia.indexer import Indexer, IndexerSettings

        indexer = Indexer(IndexerSettings(_env_file=None, database_url="unused",
                                         rpc_url="http://localhost", rpc_concurrency=8, rpc_rate=0,
                                         contracts_file=DEPLOYMENT))

        class BusyBlock:
            active = peak = 0

            async def get_transaction_receipt(self, digest):
                self.active += 1
                self.peak = max(self.peak, self.active)
                await asyncio.sleep(0)
                self.active -= 1
                return digest

        eth = BusyBlock()
        candidates = [(None, {"hash": i}) for i in range(2000)]
        result = [r async for _, r in indexer.receipts(eth, candidates)]
        self.assertEqual(result, list(range(2000)))
        self.assertEqual(eth.peak, 8)

    async def test_pruned_history(self):
        from types import SimpleNamespace
        from confluxia.indexer import Indexer, IndexerSettings

        indexer = Indexer(IndexerSettings(_env_file=None, database_url="unused",
                                         rpc_url="http://localhost", contracts_file=DEPLOYMENT))
        start = 8662818

        async def rpc(method, args):
            self.assertEqual(method, "chain_getBlockHash")
            return {"result": "0x1234" if args[0] >= start else None}

        eth = SimpleNamespace(w3=SimpleNamespace(provider=SimpleNamespace(make_request=rpc)))
        self.assertEqual(await indexer.available_start(eth, start + 140), start)
