"""Copy current contract and subnet state into PostgreSQL so that API requests never reach the node.

Everything is read at one finalized block with batched eth_call requests. History
(deposits, withdrawals, fee changes) comes from the indexed events instead.
"""
import json
import logging
from hashlib import blake2b

from eth_abi import decode
from eth_utils import keccak, to_checksum_address
from scalecodec.utils.ss58 import ss58_encode

from .abi import calldata
from .config import hotkey_public_key
from .miners import forget_hotkeys, registered_uids

logger = logging.getLogger(__name__)
BATCH = 500
# The node keeps the state of the last 256 blocks, so older prices cannot be read any more.
PRICE_BACKFILL = 250


def precompile(index):
    return "0x" + index.zfill(40)


METAGRAPH, SUBNET, NEURON = precompile("802"), precompile("803"), precompile("804")
ALPHA, BALANCE = precompile("808"), precompile("80e")
ADMIN_ROLE, FREEZER_ROLE = bytes(32), keccak(text="FREEZER_ROLE")

MANAGER_FIELDS = {
    "netuid": "NETUID()(uint16)",
    "delegate": "delegate()(bytes32)",
    "withdrawal_fee_bps": "withdrawalFeeBps()(uint16)",
    "max_withdrawal_fee_bps": "MAX_WITHDRAWAL_FEE_BPS()(uint16)",
    "withdrawal_fee_delay": "WITHDRAWAL_FEE_DELAY()(uint64)",
    "execution_window": "EXECUTION_WINDOW()(uint64)",
    "max_freeze": "MAX_FREEZE()(uint64)",
    "settlement_unit": "settlementUnit()(uint256)",
    "treasury": "feeTreasury()(address)",
    "accrued_fees_wei": "accruedProtocolFees()(uint256)",
    "total_shares": "totalShares()(uint256)",
    "recorded_custody_rao": "recordedCustody()(uint256)",
    "exit_delay": "exitDelay()(uint64)",
    "pending_fee": "pendingWithdrawalFeeUpdate()(uint16,uint64)",
    "pending_exit_delay": "pendingExitDelay()(uint64,uint64)",
    "pending_delegate": "pendingDelegateUpdate()(bytes32,uint64)",
}
POOL_FIELDS = {
    "manager": "feeManager()(address)",
    "denomination_wei": "denomination()(uint256)",
    "levels": "levels()(uint32)",
    "next_index": "nextIndex()(uint32)",
    "last_root": "getLastRoot()(bytes32)",
    "zero_value": "ZERO_VALUE()(uint256)",
}
OPERATOR_FIELDS = {
    "shares": "shares(address)(uint256)",
    "unlock_at": "unlockAt(address)(uint256)",
    "evidence": "frozen(address)(bytes32)",
    "frozen_at": "frozenAt(address)(uint256)",
}
PRICE_FIELDS = {
    "alpha_price_wei": "getAlphaPrice(uint16)(uint256)",
    "moving_alpha_price_wei": "getMovingAlphaPrice(uint16)(uint256)",
    "tao_in_pool_rao": "getTaoInPool(uint16)(uint64)",
    "alpha_in_pool_rao": "getAlphaInPool(uint16)(uint64)",
    "alpha_out_pool_rao": "getAlphaOutPool(uint16)(uint64)",
    "alpha_out_emission_rao": "getAlphaOutEmission(uint16)(uint256)",
}
# Storage prefixes of SubtensorModule.LastEpochBlock and SubtensorModule.SubnetOwnerHotkey.
# No precompile exposes them. The key ends with the netuid as a little-endian u16.
LAST_EPOCH_BLOCK = "0x658faa385070e074c85bf6b568cf055590010c37124c14146041452f9ffba0df"
OWNER_HOTKEY = "0x658faa385070e074c85bf6b568cf055568b7553499633fe05caf4d8a51aefe5c"
# SubtensorModule.Tempo, a u16. Testnet epochs are Tempo blocks apart: the last epoch blocks seen on SN727 were
# 8684477 and 8684837 with a tempo of 360.
TEMPO = "0x658faa385070e074c85bf6b568cf05557641384bb339f3758acddfd7053d3317"
BLOCKS_PER_DAY = 7200
SUBNET_FIELDS = {
    "min_allowed_weights": "getMinAllowedWeights(uint16)(uint16)",
    "max_weight_limit": "getMaxWeightLimit(uint16)(uint16)",
    "weights_rate_limit": "getWeightsSetRateLimit(uint16)(uint64)",
    "weights_version_key": "getWeightsVersionKey(uint16)(uint64)",
    "commit_reveal_enabled": "getCommitRevealWeightsEnabled(uint16)(bool)",
    "commit_reveal_interval": "getCommitRevealWeightsInterval(uint16)(uint64)",
    "activity_cutoff": "getActivityCutoff(uint16)(uint16)",
    "immunity_period": "getImmunityPeriod(uint16)(uint16)",
}
NEURON_FIELDS = {
    "hotkey": "getHotkey(uint16,uint16)(bytes32)",
    "coldkey": "getColdkey(uint16,uint16)(bytes32)",
    "stake_rao": "getStake(uint16,uint16)(uint64)",
    "emission_rao": "getEmission(uint16,uint16)(uint64)",
    "incentive": "getIncentive(uint16,uint16)(uint16)",
    "dividends": "getDividends(uint16,uint16)(uint16)",
    "consensus": "getConsensus(uint16,uint16)(uint16)",
    "validator_trust": "getVtrust(uint16,uint16)(uint16)",
    "validator_permit": "getValidatorStatus(uint16,uint16)(bool)",
    "active": "getIsActive(uint16,uint16)(bool)",
    "last_update": "getLastUpdate(uint16,uint16)(uint64)",
}


