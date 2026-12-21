import json
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID, uuid4

import sr25519
from eth_account import Account
from eth_account.messages import encode_defunct
from eth_keys.exceptions import BadSignature
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .config import EvmAddress, Settings, hotkey_public_key

Purpose = Literal["attach_address", "list_addresses", "validator_weights", "relay_poll", "miner_status",
                 "enable_relayer", "disable_relayer"]
# Admin actions are signed by an EVM wallet, never by a hotkey.
AdminPurpose = Literal["admin_enable_relaying", "admin_disable_relaying"]
EvmPurpose = Literal["admin_enable_relaying", "admin_disable_relaying", "admin_view_analytics", "evm_miner_status"]
CHALLENGE_LIFETIME_SECONDS = 300
ZERO_ADDRESS = "0x" + "0" * 40


class ChallengeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    purpose: Purpose
    hotkey: Annotated[str, Field(pattern=r"^[1-9A-HJ-NP-Za-km-z]{48}$")]
    evm_address: EvmAddress | None = None

    @field_validator("hotkey")
    @classmethod
    def validate_hotkey(cls, hotkey: str) -> str:
        hotkey_public_key(hotkey)
        return hotkey

    @model_validator(mode="after")
    def validate_address_scope(self):
        if self.purpose in ("attach_address", "relay_poll"):
            if self.evm_address is None or self.evm_address.lower() == ZERO_ADDRESS:
                raise ValueError("A nonzero EVM address is required")
        elif self.evm_address is not None:
            raise ValueError("Only attachment and relay challenges accept an EVM address")
        return self


class ChallengeResponse(BaseModel):
    challenge_id: UUID
    expires_at: datetime
    message: str


class SignedChallenge(BaseModel):
    model_config = ConfigDict(extra="forbid")

    challenge_id: UUID
    hotkey_signature: Annotated[str, Field(pattern=r"^0x[0-9a-fA-F]{128}$")]


class SignedAttachment(SignedChallenge):
    evm_signature: Annotated[str, Field(pattern=r"^0x[0-9a-fA-F]{130}$")]


def challenge_message(challenge) -> str:
    return "\n".join((
        "Confluxia authentication v1",
        f"Audience: {challenge['audience']}",
        f"Chain ID: {challenge['chain_id']}",
        f"Action: {challenge['purpose']}",
        f"Hotkey: {challenge['hotkey']}",
        f"EVM address: {challenge['evm_address'] or '-'}",
        f"Nonce: {challenge['id']}",
        f"Expires at: {int(challenge['expires_at'].timestamp())}",
    ))


async def require_validator(connection, settings: Settings, hotkey: str) -> None:
    allowed = hotkey in settings.validator_hotkeys or await connection.fetchval(
        "SELECT true FROM validator_hotkeys WHERE chain_id=$1 AND hotkey=$2", settings.chain_id, hotkey)
    if not allowed and settings.validator_permit_access:
        # Same freshness limit as three missed metagraph refreshes, so a lost permit expires.
        allowed = await connection.fetchval(
            """SELECT EXISTS (SELECT FROM chain_state, jsonb_array_elements(data->'neurons') n
               WHERE chain_id=$1 AND name='metagraph' AND block_time > now() - interval '15 minutes'
                 AND n->>'hotkey'=$2 AND (n->>'validator_permit')::boolean)""",
            settings.chain_id, hotkey,
        )
    if not allowed:
        raise HTTPException(403, "Validator access denied")


async def issue_challenge(connection, settings: Settings, request: ChallengeRequest) -> ChallengeResponse:
    if request.purpose == "validator_weights":
        await require_validator(connection, settings, request.hotkey)
    await connection.execute("DELETE FROM auth_challenges WHERE expires_at <= statement_timestamp()")
    address = request.evm_address.lower() if request.evm_address else None
    challenge = await connection.fetchrow(
        """INSERT INTO auth_challenges (id, chain_id, hotkey, purpose, evm_address, audience, expires_at)
           VALUES ($1, $2, $3, $4, $5, $6, date_trunc('second', statement_timestamp()) + make_interval(secs => $7))
           RETURNING *""",
        uuid4(), settings.chain_id, request.hotkey, request.purpose, address,
        settings.auth_audience, CHALLENGE_LIFETIME_SECONDS,
    )
    return ChallengeResponse(
        challenge_id=challenge["id"], expires_at=challenge["expires_at"], message=challenge_message(challenge),
    )


