# Confluxia backend

FastAPI serves the API from PostgreSQL using `asyncpg`. An independent asynchronous worker backfills and follows Bittensor EVM.

## Run locally

From `backend/`, copy `.env.example` to `.env`. Set `VALIDATOR_HOTKEYS` to a JSON array of authorized Bittensor SS58 hotkeys to enable validator access. The API starts at [localhost:8000/docs](http://localhost:8000/docs).

```sh
docker compose up --build
```

For a native Python installation, use Python 3.12 and a running PostgreSQL database. Set `DATABASE_URL` in `.env`, then start the API and worker in separate terminals from `backend/`.

```sh
python -m pip install -r requirements.txt
python -m uvicorn confluxia.api:create_app --factory
python -m confluxia.indexer
```

The included deployment file tracks the five V2 trading pools, the fee pool, the verifier, and the hasher on testnet chain 945. Their start blocks come from the [frontend deployment config](../frontend/src/config/testnet.ts) and the [deployment journal](../contracts/ignition/deployments/chain-945/journal.jsonl). Set `RPC_URL` to an HTTP(S) or WS(S) EVM endpoint that serves historical blocks, receipts, and logs back to those heights. For another deployment, set `CHAIN_ID` and `CONTRACTS_FILE` and use a matching RPC endpoint. The worker rejects changes to the tracked contracts or their start blocks for an existing chain index to prevent gaps in historical coverage. Use a fresh index when changing that configuration.

## API

| Method and path | Access | Response |
| --- | --- | --- |
| `GET /health` | Public | API and database connectivity |
| `GET /v1/volume` | Public | Protocol deposit, withdrawal, and total volume for 1h, 24h, 7d, 30d, and all indexed history |
| `POST /v1/auth/challenge` | Public | A five-minute, one-use signing challenge for the requested action |
| `POST /v1/miner/addresses` | Miner hotkey and EVM signatures | The newly attached address or its existing attachment to the same hotkey |
| `POST /v1/miner/addresses/query` | Miner hotkey signature | The signer's attached addresses, per-address volume, and combined volume |
| `POST /v1/validators/weights` | Allowlisted validator hotkey signature | Miner hotkeys and normalized weights based on 24-hour volume |

To authenticate, send `hotkey` and `purpose` to the challenge endpoint. Use `attach_address`, `list_addresses`, or `validator_weights`. Include `evm_address` for `attach_address`. Sign the returned `message` exactly as UTF-8 bytes with the miner's or validator's sr25519 hotkey using `wallet.hotkey.sign(message.encode("utf-8"))`. For an attachment, sign the same message with the EVM account's `personal_sign` method. The service supports Bittensor format-42 SS58 hotkeys and EVM accounts that can produce an EIP-191 ECDSA signature. [Bittensor signing documentation](https://guides.learnbittensor.org/keys/btwallet/keypair), [ERC-191 signed data standard](https://eips.ethereum.org/EIPS/eip-191).

Send `challenge_id` and `hotkey_signature` to the action endpoint. Attachments also require `evm_signature`. Encode both signatures as `0x`-prefixed hex. Use a fresh challenge for each action. A wallet can belong to one hotkey per chain. Linked EVM addresses appear only in responses to their miner's signed requests. Set `AUTH_AUDIENCE` to the intended API origin for each deployment.

## Indexing and volume

The worker stores direct mined transactions, including reverted calls, and logs emitted by tracked contracts, including events emitted through intermediary contracts. Standard EVM JSON-RPC exposes mined blocks, receipts, and logs. Read-only RPC calls, pending transactions, and internal calls that emit no logs fall outside that coverage. The database stores transaction metadata and call selectors. Each batch commits atomically, and canonical-chain checks remove orphaned blocks and their transactions, logs, and volume after a reorg. [Ethereum JSON-RPC reference](https://ethereum.org/developers/docs/apis/json-rpc/).

Each successful deposit and withdrawal contributes its pool's gross denomination once. Totals include both legs. Deposits are attributed to the transaction sender, and withdrawals to the event's recipient. That attribution applies to indexed activity from before and after the address was attached. Amounts are decimal strings in EVM wei, with `10^18` wei per TAO.

A miner's weight is their attached wallets' 24-hour volume divided by the 24-hour volume of all attached wallets. Miners with no activity receive zero weight. The validator response includes the hotkeys and dimensionless decimal weight strings. Validator eligibility is managed through `VALIDATOR_HOTKEYS`.

Reports include `as_of` and `indexed_through` so clients can check backfill progress and freshness. Windows use UTC block timestamps relative to `as_of`. The default confirmation delay is 12 blocks. A new index reports `indexed_through: null` until its first batch commits.

## Verify

The integration test exercises indexing, reorg recovery, signed requests, and wallet privacy against PostgreSQL with a simulated EVM. Set `TEST_DATABASE_URL` to a disposable PostgreSQL database whose user can create schemas, then run from `backend/`.

```sh
python -m pip install -r requirements.txt httpx
python -m unittest discover -s tests -v
```
