import argparse
import asyncio
import logging
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import asyncpg
from eth_utils import keccak, to_checksum_address
from web3 import AsyncHTTPProvider, AsyncWeb3, WebSocketProvider
from web3.exceptions import Web3RPCError

from .abi import unpack
from .native import NativeReader
from .config import IndexerSettings, load_contracts
from .db import initialize_schema
from .state import StateReader

logger = logging.getLogger(__name__)
DEPOSIT = keccak(text="Deposit(bytes32,uint32,uint256)")
WITHDRAWAL = keccak(text="Withdrawal(address,bytes32,address,uint256)")
DENOMINATION_SELECTOR = keccak(text="denomination()")[:4]
NETUID_SELECTOR = keccak(text="NETUID()")[:4]


class ChainChanged(RuntimeError):
    pass


class IndexerConfigurationError(RuntimeError):
    pass


@asynccontextmanager
async def open_rpc(url: str):
    if url.startswith(("ws://", "wss://")):
        async with AsyncWeb3(WebSocketProvider(url, request_timeout=30)) as client:
            yield client
        return

    provider = AsyncHTTPProvider(url, request_kwargs={"timeout": 30})
    try:
        yield AsyncWeb3(provider)
    finally:
        await provider.disconnect()


def volume_from_log(log, sender: str) -> tuple[str, bool] | None:
    topics = log["topics"]
    if not topics:
        return None
    if topics[0] == DEPOSIT:
        return sender, True
    if topics[0] == WITHDRAWAL:
        # The recipient is the first ABI-encoded value in the log's data.
        return "0x" + bytes(log["data"])[12:32].hex(), False
    return None


