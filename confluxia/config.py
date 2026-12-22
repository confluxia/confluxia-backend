import hashlib
import json
from decimal import Decimal
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, Field, TypeAdapter, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from scalecodec.utils.ss58 import ss58_decode, ss58_encode

EvmAddress = Annotated[str, Field(pattern=r"^0x[0-9a-fA-F]{40}$")]
Hash = Annotated[str, Field(pattern=r"^0x[0-9a-fA-F]{64}$")]
Origin = Annotated[str, Field(pattern=r"^https?://[^/\s]+$")]


def hotkey_public_key(hotkey: str) -> bytes:
    if len(hotkey) != 48 or not hotkey.startswith("5"):
        raise ValueError("Use a Bittensor SS58 address")
    key = bytes.fromhex(ss58_decode(hotkey, valid_ss58_format=42))
    if len(key) != 32 or not any(key) or ss58_encode(key, ss58_format=42) != hotkey:
        raise ValueError("Use a Bittensor SS58 address")
    return key


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str
    chain_id: int = Field(default=945, gt=0, lt=2**63)
    netuid: int = Field(default=727, gt=0, lt=2**16)
    contracts_file: Path = Path("deployments/testnet.json")
    auth_audience: str = Field(min_length=1, max_length=255, pattern=r"^https?://\S+$")
    validator_hotkeys: frozenset[str] = frozenset()
    validator_permit_access: bool = False
    fee_reward_percent: int = Field(default=150, ge=100, le=200)
    relay_reward_percent: int = Field(default=120, ge=0, le=1000)
    relay_full_stake_tao: Decimal = Field(default=Decimal(100), ge=Decimal("0.000000001"), le=10**7)
    relay_manager: EvmAddress | None = None
    rpc_url: str = "http://nginx/rpc"
    # Browser origins, other than the site that serves the API, whose pages may call it.
    cors_origins: frozenset[Origin] = frozenset()

    @field_validator("validator_hotkeys")
    @classmethod
    def validate_hotkeys(cls, hotkeys: frozenset[str]) -> frozenset[str]:
        for hotkey in hotkeys:
            hotkey_public_key(hotkey)
        return hotkeys


class CorsSettings(BaseSettings):
    """CORS_ORIGINS alone. The middleware is added when the app is made, before the other settings load."""
    model_config = Settings.model_config

    cors_origins: frozenset[Origin] = frozenset()


class IndexerSettings(BaseSettings):
    model_config = Settings.model_config

    database_url: str
    chain_id: int = Field(default=945, gt=0, lt=2**63)
    netuid: int = Field(default=727, gt=0, lt=2**16)
    rpc_url: str = Field(pattern=r"^(https?|wss?)://\S+$")
    contracts_file: Path = Path("deployments/testnet.json")
    confirmations: int = Field(default=0, ge=0)
    batch_size: int = Field(default=100, ge=1, le=2000)
    rpc_concurrency: int = Field(default=8, ge=1, le=64)
    rpc_rate: float = Field(default=15, ge=0)
    poll_seconds: float = Field(default=6, gt=0)
    metagraph_blocks: int = Field(default=25, ge=1)


class Contract(BaseModel):
    address: EvmAddress
    start_block: int = Field(ge=0)
    trading_pool: bool = False
    relayer_manager: bool = False
    name: str = ""

    @field_validator("address")
    @classmethod
    def normalize_address(cls, address: str) -> str:
        return address.lower()


def load_contracts(path: Path) -> tuple[dict[str, Contract], str]:
    loaded = TypeAdapter(list[Contract]).validate_json(path.read_text(encoding="utf-8"))
    contracts = {contract.address: contract for contract in loaded}
    if not any(contract.trading_pool for contract in loaded) or len(contracts) != len(loaded):
        raise ValueError("Configure distinct contract addresses and at least one trading pool")
    if sum(contract.relayer_manager for contract in loaded) > 1:
        raise ValueError("Configure at most one relayer manager")
    config = [contracts[address].model_dump(exclude={"name"}) for address in sorted(contracts)]
    fingerprint = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()
    return contracts, fingerprint
