# Confluxia backend

FastAPI serves the API from PostgreSQL using `asyncpg`. An independent asynchronous worker backfills and follows Bittensor EVM.

## Run locally

Run `docker compose up -d --build` from the workspace root. The root Compose file runs PostgreSQL, Subtensor, the API, indexer and nginx. The nginx image includes the compiled frontend. Open [the frontend](http://localhost/) or [API documentation](http://localhost/api/docs). Prefix the API routes below with `/api` when accessing them through nginx.

The API and indexer load the same `apps/backend/.env`. Copy [.env.example](.env.example) to start. Preserve the existing password in `DATABASE_URL`. Both use the Docker hostname `postgres`, the application user `confluxia` and the database `confluxia`. The PostgreSQL bootstrap database `colfluxia` is separate. The external Docker volumes and the password file `/etc/colfluxia/postgres-password` that [infrastructure/compose.yaml](https://github.com/confluxia/confluxia-mono/blob/main/infrastructure/compose.yaml) names must exist on the host.

| Setting | Purpose |
| --- | --- |
| `DATABASE_URL` | PostgreSQL connection |
| `RPC_URL` | Bittensor node, Ethereum and Substrate RPC. Defaults to `http://nginx/rpc`. |
| `CHAIN_ID`, `NETUID` | The chain, and the relayer manager's subnet. Default `945` and `727`. |
| `CONTRACTS_FILE` | Contracts to index. They must be on that chain. |
| `AUTH_AUDIENCE` | The public origin of this API, such as `https://app.confluxia.io`. Every signed message names it, so clients must use the same origin. |
| `CORS_ORIGINS` | JSON array of other sites whose pages may call the API, such as `["https://staging.example.com"]`. Empty by default: only the site that serves the API. |
| `VALIDATOR_HOTKEYS`, `VALIDATOR_PERMIT_ACCESS` | Who may fetch epoch inputs. See [Validator epochs](#validator-epochs). |
| `FEE_REWARD_PERCENT`, `RELAY_REWARD_PERCENT`, `RELAY_FULL_STAKE_TAO` | Reward settings. See [Rewards](#rewards). |
| `RELAY_MANAGER` | Relayer manager address. Relays stay disabled while it is unset. |
| `CONFIRMATIONS`, `BATCH_SIZE`, `RPC_CONCURRENCY`, `RPC_RATE`, `POLL_SECONDS`, `METAGRAPH_BLOCKS` | Indexer pacing |

## Testnet deployment

Build the contracts in `contracts/` with `yarn hardhat build`, then run `python3 scripts/deployments.py` from `apps/backend` to regenerate the active chain-945 addresses and ABI signatures (pass `964` for mainnet). A deployment includes five TAOConfluxia pools, the ConfluxiaRelayerManager proxy, its UpgradeTimelock and the shared MiMCSponge hasher and Groth16 verifier. The manager's address is the proxy's, which upgrades keep. Update the addresses in `apps/frontend/src/config/testnet.ts`, `bittensor/miner/confluxia_cli/pools.py` and `RELAY_MANAGER` to match.

After an upgrade of the manager, run the script again so that new functions and events are decoded, then rebuild the backend. The contract list stays the same, so no reindex is needed. Upgrades appear in `GET /v1/events` as `Upgraded` from the proxy and as `CallScheduled`, `CallExecuted` or `Cancelled` from the timelock.

A changed contract list needs a new index. Stop the indexer, then run `docker compose run --rm indexer python -m confluxia.indexer --reindex` and start it again. This deletes indexed blocks, transactions, events, volume and stored state for the chain. Linked wallets and relay jobs are kept. Do this soon after deploying: the local node keeps about 256 blocks (50 minutes), and older deposits cannot be indexed afterwards. `history_complete` in `GET /v1/pools` shows whether a pool is missing deposits.

The worker uses the local Bittensor node through `http://nginx/rpc`. Both Ethereum and Substrate RPC methods must be enabled. On an empty database it searches for the earliest locally retained block at or after deployment and follows the Ethereum finalized tag. CONFIRMATIONS adds an optional delay after finality. Earlier pruned history is absent from totals. Keep the worker running. If an outage exceeds node retention, restore the missing history from an archive or start a fresh index. The worker will not silently skip a gap.

## Contract and subnet state

When the indexer reaches the chain tip it reads the pools, relayer manager, staked operators and subnet prices at that finalized block, in one batched request per block, and stores them. The metagraph and subnet hyperparameters refresh every METAGRAPH_BLOCKS blocks, and at once when a linked hotkey registers, leaves or changes UID. The API answers from PostgreSQL, so its traffic does not reach the node. The one exception is `POST /v1/relay/proof`, which simulates the withdrawal to check its proof.

Indexed state snapshots identify their `block_number` and `block_time`. Operations that require fresh relay state return 503 when the required snapshot is at least 120 seconds old. Operators are found through staking events. An operator whose capacity cannot be read counts as having none.

## API

The categories below match [Swagger UI](http://localhost/api/docs). Use the paths as written for FastAPI or add `/api` through nginx. Public reads require no signature. Challenge requests identify the signer, and the corresponding action verifies the signature.

### Service & indexing

| Method and path | Access | Purpose |
| --- | --- | --- |
| `GET /health` | Public | Check API and database health |
| `GET /v1/index` | Public | Get the indexed block range |
| `GET /v1/status` | Public | Check chain and index status |

Use `/v1/index` to check the inclusive block range from `indexed_from` to `indexed_through`. Both are null before the first batch. Use `/v1/status` for `synced`, the chain ID and tracked contracts. Its `relays_enabled` field indicates whether a manager is configured. Check `/v1/relay` for current availability.

### Pools & notes

| Method and path | Access | Purpose |
| --- | --- | --- |
| `GET /v1/pools` | Public | List pools and balances |
| `GET /v1/pools/{address}/deposits` | Public | List deposit commitments in leaf order |
| `POST /v1/pools/{address}/spent` | Public | Check whether nullifiers were spent |

Use `start` and `limit` to read up to 2,048 commitments per page. Check `history_complete` before rebuilding the Merkle tree. The spent check accepts up to 100 `nullifier_hashes` and returns booleans in input order.

### Transactions & events

| Method and path | Access | Purpose |
| --- | --- | --- |
| `GET /v1/activity` | Public | Browse finalized transactions |
| `GET /v1/transactions/{tx_hash}` | Public | Look up a transaction by hash |
| `GET /v1/events` | Public | Browse contract events |

Combine these optional filters on `GET /v1/activity`. Address comparisons ignore letter case.

| Parameter | Matches |
| --- | --- |
| `method` | Exact function name, such as `deposit` or `withdraw`. These two methods also match indexed pool events from calls through intermediaries. |
| `caller` | The EVM transaction sender. For a relayed withdrawal this is usually the relayer. |
| `pool` | Pool contract address. Includes direct calls, deployments and events emitted by the pool. |
| `recipient` | The withdrawal destination. Supplying it alone implies `method=withdraw`. Combining it with another method returns HTTP 422. |
| `block_number` | An exact nonnegative block height. |
| `tx_hash` | An exact transaction hash, `0x` followed by 64 hex digits. |

For example, `GET /v1/activity?method=withdraw&recipient=0x1111111111111111111111111111111111111111&block_number=8658968` returns withdrawals addressed to that wallet in the specified block. Direct calls include reverted attempts, so check `successful` before counting transfers. For indirect calls, the pool and recipient must match the same withdrawal event.

Existing clients can still use `sender` for `caller` and `contract` for `pool`. Filter `/v1/events` by `contract`, event `name` or `operator`. Both feeds take a `limit` from 1 to 100. Pass each feed’s `next_cursor` back as its own `cursor` with the same filters for older pages.

### Analytics

| Method and path | Access | Purpose |
| --- | --- | --- |
| `GET /v1/volume` | Public | Get volume by pool and time window |
| `GET /v1/leaderboard` | Public | Rank miners by 24-hour volume |
| `GET /v1/relay/totals` | Public | Get 24-hour relay totals |

Volume includes aggregate windows and a `pools` map keyed by lowercase contract address. Pools with no recorded volume are omitted. The `period` parameter selects the range of the 24 intervals in `series`, limited to available indexed history. Choose `1h`, `24h` (default), `7d`, `30d` or `all`. Each interval counts distinct transactions with volume events. The response includes all time windows regardless of the period.

Volume and linked-address queries include `as_of` and `indexed_through` so clients can check backfill progress and freshness. Windows use UTC block timestamps relative to `as_of`. The default extra delay is zero blocks. A new index reports `indexed_through: null` until its first batch commits.

The leaderboard takes a `limit` from 1 to 100 (default 20). Ranking uses the last 24 hours of gross volume. When available, `reward_wei` is the latest finished epoch’s score and `actual_reward_wei` is the allocation calculated from its weight and emission budget. Both can be null. The public rows identify miners by hotkey and UID without listing linked wallets.

### Protocol & subnet

| Method and path | Access | Purpose |
| --- | --- | --- |
| `GET /v1/manager` | Public | Get relayer manager state |
| `GET /v1/subnet` | Public | Get subnet and metagraph state |
| `GET /v1/validators` | Public | Get validator access settings |
| `GET /v1/rewards` | Public | Get the withdrawal fee reward multiplier |

The manager reports the withdrawal fee, treasury, accrued fees, pending changes, exit delay, roles and custody. The `winding_down` and `subnet_replaced` fields can be null on older deployments. The reward multiplier controls scoring for eligible protocol fees. It does not change the fee charged on withdrawal. See [Rewards](#rewards).

### Relayer directory

| Method and path | Access | Purpose |
| --- | --- | --- |
| `GET /v1/relayers` | Public | List relayer positions |
| `GET /v1/relayers/{operator}` | Public | Get a relayer position by operator |

Positions include stake, collateral capacity, claimable TAO, unlock time, freeze status, relay counts, fees and polling status. Amounts in wei, rao and shares are decimal strings. Use the operator’s EVM address for a single position.

### Relayed withdrawals

| Method and path | Access | Purpose |
| --- | --- | --- |
| `GET /v1/relay` | Public | Check relay availability and fees |
| `POST /v1/relay/quote` | Public | Reserve a relayer for a withdrawal |
| `POST /v1/relay/proof` | Quote token | Submit the withdrawal proof |
| `POST /v1/relay/status` | Quote token | Track the withdrawal job |

Check `GET /v1/relay` before requesting a quote. The `configured` flag indicates a relay manager, `open` is the public miner switch, and `enabled` reflects the selected mode. Check `private_online` separately in private mode. Send the quote’s `token` in the proof and status request bodies. The proof endpoint simulates the call. The relayer broadcasts the withdrawal.

In public mode the service selects an online operator with enough free collateral, weighting the selection by staked alpha. Supply an optional `operator` to request a specific relayer. If that operator is unavailable, the quote fails. In private mode the designated private relayer handles every quote.

### Hotkey authentication

| Method and path | Access | Purpose |
| --- | --- | --- |
| `POST /v1/auth/challenge` | Hotkey and purpose | Request a single-use hotkey challenge |

Use a fresh challenge for each action. Send `hotkey` and `purpose`, then sign the exact UTF-8 `message` with `wallet.hotkey.sign(message.encode("utf-8"))`. Submit `challenge_id` and `hotkey_signature` within five minutes. For `attach_address` and `relay_poll`, include `evm_address` in the challenge request and supply `evm_signature` over the same message using `personal_sign`. Encode signatures as `0x`-prefixed hex.

| Purpose | Action |
| --- | --- |
| `attach_address` | Link a wallet |
| `list_addresses` | Query linked wallets and their volume |
| `miner_status` | Read a miner report |
| `enable_relayer`, `disable_relayer` | Change a miner’s relay participation |
| `relay_poll` | Poll as a public relayer |
| `validator_weights` | Fetch weights or epoch inputs with an authorized validator hotkey |

The service supports Bittensor format-42 SS58 hotkeys and EVM accounts that can produce an EIP-191 ECDSA signature. Set `AUTH_AUDIENCE` to the intended API origin for each deployment. See the [Bittensor signing documentation](https://guides.learnbittensor.org/keys/btwallet/keypair) and [ERC-191 signed data standard](https://eips.ethereum.org/EIPS/eip-191).

### Miner accounts

| Method and path | Access | Purpose |
| --- | --- | --- |
| `POST /v1/miner/addresses` | Hotkey + wallet signatures | Link an EVM wallet to a miner |
| `POST /v1/miner/addresses/query` | Miner hotkey signature | List linked wallets and traffic |
| `POST /v1/miner/status` | Miner hotkey signature | Get a miner report by hotkey |
| `POST /v1/miner/relayer/enable` | Miner hotkey signature | Opt a miner into public relaying |
| `POST /v1/miner/relayer/disable` | Miner hotkey signature | Opt a miner out of public relaying |

A miner can link multiple EVM wallets. Each wallet can belong to one hotkey per chain. When a hotkey leaves the subnet, the indexer deletes its wallet links, web sessions and relayer switch. Indexed transactions and past rewards stay. A wallet linked to an unregistered hotkey can be moved to another hotkey by linking it again.

Public relaying is opt-in per hotkey. Enable it before polling or accepting jobs. Disabling it stops new assignments immediately. Already accepted jobs can still settle and earn rewards. See the [relayer guide](https://github.com/confluxia/confluxia-relayer/blob/main/README.md).

### Miner wallet sessions

| Method and path | Access | Purpose |
| --- | --- | --- |
| `POST /v1/miner/evm/challenge` | Wallet address | Request a miner wallet challenge |
| `POST /v1/miner/evm/status` | Wallet signature | Verify a wallet and open a session |
| `POST /v1/miner/evm/report` | Bearer session | Read the miner report by session |
| `POST /v1/miner/evm/logout` | Bearer session | End a miner wallet session |

Sign the wallet challenge with the EVM account. The status response includes `linked`, `registered`, the report when available, and a seven-day `session` with `session_expires_at`. Send `Authorization: Bearer <session>` for report and logout requests.

### Validator epochs

| Method and path | Access | Purpose |
| --- | --- | --- |
| `POST /v1/validators/weights` | Validator hotkey signature | Get the latest finished epoch's weights |
| `POST /v1/rewards/epoch` | Validator hotkey signature | Get reward inputs for a finished epoch |

Validator eligibility comes from `VALIDATOR_HOTKEYS` and admin-added hotkeys. Set `VALIDATOR_PERMIT_ACCESS=true` to also accept any hotkey with a validator permit on NETUID.

Both operations require a fresh `validator_weights` challenge. On `POST /v1/rewards/epoch`, pass `epoch_block` as a query parameter to retrieve earlier stored inputs. See [Rewards](#rewards) for the calculation.

### Relayer jobs

| Method and path | Access | Purpose |
| --- | --- | --- |
| `POST /v1/relay/poll` | Hotkey + operator signatures | Poll for a public relayer job |
| `POST /v1/relay/private/challenge` | Private relayer address | Request a private relayer challenge |
| `POST /v1/relay/private/poll` | Private relayer signature | Poll for a private relayer job |
| `POST /v1/relay/accept` | Operator signature | Accept a job and obtain calldata |

Public relayers use `relay_poll` with a linked operator wallet. Private relayers use their own EVM challenge. Both poll endpoints return a ready job or null. The assigned operator signs the acceptance to receive calldata.

### Administration

| Method and path | Access | Purpose |
| --- | --- | --- |
| `POST /v1/admin/validators/challenge` | Admin address | Request a validator access challenge |
| `POST /v1/admin/validators/change` | Admin signature | Add or remove a validator allowlist entry |
| `POST /v1/admin/rewards/challenge` | Admin address | Request a fee reward challenge |
| `POST /v1/admin/rewards/percent` | Admin signature | Set the withdrawal fee reward multiplier |
| `POST /v1/admin/relaying/challenge` | Admin address | Request a public relaying switch challenge |
| `POST /v1/admin/relaying/enable` | Admin signature | Enable public relaying across miners |
| `POST /v1/admin/relaying/disable` | Admin signature | Disable public relaying across miners |
| `POST /v1/admin/relaying/mode/challenge` | Admin address | Request a relay mode challenge |
| `POST /v1/admin/relaying/mode` | Admin signature | Select public or private relaying |
| `POST /v1/admin/analytics/challenge` | Admin address | Request a miner analytics challenge |
| `POST /v1/admin/analytics/session` | Admin signature | Open a 12-hour read-only session |
| `POST /v1/admin/analytics/report` | Admin session | Read miner analytics by epoch |
| `POST /v1/admin/analytics/logout` | Admin session | End the session |

The analytics report lists volume, scores, payouts, weights and alpha per miner and epoch. The chain keeps only the last epoch's incentive and emission, so the indexer stores them once per epoch while it runs. A null value was never recorded. A neuron without dividends is shown with its whole emission as alpha earned, so in an epoch without valid weights that is its stake share, not a reward. See [Weights expire](https://github.com/confluxia/confluxia-mono/blob/main/docs/rewards.md#weights-expire).

The indexer stores the alpha price of every block. An epoch's alpha price is the average over its blocks. It values staked alpha and the miner emission in the epoch's reward inputs. After a restart the indexer can fill in the last 250 blocks only, because the node keeps no older state. An epoch with missing blocks averages the ones that were stored.

Request a challenge with the `evm_address` of a relayer manager admin (`DEFAULT_ADMIN_ROLE`) and the intended change. Sign the returned message with that wallet using `personal_sign`. Submit the matching change with `challenge_id` and `evm_signature`. The challenge binds the validator hotkey and action, reward percentage, switch state or mode and private address.

- Validator changes update the database allowlist immediately. Environment-configured hotkeys stay authorized until the environment changes.
- The reward percentage ranges from 100 to 200. It applies to the withdrawal fee component of the score.
- The public switch affects all miners. It does not disable private relaying. Private mode requires a `private_relayer` address.

## Indexing and volume

Each activity item identifies its source as ethereum or native. For native calls tx_hash and tx_index refer to the Substrate extrinsic, native_signer is the signing account and sender is the EVM source. The worker checks top-level EVM.call targets using the parent runtime metadata, matches System.Events by extrinsic index and reads EVM.Log and execution outcomes. Ethereum.transact is handled by the receipt path only. Native gas_used is unknown. Wrapped native calls such as Utility.batch and Proxy.proxy are outside direct-call coverage. Decoded integers and wei amounts are decimal strings. Hex calldata, topics and data are retained even if decoding fails. Feed data comes from public chain activity and does not include private wallet-to-hotkey associations.

The worker stores direct mined transactions, including reverted calls, and logs emitted by tracked contracts, including events emitted through intermediary contracts. Standard EVM JSON-RPC exposes mined blocks, receipts, and logs. Read-only RPC calls, pending transactions, and internal calls that emit no logs fall outside that coverage. The database stores transaction metadata, calldata, selectors and decoded arguments. Each batch commits atomically, and canonical-chain checks remove orphaned blocks and their transactions, logs, and volume after a reorg. [Ethereum JSON-RPC reference](https://ethereum.org/developers/docs/apis/json-rpc/).

Each successful deposit and withdrawal contributes its pool's gross denomination once. Totals include both legs. Deposits are attributed to the transaction sender, and withdrawals to the event's recipient. That attribution applies to indexed activity from before and after the address was attached. Amounts are decimal strings in EVM wei, with `10^18` wei per TAO.

## Rewards

The whole mechanism, with an example, is in [docs/rewards.md](https://github.com/confluxia/confluxia-mono/blob/main/docs/rewards.md). This section covers the backend's part.

The formula is in [scoring.py](confluxia/scoring.py). The validator carries an identical copy. [rewards.py](confluxia/rewards.py) selects an epoch's transactions, and `epoch_inputs` in [views.py](confluxia/views.py) adds the epoch, its alpha price, the miner emission and the registered hotkeys. An epoch lasts `Tempo` blocks (360 on SN727). It covers the blocks after the previous epoch block, up to and including its own.

- **Score** (`owed_wei`) adds up three parts:
  - the gas of successful direct pool deposits and withdrawals sent by linked wallets,
  - the protocol fee of successful withdrawals to linked wallets × the fee reward rate (`FEE_REWARD_PERCENT`, 150 by default; an admin can set 100 to 200),
  - the gas of finalized public relays × `RELAY_REWARD_PERCENT` / 100 × min(1, stake value / `RELAY_FULL_STAKE_TAO`).
- **Stake value** is the operator's staked alpha at the epoch's average alpha price.
- **No relay reward** goes to operators that are frozen, unregistered or paused by the backend. Relays to the miner's own linked wallets, private relayer jobs and the gas of native Substrate calls are left out.
- **Payout pool**: all protocol fees of the epoch, from every user, but no more than the epoch's miner emission at the epoch's average alpha price. Registered miners with a score share it in proportion to their scores. Nothing carries over to the next epoch.
- **Weights**: a miner's payout divided by the miner emission. The subnet owner's hotkey gets the rest.

The inputs of each finished epoch are collected once, when they are first requested, and stored in `epoch_inputs`. `POST /v1/rewards/epoch` returns them, and the [validator](https://github.com/confluxia/confluxia-validator/blob/main/README.md) calculates its weights from them. `POST /v1/validators/weights` returns the weights the backend calculates from the same inputs, stored in `epoch_weights`. Both can return 503 while the index is behind, or when the epoch, owner or miner emission cannot be read.

The miner reports from `POST /v1/miner/status` and `POST /v1/miner/evm/status` also show the score of the epoch in progress, counted from the block after the last epoch block.

## Verify

The API documentation tests check that every endpoint has one category and that the README matches OpenAPI. They run without a database. The integration suite exercises indexing, reorg recovery, signed requests, and wallet privacy against PostgreSQL with a simulated EVM. Set `TEST_DATABASE_URL` to a disposable PostgreSQL database whose user can create schemas, then run from `apps/backend`.

```sh
python -m pip install -r requirements.txt httpx
python -m unittest discover -s tests -v
```
