"""Decode direct pallet EVM calls, independently of Frontier's Ethereum receipts."""
import asyncio
from collections import defaultdict

from hexbytes import HexBytes
from scalecodec.base import RuntimeConfigurationObject, ScaleBytes
from scalecodec.type_registry import load_type_registry_preset
from scalecodec.types import Vec

SYSTEM_EVENTS = "0x26aa394eea5630e07c48ae0c9558cef780d41e5e16056765bc8461851072c9d7"


class BinaryVec(Vec):
    def process(self):
        value = super().process()
        # Preserve Vec<u8> even if these bytes happen to be valid UTF-8.
        if isinstance(self.value_object, (bytes, bytearray)):
            return "0x" + self.value_object.hex()
        return value


class Decoder:
    def __init__(self, metadata):
        self.runtime = RuntimeConfigurationObject()
        self.runtime.update_type_registry(load_type_registry_preset("core"))
        self.metadata = self.runtime.create_scale_object("MetadataVersioned", data=ScaleBytes(metadata))
        self.metadata.decode()
        self.runtime.type_registry["types"]["vec"] = BinaryVec
        self.runtime.add_portable_registry(self.metadata)
        system = self.metadata.get_metadata_pallet("System")
        self.events = system.get_storage_function("Events").get_value_type_string()

    def decode(self, kind, value):
        return self.runtime.create_scale_object(
            kind, data=ScaleBytes(value), metadata=self.metadata,
        ).decode()


def native_records(calls, events, block_hash):
    by_index = defaultdict(list)
    for index, event in enumerate(events):
        by_index[event["extrinsic_idx"]].append((index, event))
    for index, ext, args in calls:
        logs = []
        outcome = None
        for position, event in by_index[index]:
            key = event["module_id"], event["event_id"]
            if key == ("EVM", "Log"):
                log = event["attributes"]["log"]
                logs.append(dict(address=log["address"], logIndex=position,
                                 topics=list(map(HexBytes, log["topics"])), data=HexBytes(log["data"])))
            elif key == ("EVM", "Executed"):
                outcome = True
            elif key in (("EVM", "ExecutedFailed"), ("System", "ExtrinsicFailed")):
                outcome = False
        if outcome is None:
            raise ValueError("Missing native EVM execution outcome")
        yield dict(hash=HexBytes(ext["extrinsic_hash"]), sender=args["source"].lower(),
                   destination=args["target"].lower(), input=HexBytes(args["input"]),
                   value=args["value"], index=index, successful=outcome, logs=logs if outcome else [],
                   signer=ext.get("address"), native_block=HexBytes(block_hash))


class NativeReader:
    def __init__(self, request, contracts):
        self.request = request
        self.contracts = contracts
        self.lock = asyncio.Lock()
        self.version = self.decoder = None

    async def rpc(self, eth, method, *params):
        response = await self.request(eth.w3.provider.make_request, method, list(params))
        if response.get("result") is None:
            raise RuntimeError(f"{method} unavailable: {response.get('error', 'missing archive data')}")
        return response["result"]

    async def read(self, eth, number):
        block_hash = await self.rpc(eth, "chain_getBlockHash", number)
        block = (await self.rpc(eth, "chain_getBlock", block_hash))["block"]
        if int(block["header"]["number"], 16) != number:
            raise ValueError("Unexpected native block height")
        # H160 targets are stored verbatim in SCALE. Avoid decoding unrelated traffic.
        targets = [a[2:] for a, c in self.contracts.items() if c.start_block <= number]
        candidates = [(i, raw) for i, raw in enumerate(block["extrinsics"])
                      if any(a in raw for a in targets)]
        if not candidates:
            return []
        parent = block["header"]["parentHash"]
        version = (await self.rpc(eth, "state_getRuntimeVersion", parent))["specVersion"]
        async with self.lock:
            if self.version != version:
                encoded = await self.rpc(eth, "state_getMetadata", parent)
                self.decoder = await asyncio.to_thread(Decoder, encoded)
                self.version = version
            decoder = self.decoder
        calls = []
        for i, raw in candidates:
            ext = decoder.decode("Extrinsic", raw)
            call = ext["call"]
            if (call["call_module"], call["call_function"]) != ("EVM", "call"):
                continue
            args = {a["name"]: a["value"] for a in call["call_args"]}
            if args["target"].lower()[2:] in targets:
                calls.append((i, ext, args))
        if not calls:
            return []
        raw_events = await self.rpc(eth, "state_getStorage", SYSTEM_EVENTS, block_hash)
        events = await asyncio.to_thread(decoder.decode, decoder.events, raw_events)
        return list(native_records(calls, events, block_hash))