async def consume_challenge(connection, settings: Settings, purpose: Purpose, proof: SignedChallenge):
    challenge = await connection.fetchrow(
        """SELECT * FROM auth_challenges
           WHERE id = $1 AND chain_id = $2 AND purpose = $3 AND audience = $4
             AND expires_at > statement_timestamp()""",
        proof.challenge_id, settings.chain_id, purpose, settings.auth_audience,
    )
    if challenge is None:
        raise HTTPException(401, "Invalid or expired challenge")

    hotkey = challenge["hotkey"]
    if purpose == "validator_weights":
        await require_validator(connection, settings, hotkey)

    message = challenge_message(challenge).encode("utf-8")
    try:
        valid = sr25519.verify(bytes.fromhex(proof.hotkey_signature[2:]), message, hotkey_public_key(hotkey))
    except ValueError:
        valid = False
    if not valid:
        raise HTTPException(401, "Invalid hotkey signature")

    if isinstance(proof, SignedAttachment):
        try:
            signer = Account.recover_message(encode_defunct(primitive=message), signature=proof.evm_signature)
        except (BadSignature, ValueError):
            raise HTTPException(401, "Invalid EVM signature") from None
        if signer.lower() != challenge["evm_address"]:
            raise HTTPException(401, "Invalid EVM signature")

    consumed = await connection.fetchval(
        "DELETE FROM auth_challenges WHERE id = $1 AND expires_at > statement_timestamp() RETURNING id",
        proof.challenge_id,
    )
    if consumed is None:
        raise HTTPException(401, "Invalid or expired challenge")
    return challenge


async def is_chain_admin(connection, settings: Settings, address: str) -> bool:
    """Whether the address holds DEFAULT_ADMIN_ROLE on the relayer manager, as the indexer last read it."""
    data = await connection.fetchval(
        "SELECT data FROM chain_state WHERE chain_id=$1 AND name='manager' AND block_time > now() - interval '120 seconds'",
        settings.chain_id)
    return data is not None and address.lower() in {a.lower() for a in json.loads(data).get("admins", [])}


async def issue_evm_challenge(connection, settings: Settings, purpose: str, address: str) -> ChallengeResponse:
    """A challenge signed by an EVM wallet alone, as the web app does. The hotkey column holds a dash."""
    await connection.execute("DELETE FROM auth_challenges WHERE expires_at <= statement_timestamp()")
    challenge = await connection.fetchrow(
        """INSERT INTO auth_challenges (id, chain_id, hotkey, purpose, evm_address, audience, expires_at)
           VALUES ($1, $2, '-', $3, $4, $5, date_trunc('second', statement_timestamp()) + make_interval(secs => $6))
           RETURNING *""",
        uuid4(), settings.chain_id, purpose, address.lower(), settings.auth_audience, CHALLENGE_LIFETIME_SECONDS)
    return ChallengeResponse(
        challenge_id=challenge["id"], expires_at=challenge["expires_at"], message=challenge_message(challenge))


async def consume_evm_challenge(connection, settings: Settings, purpose: str, challenge_id: UUID,
                                signature: str) -> str:
    """Return the signer's lowercase address after checking its EIP-191 signature. The challenge is used up."""
    challenge = await connection.fetchrow(
        """SELECT * FROM auth_challenges WHERE id=$1 AND chain_id=$2 AND purpose=$3 AND audience=$4
           AND expires_at > statement_timestamp()""",
        challenge_id, settings.chain_id, purpose, settings.auth_audience)
    if challenge is None:
        raise HTTPException(401, "Invalid or expired challenge")
    try:
        signer = Account.recover_message(
            encode_defunct(primitive=challenge_message(challenge).encode("utf-8")), signature=signature)
    except (BadSignature, ValueError):
        raise HTTPException(401, "Invalid EVM signature") from None
    if signer.lower() != challenge["evm_address"]:
        raise HTTPException(401, "Invalid EVM signature")
    if await connection.fetchval("DELETE FROM auth_challenges WHERE id=$1 AND expires_at > statement_timestamp() RETURNING id",
                                 challenge_id) is None:
        raise HTTPException(401, "Invalid or expired challenge")
    return signer.lower()


async def issue_admin_challenge(connection, settings: Settings, purpose: str, address: str) -> ChallengeResponse:
    if not await is_chain_admin(connection, settings, address):
        raise HTTPException(403, "Admin access denied")
    return await issue_evm_challenge(connection, settings, purpose, address)


async def consume_admin_challenge(connection, settings: Settings, purpose: str, challenge_id: UUID,
                                  signature: str) -> str:
    """Return the admin's address after checking its signature and its role."""
    signer = await consume_evm_challenge(connection, settings, purpose, challenge_id, signature)
    if not await is_chain_admin(connection, settings, signer):
        raise HTTPException(403, "Admin access denied")
    return signer
