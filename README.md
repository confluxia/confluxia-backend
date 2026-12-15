# Confluxia backend

FastAPI serves the API from PostgreSQL using `asyncpg`. An independent asynchronous worker backfills and follows Bittensor EVM.

## Run locally

Run `docker compose up -d --build` from the workspace root. The root Compose file runs PostgreSQL, Subtensor, the API, indexer and nginx. The nginx image includes the compiled frontend. Open [the frontend](http://localhost/) or [API documentation](http://localhost/api/docs). Prefix the API routes below with `/api` when accessing them through nginx.

The API and indexer load the same `backend/.env`. Preserve the existing password in DATABASE_URL. Both use the Docker hostname postgres, the application user confluxia and database confluxia. The PostgreSQL bootstrap database colfluxia is separate. The existing external volumes colfluxia_postgres and colfluxia_testnet and the password file /etc/colfluxia/postgres-password must exist on this host. Set AUTH_AUDIENCE to the browser origin and VALIDATOR_HOTKEYS to the JSON array of authorized hotkeys.

## Testnet deployment

Run `python3 scripts/deployments.py` from this directory to regenerate the active chain-945 addresses and ABI signatures from the sibling contracts repository. The active deployment includes five TAOConfluxia V3 pools, ConfluxiaFeeManager and the shared MiMCSponge and VerifierV2 dependencies. The legacy pools and MinerPool are excluded. Changing the deployment fingerprint requires a fresh index.

The worker uses the local Bittensor node through `http://nginx/rpc`. Both Ethereum and Substrate RPC methods must be enabled. On an empty database it searches for the earliest locally retained block at or after deployment and follows the Ethereum finalized tag. CONFIRMATIONS adds an optional delay after finality. Earlier pruned history is absent from totals. Keep the worker running. If an outage exceeds node retention, restore the missing history from an archive or start a fresh index. The worker will not silently skip a gap.

## Activity feed

`GET /v1/volume` returns aggregate windows and a pools map keyed by lowercase contract address. Each pool has the same time windows and decimal wei strings as the aggregate. Pools with no recorded volume are omitted. The indexed_from and indexed_through fields give the available block range.

`GET /v1/index` reports chain_id and the inclusive indexed_from and indexed_through heights. `GET /v1/activity?limit=25` returns the newest transactions and their ordered events. Supply the returned next_cursor as cursor for older pages. Limit ranges from 1 to 100. Filter by sender or contract address. Contract matches direct calls, deployments and emitted logs.

Each item identifies its source as ethereum or native. For native calls tx_hash and tx_index refer to the Substrate extrinsic, native_signer is the signing account and sender is the EVM source. The worker checks top-level EVM.call targets using the parent runtime metadata, matches System.Events by extrinsic index and reads EVM.Log and execution outcomes. Ethereum.transact is handled by the receipt path only. Native gas_used is unknown. Wrapped native calls such as Utility.batch and Proxy.proxy are outside direct-call coverage. Decoded integers and wei amounts are decimal strings. Hex calldata, topics and data are retained even if decoding fails. Feed data comes from public chain activity and does not include private wallet-to-hotkey associations.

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

The worker stores direct mined transactions, including reverted calls, and logs emitted by tracked contracts, including events emitted through intermediary contracts. Standard EVM JSON-RPC exposes mined blocks, receipts, and logs. Read-only RPC calls, pending transactions, and internal calls that emit no logs fall outside that coverage. The database stores transaction metadata, calldata, selectors and decoded arguments. Each batch commits atomically, and canonical-chain checks remove orphaned blocks and their transactions, logs, and volume after a reorg. [Ethereum JSON-RPC reference](https://ethereum.org/developers/docs/apis/json-rpc/).

Each successful deposit and withdrawal contributes its pool's gross denomination once. Totals include both legs. Deposits are attributed to the transaction sender, and withdrawals to the event's recipient. That attribution applies to indexed activity from before and after the address was attached. Amounts are decimal strings in EVM wei, with `10^18` wei per TAO.

A miner's weight is their attached wallets' 24-hour volume divided by the 24-hour volume of all attached wallets. Miners with no activity receive zero weight. The validator response includes the hotkeys and dimensionless decimal weight strings. Validator eligibility is managed through `VALIDATOR_HOTKEYS`.

Reports include `as_of` and `indexed_through` so clients can check backfill progress and freshness. Windows use UTC block timestamps relative to `as_of`. The default extra delay is zero blocks. A new index reports `indexed_through: null` until its first batch commits.

## Verify

The integration test exercises indexing, reorg recovery, signed requests, and wallet privacy against PostgreSQL with a simulated EVM. Set `TEST_DATABASE_URL` to a disposable PostgreSQL database whose user can create schemas, then run from `backend/`.

```sh
python -m pip install -r requirements.txt httpx
python -m unittest discover -s tests -v
```

The optional period query parameter on `GET /v1/volume` selects 1h, 24h (default), 7d, 30d or all for the series field. Its 24 intervals cover the selected period within available indexed history. Each interval includes deposit and withdrawal amounts in wei and the number of distinct transactions with volume events.

`GET /v1/leaderboard?limit=20` returns the top 1–100 active linked miners by gross volume over the previous 24 hours. Each public row contains only the full SS58 hotkey in hotkey and a decimal volume_wei string. The hotkey-to-wallet mapping requires a signed private query.