class CallFailed(RuntimeError):
    pass


class Calls:
    """Collect eth_calls, then send them together. Each add() returns a key into the results."""

    def __init__(self):
        self.items = []

    def add(self, target, signature, *args, optional=False, block=None):
        """`block` reads this one call at another block than the rest."""
        end = signature.index(")") + 1
        method, returns = signature[:end], signature[end + 1:-1].split(",")
        self.items.append((target, method, args, returns, optional, block))
        return len(self.items) - 1

    def group(self, target, fields, *args, optional=False):
        return {name: self.add(target, signature, *args, optional=optional) for name, signature in fields.items()}

    async def send(self, request, eth, block):
        results = []
        for offset in range(0, len(self.items), BATCH):
            items = self.items[offset:offset + BATCH]
            replies = await request(eth.w3.provider.make_batch_request, [
                ("eth_call", [{"to": to_checksum_address(target), "data": "0x" + calldata(method, *args).hex()}, hex(at or block)])
                for target, method, args, _, _, at in items
            ])
            if not isinstance(replies, list) or len(replies) != len(items):
                raise CallFailed(f"Batch request failed: {str(replies)[:200]}")
            for (target, method, _, returns, optional, _), reply in zip(items, replies, strict=True):
                raw = reply.get("result")
                if raw in (None, "0x"):
                    if not optional:
                        raise CallFailed(f"{method} on {target} failed: {str(reply.get('error'))[:200]}")
                    results.append(None)
                    continue
                values = decode(returns, bytes.fromhex(raw[2:]) if isinstance(raw, str) else bytes(raw))
                results.append(values[0] if len(returns) == 1 else values)
        return results


def native_account(address: str) -> bytes:
    """Account that holds an EVM address's TAO. Same result as the 0x80c precompile."""
    return blake2b(b"evm:" + bytes.fromhex(address[2:]), digest_size=32).digest()


def ss58(key: bytes) -> str | None:
    return ss58_encode(key, ss58_format=42) if any(key) else None


def hex32(value: bytes) -> str | None:
    return "0x" + value.hex() if any(value) else None


def amounts(row: dict) -> dict:
    """Amounts exceed the integers that JavaScript clients can parse, so they are decimal strings."""
    return {
        key: str(value) if type(value) is int and key.endswith(("_wei", "_rao", "_shares", "_value")) else value
        for key, value in row.items()
    }


def miner_emission(alpha_rao_per_block, alpha_price_wei, split, blocks=BLOCKS_PER_DAY) -> int | None:
    """Value of the alpha that the subnet pays to miners over a number of blocks, by default 24 hours."""
    if None in (alpha_rao_per_block, alpha_price_wei, split):
        return None
    # Shares of [burn, recycle, owner, validator, miner] as fractions of 2**64 - 1.
    share = split[0][4]
    return alpha_rao_per_block * blocks * alpha_price_wei * share // (10**9 * (2**64 - 1))