class Indexer:
    def __init__(self, settings: IndexerSettings):
        self.settings = settings
        self.contracts, self.fingerprint = load_contracts(settings.contracts_file)
        self.first_block = min(contract.start_block for contract in self.contracts.values())
        self.chain_id = settings.chain_id
        self.native = NativeReader(self.request, self.contracts)
        self.concurrency = asyncio.Semaphore(settings.rpc_concurrency)
        self.next_request = 0.0
        self.state = StateReader(
            self.request, self.contracts, self.chain_id, settings.netuid, settings.metagraph_blocks,
        )

    async def request(self, method, *args, **kwargs):
        async with self.concurrency:
            if self.settings.rpc_rate:
                # Stay below the proxy's request limit while catching up.
                now = asyncio.get_running_loop().time()
                wait = max(0.0, self.next_request - now)
                self.next_request = now + wait + 1 / self.settings.rpc_rate
                await asyncio.sleep(wait)
            return await method(*args, **kwargs)

    async def get_logs(self, eth, first: int, last: int):
        addresses = [
            to_checksum_address(contract.address)
            for contract in self.contracts.values()
            if contract.start_block <= last
        ]
        try:
            return await self.request(eth.get_logs, {
                "address": addresses,
                "fromBlock": first,
                "toBlock": last,
            })
        except Web3RPCError as error:
            message = str(error).lower()
            if first == last or not any(
                text in message for text in ("block range", "too many results", "query returned more")
            ):
                raise
        middle = (first + last) // 2
        left = await self.get_logs(eth, first, middle)
        right = await self.get_logs(eth, middle + 1, last)
        return left + right

    async def rewind(self, connection, eth, tip) -> None:
        low = await connection.fetchval("SELECT min(number) FROM indexed_blocks WHERE chain_id=$1", self.chain_id)
        high = tip["number"] - 1
        while low <= high:
            middle = (low + high) // 2
            stored = await connection.fetchval(
                "SELECT hash FROM indexed_blocks WHERE chain_id = $1 AND number = $2",
                self.chain_id, middle,
            )
            canonical = await eth.get_block(middle)
            if canonical["hash"] == stored:
                low = middle + 1
            else:
                high = middle - 1

        async with connection.transaction():
            await connection.execute("""UPDATE relay_jobs j SET state='quarantined',settled=NULL
                FROM contract_transactions t WHERE t.chain_id=$1 AND t.block_number>$2
                AND t.tx_hash=j.tx AND j.state='finalized'""", self.chain_id, high)
            await connection.execute(
                "DELETE FROM indexed_blocks WHERE chain_id = $1 AND number > $2", self.chain_id, high,
            )
            for table in ("chain_state", "operator_state"):
                await connection.execute(
                    f"DELETE FROM {table} WHERE chain_id = $1 AND block_number > $2", self.chain_id, high,
                )
        logger.warning("Chain reorganized. Removed indexed blocks after %s", high)

    async def receipts(self, eth, candidates):
        # Keep only a bounded window of receipt tasks and payloads in memory.
        width = self.settings.rpc_concurrency
        for offset in range(0, len(candidates), width):
            window = candidates[offset:offset + width]
            async with asyncio.TaskGroup() as group:
                requests = [
                    group.create_task(self.request(eth.get_transaction_receipt, tx["hash"]))
                    for _, tx, *_ in window
                ]
            for candidate, task in zip(window, requests, strict=True):
                yield candidate, task.result()

    async def index_batch(self, connection, eth, denominations, first, last, parent_hash, *, native=None) -> None:
        # Check both ends of the RPC reads against one contiguous chain before committing.
        async with asyncio.TaskGroup() as group:
            native_requests = {
                n: group.create_task(native.read(eth, n))
                for n in range(first, last + 1) if native
            }
            block_requests = [
                group.create_task(self.request(eth.get_block, number, full_transactions=True))
                for number in range(first, last + 1)
            ]
        blocks = [request.result() for request in block_requests]
        blocks_by_number = {}
        block_rows = []
        for number, block in zip(range(first, last + 1), blocks, strict=True):
            if block["number"] != number or (parent_hash is not None and block["parentHash"] != parent_hash):
                raise ChainChanged("EVM block history changed during indexing")
            parent_hash = block["hash"]
            blocks_by_number[number] = block
            block_rows.append((
                self.chain_id, number, bytes(parent_hash),
                datetime.fromtimestamp(block["timestamp"], tz=UTC),
            ))

        event_transactions = defaultdict(lambda: defaultdict(set))
        for event in await self.get_logs(eth, first, last):
            block_number = event["blockNumber"]
            if (event.get("removed", False) or block_number not in blocks_by_number
                    or event["blockHash"] != blocks_by_number[block_number]["hash"]):
                raise ChainChanged("EVM logs did not match the scanned blocks")
            contract = self.contracts[event["address"].lower()]
            if block_number >= contract.start_block:
                event_transactions[block_number][bytes(event["transactionHash"])].add(event["logIndex"])

        deployment_blocks = {contract.start_block for contract in self.contracts.values()}
        tx_candidates = []
        for block in blocks:
            number = block["number"]
            log_transactions = event_transactions[number]
            for tx in block["transactions"]:
                tx_hash = bytes(tx["hash"])
                destination = tx["to"].lower() if tx["to"] else None
                contract = self.contracts.get(destination)
                direct = contract is not None and number >= contract.start_block
                expected_logs = log_transactions.pop(tx_hash, set())
                if direct or expected_logs or (destination is None and number in deployment_blocks):
                    tx_candidates.append((block, tx, destination, direct, expected_logs))
            if log_transactions:
                raise ChainChanged("EVM logs referenced transactions missing from the scanned blocks")

        tx_rows, log_rows, volume_rows = [], [], []

        def record(number, tx_hash, index, sender, destination, created, payload, value,
                   successful, gas_used, events, direct, native_block=None, signer=None, gas_cost=None):
            selector = payload[:4] if destination else b""
            decoded = unpack(selector, payload[4:]) if direct else (None, None)
            tx_rows.append((
                self.chain_id, tx_hash, number, index, sender, destination, created, selector,
                value, successful, gas_used, payload, *decoded, native_block, signer, gas_cost,
            ))
            for event in events:
                address = event["address"].lower()
                if address not in self.contracts or number < self.contracts[address].start_block:
                    continue
                topics = event["topics"]
                decoded = unpack(bytes(topics[0]), bytes(event["data"]), topics[1:]) if topics else (None, None)
                event_key = (self.chain_id, tx_hash, event["logIndex"])
                log_rows.append((
                    *event_key, address, [bytes(topic) for topic in event["topics"]], bytes(event["data"]), *decoded,
                ))
                if successful and address in denominations and (volume := volume_from_log(event, sender)):
                    participant, is_deposit = volume
                    volume_rows.append((
                        *event_key, block_rows[number - first][3], participant, is_deposit, denominations[address],
                    ))

        async for candidate, receipt in self.receipts(eth, tx_candidates):
            block, tx, destination, direct, expected_logs = candidate
            number = block["number"]
            tx_hash = bytes(tx["hash"])
            if receipt["blockHash"] != block["hash"] or receipt["transactionHash"] != tx_hash:
                raise ChainChanged("EVM receipt did not match the scanned transaction")
            sender = tx["from"].lower()
            created = receipt["contractAddress"].lower() if receipt["contractAddress"] else None
            successful = receipt["status"] == 1
            events = [
                event for event in receipt["logs"]
                if (contract := self.contracts.get(event["address"].lower()))
                and number >= contract.start_block
            ]
            if not expected_logs.issubset(event["logIndex"] for event in events):
                raise ChainChanged("EVM receipt was missing logs returned by the block query")
            deployment = self.contracts.get(created)
            tracked_creation = deployment is not None and number == deployment.start_block
            if not (direct or events or tracked_creation):
                continue
            prices = [price for price in (receipt.get("effectiveGasPrice"), block.get("baseFeePerGas")) if price is not None]
            record(number, tx_hash, receipt["transactionIndex"], sender, destination, created,
                   bytes(tx["input"]), tx["value"], successful, receipt["gasUsed"], events, direct,
                   gas_cost=receipt["gasUsed"] * min(prices) if prices else None)

        for number, task in native_requests.items():
            for call in task.result():
                record(number, call["hash"], call["index"], call["sender"], call["destination"],
                       None, call["input"], call["value"], call["successful"], None, call["logs"],
                       True, call["native_block"], call["signer"])

        if (await self.request(eth.get_block, last))["hash"] != parent_hash:
            raise ChainChanged("EVM chain tip changed during indexing")
        async with connection.transaction():
            await connection.copy_records_to_table("indexed_blocks", records=block_rows)
            if tx_rows:
                await connection.copy_records_to_table("contract_transactions", records=tx_rows)
            if log_rows:
                await connection.copy_records_to_table("contract_logs", records=log_rows)
            if volume_rows:
                await connection.copy_records_to_table("volume_events", records=volume_rows)
        logger.info("Indexed blocks %s to %s with %s tracked transactions", first, last, len(tx_rows))

    async def follow(self, connection, eth) -> None:
        if await eth.chain_id != self.chain_id:
            raise IndexerConfigurationError("RPC chain ID differs from CHAIN_ID")
        await connection.execute(
            "INSERT INTO indexed_chains VALUES ($1, $2) ON CONFLICT DO NOTHING",
            self.chain_id, self.fingerprint,
        )
        existing = await connection.fetchval(
            "SELECT deployment_fingerprint FROM indexed_chains WHERE chain_id = $1", self.chain_id,
        )
        if existing != self.fingerprint:
            raise IndexerConfigurationError("Deployment config changed. Stop the indexer and run confluxia.indexer --reindex once")

        denominations = {}
        for contract in self.contracts.values():
            if contract.trading_pool:
                result = await self.request(eth.call, {
                    "to": to_checksum_address(contract.address), "data": DENOMINATION_SELECTOR,
                })
                if len(result) != 32 or int.from_bytes(result, "big") == 0:
                    raise IndexerConfigurationError(f"Invalid pool denomination for {contract.address}")
                denominations[contract.address] = int.from_bytes(result, "big")

        if self.state.manager:
            result = await self.request(eth.call, {
                "to": to_checksum_address(self.state.manager), "data": NETUID_SELECTOR,
            })
            if int.from_bytes(result, "big") != self.settings.netuid:
                raise IndexerConfigurationError("The relayer manager uses a different subnet than NETUID")

        while True:
            head = (await eth.get_block("finalized"))["number"]
            tip = await connection.fetchrow(
                """SELECT number, hash, block_time FROM indexed_blocks
                   WHERE chain_id = $1 ORDER BY number DESC LIMIT 1""",
                self.chain_id,
            )
            if tip is not None:
                if head < tip["number"]:
                    await asyncio.sleep(self.settings.poll_seconds)
                    continue
                if (await eth.get_block(tip["number"]))["hash"] != tip["hash"]:
                    await self.rewind(connection, eth, tip)
                    continue

            first = self.first_block if tip is None else tip["number"] + 1
            if tip is None and head >= first:
                first = await self.available_start(eth, head)
            last = min(first + self.settings.batch_size - 1, head - self.settings.confirmations)
            from .settlement import reconcile
            await reconcile(connection, self.chain_id)
            if first > last:
                if tip is not None:
                    await self.refresh_state(connection, eth, tip)
                await asyncio.sleep(self.settings.poll_seconds)
                continue

            try:
                parent_hash = tip["hash"] if tip else None
                await self.index_batch(connection, eth, denominations, first, last, parent_hash, native=self.native)
            except ChainChanged:
                logger.info("Chain changed during remote reads. Retrying from the last committed block.")
                await asyncio.sleep(self.settings.poll_seconds)

    async def refresh_state(self, connection, eth, tip) -> None:
        if await connection.fetchval(
            "SELECT block_number FROM chain_state WHERE chain_id=$1 AND name='pools'", self.chain_id,
        ) == tip["number"]:
            return
        try:
            await self.state.refresh(connection, eth, tip["number"], tip["block_time"])
        except Exception:
            # Events matter more than current state. Readers reject state that stays stale.
            logger.exception("Could not refresh contract state at block %s", tip["number"])

    async def reindex(self) -> None:
        """Drop indexed chain data for a new deployment. Linked wallets and relay jobs are kept."""
        connection = await asyncpg.connect(self.settings.database_url)
        try:
            await initialize_schema(connection)
            if not await connection.fetchval(
                "SELECT pg_try_advisory_lock(hashtextextended($1, 0))", f"confluxia-indexer:{self.chain_id}",
            ):
                raise SystemExit("Stop the running indexer first")
            async with connection.transaction():
                for table in ("indexed_blocks", "chain_state", "operator_state", "epoch_weights", "indexed_chains"):
                    await connection.execute(f"DELETE FROM {table} WHERE chain_id=$1", self.chain_id)
        finally:
            await connection.close()
        logger.info("Cleared the index for chain %s", self.chain_id)

    async def available_start(self, eth, head):
        """Locate the first retained Substrate height after warp sync or pruning."""
        low, high = self.first_block, head
        while low < high:
            middle = (low + high) // 2
            reply = await self.request(eth.w3.provider.make_request, "chain_getBlockHash", [middle])
            if "result" not in reply:
                raise RuntimeError(f"Unable to check local history: {reply.get('error')}")
            if reply["result"] is None:
                low = middle + 1
            else:
                high = middle
        logger.info("Starting from available finalized block %s", low)
        return low

    async def run(self) -> None:
        retry_delay = 2
        while True:
            connection = None
            try:
                connection = await asyncpg.connect(self.settings.database_url, command_timeout=60)
                await initialize_schema(connection)
                if await connection.fetchval(
                    "SELECT pg_try_advisory_lock(hashtextextended($1, 0))",
                    f"confluxia-indexer:{self.chain_id}",
                ):
                    async with open_rpc(self.settings.rpc_url) as rpc:
                        await self.follow(connection, rpc.eth)
                else:
                    logger.info("Another indexer is active for chain %s", self.chain_id)
                    retry_delay = self.settings.poll_seconds
            except IndexerConfigurationError:
                raise
            except Exception as error:
                if "429" in str(error):
                    retry_delay = 60
                logger.exception("Indexer interrupted. Reconnecting in %s seconds", retry_delay)
            finally:
                if connection is not None:
                    await connection.close(timeout=5)
            await asyncio.sleep(retry_delay)
            retry_delay = min(60, retry_delay * 2)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser()
    parser.add_argument("--reindex", action="store_true", help="clear indexed chain data for a new deployment, then exit")
    indexer = Indexer(IndexerSettings())
    asyncio.run(indexer.reindex() if parser.parse_args().reindex else indexer.run())
