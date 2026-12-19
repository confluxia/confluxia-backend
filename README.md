# Confluxia backend

FastAPI serves the API from PostgreSQL using `asyncpg`. An independent asynchronous worker backfills and follows Bittensor EVM.

## Run locally

Run `docker compose up -d --build` from the workspace root. The root Compose file runs PostgreSQL, Subtensor, the API, indexer and nginx. The nginx image includes the compiled frontend. Open [the frontend](http://localhost/) or [API documentation](http://localhost/api/docs). Prefix the API routes below with `/api` when accessing them through nginx.

The API and indexer load the same `backend/.env`. Preserve the existing password in DATABASE_URL. Both use the Docker hostname postgres, the application user confluxia and database confluxia. The PostgreSQL bootstrap database colfluxia is separate. The existing external volumes colfluxia_postgres and colfluxia_testnet_v2 and the password file /etc/colfluxia/postgres-password must exist on this host. CHAIN_ID and NETUID select the chain and the relayer manager's subnet, and CONTRACTS_FILE must list contracts on that chain. Set AUTH_AUDIENCE to the browser origin and VALIDATOR_HOTKEYS to the JSON array of authorized hotkeys.

## Testnet deployment

Build the sibling contracts repository with `yarn hardhat build`, then run `python3 scripts/deployments.py` from this directory to regenerate the active chain-945 addresses and ABI signatures (pass `964` for mainnet). A deployment includes five TAOConfluxia pools, the ConfluxiaRelayerManager proxy, its UpgradeTimelock and the shared MiMCSponge and VerifierV2 dependencies. The manager's address is the proxy's, which upgrades keep. Update the addresses in `frontend/src/config/testnet.ts`, `miner/confluxia_cli/pools.py` and `RELAY_MANAGER` to match.

After an upgrade of the manager, run the script again so that new functions and events are decoded, then rebuild the backend. The contract list stays the same, so no reindex is needed. Upgrades appear in `GET /v1/events` as `Upgraded` from the proxy and as `CallScheduled`, `CallExecuted` or `Cancelled` from the timelock.

A changed contract list needs a new index. Stop the indexer, then run `docker compose run --rm indexer python -m confluxia.indexer --reindex` and start it again. This deletes indexed blocks, transactions, events, volume and stored state for the chain. Linked wallets and relay jobs are kept. Do this soon after deploying: the local node keeps about 256 blocks (50 minutes), and older deposits cannot be indexed afterwards. `history_complete` in `GET /v1/pools` shows whether a pool is missing deposits.

The worker uses the local Bittensor node through `http://nginx/rpc`. Both Ethereum and Substrate RPC methods must be enabled. On an empty database it searches for the earliest locally retained block at or after deployment and follows the Ethereum finalized tag. CONFIRMATIONS adds an optional delay after finality. Earlier pruned history is absent from totals. Keep the worker running. If an outage exceeds node retention, restore the missing history from an archive or start a fresh index. The worker will not silently skip a gap.

## Contract and subnet state

When the indexer reaches the chain tip it reads the pools, relayer manager, staked operators and subnet prices at that finalized block, in one batched request per block, and stores them. The metagraph and subnet hyperparameters refresh every METAGRAPH_BLOCKS blocks, and at once when a linked hotkey registers, leaves or changes UID. The API answers from PostgreSQL, so its traffic does not reach the node. The one exception is `POST /v1/relay/proof`, which simulates the withdrawal to check its proof.

Each response gives the `block_number` and `block_time` it describes. Relay endpoints return 503 if that state is over 120 seconds old. Operators are found through Staked events. An operator whose capacity cannot be read counts as having none.

| Method and path | Access | Response |
| --- | --- | --- |
| `GET /v1/status` | Public | Chain, netuid, indexed range, whether the index is synced, and contract addresses |
| `GET /v1/pools` | Public | Denomination, balance, deposits, withdrawals, unspent notes and latest Merkle root of each pool |
| `GET /v1/pools/{address}/deposits` | Public | Ordered commitments for rebuilding the Merkle tree |
| `POST /v1/pools/{address}/spent` | Public | Whether up to 100 `nullifier_hashes` are spent |
| `GET /v1/manager` | Public | Fee, treasury, accrued fees, pending changes, exit delay, role members and custody. `winding_down` and `subnet_replaced` are null if the manager does not report them |
| `GET /v1/relayers`, `GET /v1/relayers/{operator}` | Public | Stake, collateral capacity, credited surplus TAO, unlock time, freeze status, relayed withdrawals and fees, and whether each operator is polling for jobs |
| `GET /v1/subnet` | Public | Alpha prices, weight-setting hyperparameters and neurons by UID |
| `GET /v1/events` | Public | Every pool and manager event. Filter by `contract`, `name` or `operator` |
| `GET /v1/transactions/{hash}` | Public | One finalized transaction and its events |
| `POST /v1/miner/status` | Miner hotkey signature (`miner_status`) | The signer's neuron, linked operators, free collateral, relay earnings, recent jobs and traffic volume |
| `POST /v1/rewards/epoch` | Validator hotkey signature (`validator_weights`) | The inputs of the latest finished epoch, or of `?epoch_block=`. See [Rewards](#rewards) |
| `POST /v1/validators/weights` | Validator hotkey signature (`validator_weights`) | Weights by hotkey for the latest finished epoch, and the amounts behind them. See [Rewards](#rewards) |

Fields ending in `_wei`, `_rao` and `_shares` are decimal strings. Public responses never link a hotkey to an operator address.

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
| `POST /v1/admin/rewards/challenge`, then `POST /v1/admin/rewards/percent` | EVM signature of a relayer manager admin | Sets the gas reward percentage from 100 to 200. The challenge names the value, so the signature fixes it. `GET /v1/rewards` is public and returns the current value |
| `GET /v1/validators`, `POST /v1/admin/validators/challenge`, then `POST /v1/admin/validators/change` | Listing is public. Changes need an EVM signature of a relayer manager admin | Adds or removes a validator hotkey with no restart. The challenge names the action and the hotkey. Hotkeys in `VALIDATOR_HOTKEYS` still apply, and only an environment change removes them |
| `POST /v1/admin/relaying/challenge`, then `POST /v1/admin/relaying/enable` or `/disable` | EVM `personal_sign` signature (`evm_signature`) of a relayer manager admin (`DEFAULT_ADMIN_ROLE`). Hotkeys cannot act as admin | Switches relaying on or off for all miners. Request a challenge with the admin's `evm_address` and `enabled`, sign `message`, and send `challenge_id` and the signature. Disabled means no quotes, polls or acceptances; settled jobs are unaffected |
| `POST /v1/admin/relaying/mode/challenge`, then `POST /v1/admin/relaying/mode` | EVM signature of a relayer manager admin | `private` sends every withdrawal to the admin's `private_relayer` address. `public` assigns miners' relayers at random, weighted by staked alpha. The default is private |
| `POST /v1/relay/private/challenge`, then `POST /v1/relay/private/poll` | EVM signature of the private relayer | Its next withdrawal job |
| `POST /v1/miner/relayer/enable`, `POST /v1/miner/relayer/disable` | Miner hotkey signature (`enable_relayer`, `disable_relayer`) | Turns relaying on or off for every address linked to the hotkey. Returns `hotkey` and `relayer_enabled` |

To authenticate, send `hotkey` and `purpose` to the challenge endpoint. Use `attach_address`, `list_addresses`, or `validator_weights`. Include `evm_address` for `attach_address`. Sign the returned `message` exactly as UTF-8 bytes with the miner's or validator's sr25519 hotkey using `wallet.hotkey.sign(message.encode("utf-8"))`. For an attachment, sign the same message with the EVM account's `personal_sign` method. The service supports Bittensor format-42 SS58 hotkeys and EVM accounts that can produce an EIP-191 ECDSA signature. [Bittensor signing documentation](https://guides.learnbittensor.org/keys/btwallet/keypair), [ERC-191 signed data standard](https://eips.ethereum.org/EIPS/eip-191).

Send `challenge_id` and `hotkey_signature` to the action endpoint. Attachments also require `evm_signature`. Encode both signatures as `0x`-prefixed hex. Use a fresh challenge for each action. A wallet can belong to one hotkey per chain. When a hotkey leaves the subnet, the indexer deletes its wallet links, web sessions and relayer switch; indexed transactions and past rewards stay. A wallet linked to a hotkey that is not registered can also be moved to another hotkey by linking it again. Linked EVM addresses appear only in responses to signed requests from their miner or a validator. Set `AUTH_AUDIENCE` to the intended API origin for each deployment.

## Indexing and volume

The worker stores direct mined transactions, including reverted calls, and logs emitted by tracked contracts, including events emitted through intermediary contracts. Standard EVM JSON-RPC exposes mined blocks, receipts, and logs. Read-only RPC calls, pending transactions, and internal calls that emit no logs fall outside that coverage. The database stores transaction metadata, calldata, selectors and decoded arguments. Each batch commits atomically, and canonical-chain checks remove orphaned blocks and their transactions, logs, and volume after a reorg. [Ethereum JSON-RPC reference](https://ethereum.org/developers/docs/apis/json-rpc/).

Each successful deposit and withdrawal contributes its pool's gross denomination once. Totals include both legs. Deposits are attributed to the transaction sender, and withdrawals to the event's recipient. That attribution applies to indexed activity from before and after the address was attached. Amounts are decimal strings in EVM wei, with `10^18` wei per TAO.

Validator eligibility is managed through `VALIDATOR_HOTKEYS`. Set `VALIDATOR_PERMIT_ACCESS=true` to also accept any hotkey with a validator permit on NETUID.

## Rewards

`POST /v1/validators/weights` returns weights for the latest finished epoch. They are calculated once per epoch and stored in `epoch_weights`, so every validator gets the same ones. An epoch lasts `Tempo` blocks (360 on SN727). The window is the blocks after the previous epoch's block, up to the epoch's block. Each miner is owed, in TAO:

**Payout:** the gas, fee and relaying amounts make up a miner's score. Miners share all protocol fees collected in the epoch, from every user, in proportion to their scores, capped at the miner emission. The owner takes the rest. Fees of an epoch with no scoring miner are not carried over.

Validators read each epoch's inputs from `POST /v1/rewards/epoch` (add `?epoch_block=` for an earlier one), signed like `/v1/validators/weights`. The inputs include every miner's linked EVM wallets and their transactions, so they are not public. A validator can recalculate with `confluxia-validator --check`. `confluxia/scoring.py` is identical to the validator's copy.

- **Gas reward:** the gas of direct pool deposits and withdrawals sent by the miner's linked wallets, at 100%.
- **Fee reward:** `fee * rate / 100`. The fee is the protocol fee of the miner's own withdrawals, so bigger pools pay more. A relayer manager admin sets the rate from 100 to 200. It defaults to `FEE_REWARD_PERCENT` (150).
- **Fees:** protocol fees are tracked (`traffic_fees_wei`) but earn nothing for now.
- **Relaying:** `gas of finalized relays * RELAY_REWARD_PERCENT * min(1, stake / RELAY_FULL_STAKE_TAO)`. Stake is the operator's alpha at the current spot price. Frozen, paused or unregistered operators and relays to the miner's own linked wallets earn nothing.
- **Total:** gas reward plus relaying.

A miner can link any number of EVM addresses (1:N). Each address belongs to one hotkey.

Relaying is opt-in per hotkey: until the miner calls `POST /v1/miner/relayer/enable`, `relay/poll` and `relay/accept` answer 403 and `relay/quote` never picks its addresses. Disabling stops new assignments at once. Jobs already accepted can still settle and be rewarded. A relayer manager admin can also switch relaying off for all miners. These rules apply in public mode, where `relay/quote` picks among online relayers with enough free collateral, with a chance in proportion to their staked alpha. In private mode the on/off switch does not apply and every quote goes to the private relayer, miners get no jobs and no one earns relay rewards. See the [relayer](../relayer/README.md). `relay/quote` takes an optional `operator` to use a relayer the user chose. If that relayer cannot take the job, the quote fails and no other is picked.

The relaying percentage defaults to 120 and the full stake to 100 TAO. Relay fees that traffic makers pay are excluded: they go to another miner, so anyone with two hotkeys could collect a reward on them for free. Gas of native EVM calls is unknown and earns nothing.

A weight is the amount owed divided by the subnet's miner emission over the same epoch. The rest goes to the subnet owner's UID, where Bittensor burns or recycles it. If emission is too small, every miner gets the same fraction. `POST /v1/miner/status` and `POST /v1/miner/evm/status` report the epoch in progress: everything after the last epoch's block.

The endpoint answers 503 while the index is behind, or if the epoch, owner or miner emission cannot be read. The [validator](../validator/README.md) commits the weights.

Reports include `as_of` and `indexed_through` so clients can check backfill progress and freshness. Windows use UTC block timestamps relative to `as_of`. The default extra delay is zero blocks. A new index reports `indexed_through: null` until its first batch commits.

## Verify

The integration test exercises indexing, reorg recovery, signed requests, and wallet privacy against PostgreSQL with a simulated EVM. Set `TEST_DATABASE_URL` to a disposable PostgreSQL database whose user can create schemas, then run from `backend/`.

```sh
python -m pip install -r requirements.txt httpx
python -m unittest discover -s tests -v
```

The optional period query parameter on `GET /v1/volume` selects 1h, 24h (default), 7d, 30d or all for the series field. Its 24 intervals cover the selected period within available indexed history. Each interval includes deposit and withdrawal amounts in wei and the number of distinct transactions with volume events.

`GET /v1/leaderboard?limit=20` returns the top 1–100 active linked miners by gross volume over the previous 24 hours. Each public row contains only the full SS58 hotkey in hotkey and a decimal volume_wei string. Only validators can read the hotkey-to-wallet mapping, through `POST /v1/rewards/epoch`.
