"""Response shapes for the API docs.

They only describe what the routes return and never filter or convert it. The tests check real responses against them.
Amounts in wei and rao are decimal strings.
"""
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, TypeAdapter

from .auth import ChallengeResponse
from .stats import AddressVolume, Volume


class Shape(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Health(Shape):
    status: str


class IndexRange(Shape):
    chain_id: int
    indexed_from: int | None
    indexed_through: int | None


class Contract(Shape):
    address: str
    start_block: int
    trading_pool: bool
    relayer_manager: bool
    name: str


class Status(IndexRange):
    netuid: int
    block_time: datetime | None
    age_seconds: int | None
    state_block: int | None
    synced: bool
    relays_enabled: bool
    contracts: list[Contract]


class Deposit(Shape):
    leafIndex: int
    commitment: str


class Pool(Shape):
    address: str
    name: str
    manager: str
    denomination_wei: str
    balance_wei: str | None
    levels: int
    next_index: int
    last_root: str
    zero_value: str
    deposits: int
    withdrawals: int
    unspent: int
    history_complete: bool


class Pools(Shape):
    chain_id: int
    block_number: int
    block_time: datetime
    items: list[Pool]


class Spent(Shape):
    spent: list[bool]


class TransactionEvent(Shape):
    index: int
    contract: str
    name: str | None
    arguments: dict[str, Any] | None
    data: str
    topics: list[str]


class Transaction(Shape):
    chain_id: int
    tx_hash: str
    block_number: int
    block_time: datetime
    evm_block_hash: str
    tx_index: int
    sender: str
    destination: str | None
    created_contract: str | None
    selector: str
    value_wei: str
    successful: bool
    gas_used: int | None
    gas_cost_wei: int | None
    calldata: str | None
    method: str | None
    arguments: dict[str, Any] | None
    native_block_hash: str | None
    native_signer: str | None
    source: str
    events: list[TransactionEvent]


class ActivityPage(Shape):
    items: list[Transaction]
    next_cursor: str | None


class Event(Shape):
    block_number: int
    block_time: datetime
    tx_index: int
    tx_hash: str
    log_index: int
    contract: str
    name: str | None
    arguments: dict[str, Any] | None


class EventPage(Shape):
    items: list[Event]
    next_cursor: str | None


class LeaderboardEntry(Shape):
    hotkey: str
    volume_wei: str
    uid: int | None
    reward_wei: str | None
    actual_reward_wei: str | None


class Leaderboard(Shape):
    chain_id: int
    window: str
    epoch_number: int | None
    items: list[LeaderboardEntry]


class PendingFee(Shape):
    fee_bps: int
    execute_after: int
    expires_at: int


class PendingExitDelay(Shape):
    delay: int
    effective_at: int


class PendingDelegate(Shape):
    delegate: str | None
    execute_after: int
    expires_at: int


class Manager(Shape):
    block_number: int
    block_time: datetime
    address: str
    netuid: int
    delegate: str | None
    treasury: str
    admins: list[str]
    freezers: list[str]
    withdrawal_fee_bps: int
    max_withdrawal_fee_bps: int
    withdrawal_fee_delay: int
    execution_window: int
    max_freeze: int
    exit_delay: int
    settlement_unit: int
    accrued_fees_wei: str
    surplus_wei: str
    total_shares: str
    custody_rao: str | None
    recorded_custody_rao: str
    custody_lost: bool
    winding_down: bool | None
    subnet_replaced: bool | None
    pending_fee: PendingFee | None
    pending_exit_delay: PendingExitDelay | None
    pending_delegate: PendingDelegate | None


class Position(Shape):
    operator: str
    shares: str
    alpha_rao: str
    capacity_wei: str
    unlock_at: int | None
    frozen: bool
    evidence: str | None
    frozen_at: int | None
    claimable_tao_wei: str


class Relayer(Position):
    relays: int
    fees_wei: str
    relays_24h: int
    fees_wei_24h: str
    online: bool


class Relayers(Shape):
    block_number: int
    block_time: datetime
    netuid: int
    total_shares: str
    items: list[Relayer]


class RelayerDetail(Relayer):
    block_number: int
    block_time: datetime
    exit_delay: int


class Neuron(Shape):
    uid: int
    hotkey: str
    coldkey: str
    stake_rao: str
    emission_rao: str
    incentive: int
    dividends: int
    consensus: int
    validator_trust: int
    validator_permit: bool
    active: bool
    last_update: int


class Hyperparameters(Shape):
    min_allowed_weights: int | None
    max_weight_limit: int | None
    weights_rate_limit: int | None
    weights_version_key: int | None
    commit_reveal_enabled: bool | None
    commit_reveal_interval: int | None
    activity_cutoff: int | None
    immunity_period: int | None


class Subnet(Shape):
    netuid: int
    block_number: int
    block_time: datetime
    metagraph_block: int
    alpha_price_wei: str | None
    moving_alpha_price_wei: str | None
    tao_in_pool_rao: str | None
    alpha_in_pool_rao: str | None
    alpha_out_pool_rao: str | None
    alpha_out_emission_rao: str | None
    miner_emission_24h_wei: str | None
    miner_emission_epoch_wei: str | None
    last_epoch_block: int | None
    epoch_blocks: int | None
    owner_hotkey: str | None
    hyperparameters: Hyperparameters
    neurons: list[Neuron]


class ValidatorEntry(Shape):
    hotkey: str
    added_at: datetime


class Validators(Shape):
    configured: list[str]
    added: list[ValidatorEntry]
    permit_access: bool


class RewardSettings(Shape):
    fee_reward_percent: int
    min_percent: int
    max_percent: int


class RewardPercent(Shape):
    fee_reward_percent: int


class Weight(Shape):
    hotkey: str
    weight: float


class Score(Shape):
    traffic_fees_wei: str
    traffic_gas_wei: str
    gas_reward_wei: str
    fee_reward_wei: str
    traffic_reward_wei: str
    relay_gas_wei: str
    relay_reward_wei: str
    owed_wei: str


class MinerScore(Score):
    hotkey: str


class EpochHeader(Shape):
    chain_id: int
    netuid: int
    epoch_block: int
    epoch_blocks: int
    epoch_number: int
    owner_hotkey: str
    miner_emission_epoch_wei: str


class EpochWeights(EpochHeader):
    window: str
    protocol_fees_wei: str
    miner_emission_24h_wei: str
    fee_reward_percent: int
    relay_reward_percent: int
    relay_full_stake_tao: str
    weights: list[Weight]
    scores: list[MinerScore]


class ProtocolFee(Shape):
    tx: str
    fee_wei: str


class GasTransaction(Shape):
    tx: str
    wallet: str
    gas_wei: str


class FeeTransaction(Shape):
    tx: str
    wallet: str
    fee_wei: str


class RelayTransaction(Shape):
    tx: str
    hotkey: str
    operator: str
    recipient: str
    gas_wei: str
    alpha_rao: str


class EpochInputs(EpochHeader):
    # Missing from inputs that were stored before the block was recorded.
    alpha_price_block: int | None = None
    alpha_price_blocks: int | None = None
    alpha_price_wei: str
    fee_percent: int
    relay_percent: int
    full_stake_wei: str
    registered: list[str]
    links: dict[str, str]
    protocol_fees: list[ProtocolFee]
    traffic: list[GasTransaction]
    fees: list[FeeTransaction]
    relays: list[RelayTransaction]


class RewardScore(Score):
    payout_wei: str


class Operator(Shape):
    evm_address: str
    registered: bool
    uid: int | None
    position: Position | None
    reserved_wei: str
    available_wei: str
    paused: bool
    last_poll: datetime | None


class Earnings(Shape):
    jobs: int
    fee_wei: str
    jobs_24h: int
    fee_wei_24h: str


class Traffic(Shape):
    windows: dict[str, Volume]
    addresses: list[AddressVolume]


class RecentJob(Shape):
    id: UUID
    operator: str
    pool: str
    amount_wei: str
    fee_wei: str
    state: str
    created: datetime
    deadline: datetime
    settled: datetime | None
    tx: str | None


class MinerReport(Shape):
    hotkey: str
    chain_id: int
    netuid: int
    relayer_enabled: bool
    block_number: int
    metagraph_block: int
    neuron: Neuron | None
    operators: list[Operator]
    earnings: Earnings
    traffic: Traffic
    recent_jobs: list[RecentJob]
    fee_reward_percent: int
    reward_epoch: RewardScore | None
    reward_last_epoch: RewardScore | None
    epoch_fees_wei: str
    last_epoch_fees_wei: str
    epoch_since_block: int
    epoch_blocks: int | None
    epoch_number: int | None
    last_epoch_number: int | None


class WalletUnlinked(Shape):
    linked: bool
    registered: bool


class WalletUnregistered(WalletUnlinked):
    hotkey: str


class WalletReport(MinerReport):
    linked: bool
    registered: bool


class Session(Shape):
    session: str
    session_expires_at: datetime


class UnlinkedSession(WalletUnlinked, Session):
    pass


class UnregisteredSession(WalletUnregistered, Session):
    pass


class ReportSession(WalletReport, Session):
    pass


class Ok(Shape):
    ok: bool


class RelayingSwitch(Shape):
    relaying_enabled: bool


class RelayMode(Shape):
    mode: str
    private_relayer: str | None


class RelayInfo(RelayMode):
    enabled: bool
    configured: bool
    open: bool
    netuid: int
    fee_bps: int
    private_online: bool


class RelayTotals(Shape):
    netuid: int
    jobs: int
    volume: str
    relay: str
    protocol: str


class MinerRelaying(Shape):
    hotkey: str
    relayer_enabled: bool


class RelayJob(Shape):
    id: UUID
    manager: str
    pool: str
    recipient: str
    nullifier: str
    digest: str
    fee: str
    deadline: int


class RelayQuote(Shape):
    token: str
    operator: str
    fee: str


class RelayState(Shape):
    state: str


class RelayStatus(RelayState):
    tx: str | None


class RelayCalldata(Shape):
    calldata: str


class AnalyticsSession(Shape):
    session: str


class AnalyticsMiner(Shape):
    hotkey: str
    uid: int | None
    coldkey: str | None
    evm_addresses: list[str]
    deposits: int
    withdrawals: int
    deposit_wei: str
    withdrawal_wei: str
    deposit_pools: dict[str, str]
    gas_reward_wei: str | None
    fee_reward_wei: str | None
    relay_reward_wei: str | None
    score_wei: str | None
    payout_wei: str | None
    weight: float | None
    incentive: float | None
    alpha_rao: str | None
    alpha_value_wei: str | None


class AnalyticsEpoch(Shape):
    epoch_block: int
    epoch_number: int
    in_progress: bool
    partial: bool
    start_block: int
    end_time: datetime | None
    protocol_fees_wei: str | None
    alpha_price_wei: str | None
    alpha_price_block: int | None
    alpha_price_blocks: int
    miner_share: float | None
    miner_alpha_rao: str | None
    deposit_wei: str
    withdrawal_wei: str
    miners: list[AnalyticsMiner]


class Analytics(Shape):
    netuid: int
    epoch_blocks: int
    indexed_through: int | None
    owner_hotkey: str | None
    epochs: list[AnalyticsEpoch]


WALLET = WalletReport | WalletUnregistered | WalletUnlinked

# Routes whose handlers declare no return type. The others are documented by FastAPI itself.
RESPONSES = {
    "GET /health": Health,
    "GET /v1/index": IndexRange,
    "GET /v1/status": Status,
    "GET /v1/pools": Pools,
    "GET /v1/pools/{address}/deposits": list[Deposit],
    "POST /v1/pools/{address}/spent": Spent,
    "GET /v1/activity": ActivityPage,
    "GET /v1/events": EventPage,
    "GET /v1/transactions/{tx_hash}": Transaction,
    "GET /v1/leaderboard": Leaderboard,
    "GET /v1/manager": Manager,
    "GET /v1/subnet": Subnet,
    "GET /v1/validators": Validators,
    "GET /v1/rewards": RewardSettings,
    "GET /v1/relayers": Relayers,
    "GET /v1/relayers/{operator}": RelayerDetail,
    "GET /v1/relay": RelayInfo,
    "GET /v1/relay/totals": RelayTotals,
    "POST /v1/relay/quote": RelayQuote,
    "POST /v1/relay/proof": RelayState,
    "POST /v1/relay/status": RelayStatus,
    "POST /v1/relay/private/challenge": ChallengeResponse,
    "POST /v1/relay/private/poll": RelayJob | None,
    "POST /v1/relay/poll": RelayJob | None,
    "POST /v1/relay/accept": RelayCalldata | RelayState,
    "POST /v1/miner/relayer/enable": MinerRelaying,
    "POST /v1/miner/relayer/disable": MinerRelaying,
    "POST /v1/miner/status": MinerReport,
    "POST /v1/miner/evm/challenge": ChallengeResponse,
    "POST /v1/miner/evm/status": ReportSession | UnregisteredSession | UnlinkedSession,
    "POST /v1/miner/evm/report": WALLET,
    "POST /v1/miner/evm/logout": Ok,
    "POST /v1/validators/weights": EpochWeights,
    "POST /v1/rewards/epoch": EpochInputs,
    "POST /v1/admin/validators/challenge": ChallengeResponse,
    "POST /v1/admin/validators/change": Validators,
    "POST /v1/admin/rewards/challenge": ChallengeResponse,
    "POST /v1/admin/rewards/percent": RewardPercent,
    "POST /v1/admin/relaying/challenge": ChallengeResponse,
    "POST /v1/admin/relaying/enable": RelayingSwitch,
    "POST /v1/admin/relaying/disable": RelayingSwitch,
    "POST /v1/admin/relaying/mode/challenge": ChallengeResponse,
    "POST /v1/admin/relaying/mode": RelayMode,
    "POST /v1/admin/analytics/challenge": ChallengeResponse,
    "POST /v1/admin/analytics/session": AnalyticsSession,
    "POST /v1/admin/analytics/report": Analytics,
    "POST /v1/admin/analytics/logout": Ok,
}


def document(spec: dict) -> None:
    """Put these shapes into a generated OpenAPI document."""
    template = "#/components/schemas/{model}"
    adapters = {route: TypeAdapter(shape) for route, shape in RESPONSES.items()}
    # One call over all of them, so that shared models get one definition each.
    schemas, shared = TypeAdapter.json_schemas(
        [(route, "serialization", adapter) for route, adapter in adapters.items()], ref_template=template)
    components = spec.setdefault("components", {}).setdefault("schemas", {})
    for name, schema in shared.get("$defs", {}).items():
        components.setdefault(name, schema)
    for route, shape in RESPONSES.items():
        method, path = route.split(" ")
        schema = schemas[route, "serialization"]
        spec["paths"][path][method.lower()]["responses"]["200"]["content"]["application/json"]["schema"] = schema