class StateReader:
    def __init__(self, request, contracts, chain_id, netuid, metagraph_blocks):
        self.request = request
        self.chain_id = chain_id
        self.netuid = netuid
        self.metagraph_blocks = metagraph_blocks
        self.pools = [c.address for c in contracts.values() if c.trading_pool]
        self.manager = next((c.address for c in contracts.values() if c.relayer_manager), None)
        self.warned = None

    async def operators(self, connection):
        """Addresses whose latest position event is a stake, with the hotkey they linked privately."""
        return await connection.fetch(
            """SELECT p.operator, m.hotkey FROM (
                   SELECT DISTINCT ON (operator) l.arguments->>'operator' AS operator, l.event_name
                   FROM contract_logs l JOIN contract_transactions t USING (chain_id, tx_hash)
                   WHERE l.chain_id=$1 AND l.contract_address=$2
                     AND l.event_name IN ('Staked', 'Exited', 'TaoRedeemed')
                   ORDER BY operator, t.block_number DESC, t.tx_index DESC, l.log_index DESC
               ) p LEFT JOIN miner_addresses m ON m.chain_id=$1 AND m.evm_address=p.operator
               WHERE p.event_name='Staked'""", self.chain_id, self.manager,
        )

    async def refresh(self, connection, eth, block, block_time) -> None:
        calls = Calls()
        pool_calls = {}
        for address in self.pools:
            pool_calls[address] = calls.group(address, POOL_FIELDS)
            pool_calls[address]["balance"] = calls.add(
                BALANCE, "getFreeBalance(bytes32)(uint256)", native_account(address), optional=True)
        prices = calls.group(ALPHA, PRICE_FIELDS, self.netuid, optional=True)
        split = calls.add(SUBNET, "getSubnetEmissionWeights(uint16)(uint64[],bool)", self.netuid, optional=True)

        manager = operators = None
        operator_calls = []
        if self.manager:
            manager = calls.group(self.manager, MANAGER_FIELDS)
            custody = calls.add(self.manager, "balance()(uint256)", optional=True)
            # The first manager reverts here while it holds only fees, because the chain hides 500 rao of its balance.
            surplus = calls.add(self.manager, "surplusTao()(uint256)", optional=True)
            # Missing from the first deployed manager, which cannot follow a hotkey swap at once either.
            winding_down = calls.add(self.manager, "windingDown()(bool)", optional=True)
            registered_at = calls.add(self.manager, "subnetRegisteredAt()(uint64)", optional=True)
            registration = calls.add(
                SUBNET, "getNetworkRegistrationBlock(uint16)(uint64)", self.netuid, optional=True)
            roles = [calls.add(self.manager, "getRoleMembers(bytes32)(address[])", role)
                     for role in (ADMIN_ROLE, FREEZER_ROLE)]
            operators = await self.operators(connection)
            for row in operators:
                position = calls.group(self.manager, OPERATOR_FIELDS, row["operator"])
                # A failed quote must count as no capacity.
                position["alpha"] = calls.add(self.manager, "alpha(address)(uint256)", row["operator"], optional=True)
                position["capacity"] = calls.add(
                    self.manager, "capacity(address)(uint256)", row["operator"], optional=True)
                position["claimable"] = calls.add(
                    self.manager, "claimableTao(address)(uint256)", row["operator"], optional=True)
                if row["hotkey"]:
                    position["neuron"] = calls.add(
                        NEURON, "getUid(uint16,bytes32)(bool,uint16)", self.netuid, hotkey_public_key(row["hotkey"]))
                operator_calls.append((row["operator"], position))

        # One price for each block since the last one stored, so that none is skipped between two refreshes.
        priced = await connection.fetchval(
            "SELECT max(block_number) FROM block_prices WHERE chain_id=$1 AND netuid=$2", self.chain_id, self.netuid)
        history = {
            number: calls.add(ALPHA, PRICE_FIELDS["alpha_price_wei"], self.netuid, optional=True, block=number)
            for number in range(max(1, block - PRICE_BACKFILL + 1, (priced or 0) + 1), block + 1)
        }

        metagraph_at = await connection.fetchval(
            "SELECT block_number FROM chain_state WHERE chain_id=$1 AND name='metagraph'", self.chain_id)
        uid_count = calls.add(METAGRAPH, "getUidCount(uint16)(uint16)", self.netuid)
        # Linked hotkeys are checked every time, so that a registration shows without waiting for the next full read.
        linked = {
            row["hotkey"]: calls.add(NEURON, "getUid(uint16,bytes32)(bool,uint16)", self.netuid,
                                     hotkey_public_key(row["hotkey"]), optional=True)
            for row in await connection.fetch(
                "SELECT DISTINCT hotkey FROM miner_addresses WHERE chain_id=$1", self.chain_id)
        }

        result = await calls.send(self.request, eth, block)
        stored = await registered_uids(connection, self.chain_id)
        moved = any(
            result[key] is not None and stored.get(hotkey) != (result[key][1] if result[key][0] else None)
            for hotkey, key in linked.items())

        def take(group):
            return {name: result[key] for name, key in group.items()}

        market = take(prices)
        market["miner_emission_24h_wei"] = miner_emission(
            market["alpha_out_emission_rao"], market["alpha_price_wei"], result[split])
        epoch = await self.epoch(eth, block)
        # The chain keeps only the last epoch's incentive and emission, so each epoch's are stored once.
        closed = epoch["last_epoch_block"]
        record = bool(closed) and not await connection.fetchval(
            "SELECT EXISTS (SELECT FROM epoch_neurons WHERE chain_id=$1 AND netuid=$2 AND epoch_block=$3)",
            self.chain_id, self.netuid, closed)
        read_metagraph = record or moved or metagraph_at is None or block - metagraph_at >= self.metagraph_blocks
        # What the subnet pays miners during one epoch. Weights pay each epoch's gas and fees out of it.
        market["miner_emission_epoch_wei"] = epoch["epoch_blocks"] and miner_emission(
            market["alpha_out_emission_rao"], market["alpha_price_wei"], result[split], epoch["epoch_blocks"])
        states = {"pools": {}, "subnet": amounts({"netuid": self.netuid, **market, **epoch})}
        for address, group in pool_calls.items():
            row = take(group)
            balance = row.pop("balance")
            row["last_root"] = "0x" + row["last_root"].hex()
            row["balance_wei"] = None if balance is None else balance * 10**9
            states["pools"][address] = amounts(row)

        positions = []
        if self.manager:
            known = None not in (result[registered_at], result[registration])
            fields = {
                **take(manager), "surplus_wei": result[surplus] or 0, "winding_down": result[winding_down],
                # Bittensor reuses netuids. Staking closes by itself once another subnet has this one.
                "subnet_replaced": result[registered_at] != result[registration] if known else None,
            }
            states["manager"] = self.manager_state(fields, result[custody], *(result[r] for r in roles))
            for address, group in operator_calls:
                row = take(group)
                registered, uid = row.get("neuron") or (False, None)
                claimable = row["claimable"] or 0
                positions.append((
                    self.chain_id, address, block, row["shares"], row["alpha"] or 0, row["capacity"] or 0,
                    row["unlock_at"], hex32(row["evidence"]), row["frozen_at"], uid if registered else None,
                    claimable - claimable % fields["settlement_unit"],
                ))
            self.check_positions(int(states["manager"]["total_shares"]), positions)
        if read_metagraph:
            states["metagraph"] = await self.metagraph(eth, block, result[uid_count])

        async with connection.transaction():
            if read_metagraph:
                current = {n["hotkey"] for n in states["metagraph"]["neurons"]}
                gone = set(stored) - current
                # Only hotkeys that were registered until now. One may link a wallet before it registers.
                if current and gone:
                    await forget_hotkeys(connection, self.chain_id, list(gone))
            await connection.executemany(
                "INSERT INTO block_prices VALUES ($1, $2, $3, $4) ON CONFLICT DO NOTHING",
                [(self.chain_id, self.netuid, number, result[key]) for number, key in history.items() if result[key]])
            await connection.executemany(
                """INSERT INTO chain_state (chain_id, name, block_number, block_time, data) VALUES ($1,$2,$3,$4,$5)
                   ON CONFLICT (chain_id, name) DO UPDATE SET block_number=EXCLUDED.block_number,
                       block_time=EXCLUDED.block_time, data=EXCLUDED.data""",
                [(self.chain_id, name, block, block_time, json.dumps(data)) for name, data in states.items()],
            )
            if record:
                share = None if result[split] is None else result[split][0][4] / (2**64 - 1)
                issued, length = market["alpha_out_emission_rao"], epoch["epoch_blocks"]
                pool = (None if None in (share, issued) or not length
                        else issued * length * result[split][0][4] // (2**64 - 1))
                await connection.executemany(
                    """INSERT INTO epoch_neurons (chain_id, netuid, epoch_block, hotkey, uid, coldkey, incentive,
                           emission_rao, alpha_price_wei, dividends, miner_share, miner_pool_rao)
                       VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12) ON CONFLICT DO NOTHING""",
                    [(self.chain_id, self.netuid, closed, n["hotkey"], n["uid"], n["coldkey"], n["incentive"], int(n["emission_rao"]),
                      market["alpha_price_wei"], n["dividends"], share, pool) for n in states["metagraph"]["neurons"]])
            await connection.execute("DELETE FROM operator_state WHERE chain_id=$1", self.chain_id)
            await connection.copy_records_to_table("operator_state", records=positions)

    async def epoch(self, eth, block) -> dict:
        """Block of the subnet's latest epoch and the hotkey of its owner. Only validator weights need them."""
        suffix = self.netuid.to_bytes(2, "little").hex()
        try:
            request = eth.w3.provider.make_request
            block_hash = (await self.request(request, "chain_getBlockHash", [block]))["result"]
            last, owner, tempo = [
                bytes.fromhex((await self.request(request, "state_getStorage", [key + suffix, block_hash]))["result"][2:])
                for key in (LAST_EPOCH_BLOCK, OWNER_HOTKEY, TEMPO)
            ]
            return {"last_epoch_block": int.from_bytes(last, "little"), "owner_hotkey": ss58(owner),
                    "epoch_blocks": int.from_bytes(tempo, "little")}
        except Exception:
            logger.exception("Could not read the subnet epoch at block %s", block)
            return {"last_epoch_block": None, "owner_hotkey": None, "epoch_blocks": None}

    def manager_state(self, row, custody, admins, freezers):
        held, expected = custody or 0, row["recorded_custody_rao"]
        fee, fee_at = row["pending_fee"]
        delay, delay_at = row["pending_exit_delay"]
        delegate, delegate_at = row["pending_delegate"]
        row.update(
            address=self.manager, delegate=ss58(row["delegate"]), admins=list(admins), freezers=list(freezers),
            custody_rao=custody,
            # Same rule as the contract, including its tolerance of 2 rao.
            custody_lost=row["total_shares"] != 0 and (held == 0 or held + 2 < expected),
            pending_fee={"fee_bps": fee, "execute_after": fee_at,
                         "expires_at": fee_at + row["execution_window"]} if fee_at else None,
            pending_exit_delay={"delay": delay, "effective_at": delay_at} if delay_at else None,
            pending_delegate={"delegate": ss58(delegate), "execute_after": delegate_at,
                              "expires_at": delegate_at + row["execution_window"]} if delegate_at else None,
        )
        return amounts(row)

    def check_positions(self, total, positions):
        known = sum(row[3] for row in positions)
        if known != total and (known, total) != self.warned:
            logger.error("Indexed operators hold %s of %s shares. Stake events are missing from this index", known, total)
        self.warned = known, total

    async def metagraph(self, eth, block, count):
        calls = Calls()
        limits = calls.group(SUBNET, SUBNET_FIELDS, self.netuid, optional=True)
        groups = [calls.group(METAGRAPH, NEURON_FIELDS, self.netuid, uid) for uid in range(count)]
        result = await calls.send(self.request, eth, block)
        neurons = []
        for uid, group in enumerate(groups):
            row = {name: result[key] for name, key in group.items()}
            row.update(uid=uid, hotkey=ss58(row["hotkey"]), coldkey=ss58(row["coldkey"]))
            neurons.append(amounts(row))
        return {"hyperparameters": {name: result[key] for name, key in limits.items()}, "neurons": neurons}
