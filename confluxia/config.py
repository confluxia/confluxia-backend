import hashlib
import json
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, Field, TypeAdapter, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from scalecodec.utils.ss58 import ss58_decode, ss58_encode

EvmAddress = Annotated[str, Field(pattern=r"^0x[0-9a-fA-F]{40}$")]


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
    auth_audience: str = Field(min_length=1, max_length=255, pattern=r"^https?://\S+$")
    validator_hotkeys: frozenset[str] = frozenset()

    @field_validator("validator_hotkeys")
    @classmethod
    def validate_hotkeys(cls, hotkeys: frozenset[str]) -> frozenset[str]:
        for hotkey in hotkeys:
            hotkey_public_key(hotkey)
        return hotkeys


class IndexerSettings(BaseSettings):
    model_config = Settings.model_config

    database_url: str
    chain_id: int = Field(default=945, gt=0, lt=2**63)
    rpc_url: str = Field(pattern=r"^(https?|wss?)://\S+$")
    contracts_file: Path = Path("deployments/testnet.json")
    confirmations: int = Field(default=12, ge=0)
    batch_size: int = Field(default=100, ge=1, le=2000)
    rpc_concurrency: int = Field(default=8, ge=1, le=64)
    poll_seconds: float = Field(default=6, gt=0)


class Contract(BaseModel):
    address: EvmAddress
    start_block: int = Field(ge=0)
    trading_pool: bool = False

    @field_validator("address")
    @classmethod
    def normalize_address(cls, address: str) -> str:
        return address.lower()


def load_contracts(path: Path) -> tuple[dict[str, Contract], str]:
    loaded = TypeAdapter(list[Contract]).validate_json(path.read_text(encoding="utf-8"))
    contracts = {contract.address: contract for contract in loaded}
    if not any(contract.trading_pool for contract in loaded) or len(contracts) != len(loaded):
        raise ValueError("Configure distinct contract addresses and at least one trading pool")
    config = [contracts[address].model_dump() for address in sorted(contracts)]
    fingerprint = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()
    return contracts, fingerprint
