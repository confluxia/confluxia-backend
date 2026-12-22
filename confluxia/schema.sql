CREATE TABLE IF NOT EXISTS indexed_chains (
    chain_id bigint PRIMARY KEY,
    deployment_fingerprint text NOT NULL
);

CREATE TABLE IF NOT EXISTS indexed_blocks (
    chain_id bigint NOT NULL REFERENCES indexed_chains,
    number bigint NOT NULL,
    hash bytea NOT NULL,
    block_time timestamptz NOT NULL,
    PRIMARY KEY (chain_id, number)
);

CREATE TABLE IF NOT EXISTS contract_transactions (
    chain_id bigint NOT NULL,
    tx_hash bytea NOT NULL,
    block_number bigint NOT NULL,
    tx_index integer NOT NULL,
    sender text NOT NULL,
    destination text,
    created_contract text,
    selector bytea NOT NULL,
    value_wei numeric(78, 0) NOT NULL,
    successful boolean NOT NULL,
    gas_used bigint NOT NULL,
    PRIMARY KEY (chain_id, tx_hash),
    FOREIGN KEY (chain_id, block_number) REFERENCES indexed_blocks ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS contract_transactions_block_idx
    ON contract_transactions (chain_id, block_number);

CREATE TABLE IF NOT EXISTS contract_logs (
    chain_id bigint NOT NULL,
    tx_hash bytea NOT NULL,
    log_index integer NOT NULL,
    contract_address text NOT NULL,
    topics bytea[] NOT NULL,
    data bytea NOT NULL,
    PRIMARY KEY (chain_id, tx_hash, log_index),
    FOREIGN KEY (chain_id, tx_hash) REFERENCES contract_transactions ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS volume_events (
    chain_id bigint NOT NULL,
    tx_hash bytea NOT NULL,
    log_index integer NOT NULL,
    block_time timestamptz NOT NULL,
    participant text NOT NULL,
    is_deposit boolean NOT NULL,
    amount_wei numeric(78, 0) NOT NULL CHECK (amount_wei > 0),
    PRIMARY KEY (chain_id, tx_hash, log_index),
    FOREIGN KEY (chain_id, tx_hash, log_index) REFERENCES contract_logs ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS volume_events_time_idx
    ON volume_events (chain_id, block_time);
CREATE INDEX IF NOT EXISTS volume_events_participant_idx
    ON volume_events (chain_id, participant, block_time);

CREATE TABLE IF NOT EXISTS miner_addresses (
    chain_id bigint NOT NULL,
    evm_address text NOT NULL,
    hotkey text NOT NULL,
    linked_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    PRIMARY KEY (chain_id, evm_address)
);

CREATE INDEX IF NOT EXISTS miner_addresses_hotkey_idx ON miner_addresses (chain_id, hotkey);

CREATE TABLE IF NOT EXISTS auth_challenges (
    id uuid PRIMARY KEY,
    chain_id bigint NOT NULL,
    hotkey text NOT NULL,
    purpose text NOT NULL,
    evm_address text,
    audience text NOT NULL,
    expires_at timestamptz NOT NULL
);

CREATE INDEX IF NOT EXISTS auth_challenges_expiry_idx ON auth_challenges (expires_at);

ALTER TABLE contract_transactions
    ALTER COLUMN gas_used DROP NOT NULL,
    ADD COLUMN IF NOT EXISTS calldata bytea,
    ADD COLUMN IF NOT EXISTS method text,
    ADD COLUMN IF NOT EXISTS arguments jsonb,
    ADD COLUMN IF NOT EXISTS native_block_hash bytea,
    ADD COLUMN IF NOT EXISTS native_signer text;
ALTER TABLE contract_logs
    ADD COLUMN IF NOT EXISTS event_name text,
    ADD COLUMN IF NOT EXISTS arguments jsonb;

CREATE INDEX IF NOT EXISTS activity_order ON contract_transactions
    (chain_id, block_number DESC, tx_index DESC, tx_hash DESC);
CREATE INDEX IF NOT EXISTS activity_sender ON contract_transactions
    (chain_id, sender, block_number DESC, tx_index DESC, tx_hash DESC);
CREATE INDEX IF NOT EXISTS activity_logs ON contract_logs (chain_id, contract_address, tx_hash);

CREATE INDEX IF NOT EXISTS pool_deposit_leaf_idx
    ON contract_logs (chain_id, contract_address, ((arguments->>'leafIndex')::integer))
    WHERE event_name = 'Deposit';

CREATE TABLE IF NOT EXISTS relay_operators (
    manager text NOT NULL,
    operator text NOT NULL,
    hotkey text NOT NULL,
    seen timestamptz NOT NULL DEFAULT now(),
    paused boolean NOT NULL DEFAULT false,
    PRIMARY KEY(manager,operator)
);
CREATE TABLE IF NOT EXISTS relay_jobs (
    id uuid PRIMARY KEY,
    ticket bytea UNIQUE NOT NULL,
    manager text NOT NULL,
    operator text NOT NULL,
    hotkey text NOT NULL,
    pool text NOT NULL,
    recipient text NOT NULL,
    amount numeric(78,0) NOT NULL,
    fee numeric(78,0) NOT NULL,
    created timestamptz NOT NULL DEFAULT now(),
    deadline timestamptz NOT NULL DEFAULT now()+interval '120 seconds',
    state text NOT NULL DEFAULT 'quoted',
    nullifier text,
    calldata bytea,
    digest bytea,
    acceptance text,
    conflict text,
    conflict_recipient text,
    tx bytea UNIQUE,
    protocol_fee numeric(78,0),
    settled timestamptz,
    gas_used bigint,
    FOREIGN KEY(manager,operator) REFERENCES relay_operators
);
CREATE UNIQUE INDEX IF NOT EXISTS relay_unique_spend ON relay_jobs(pool,nullifier)
    WHERE state <> 'expired';
CREATE INDEX IF NOT EXISTS relay_queue ON relay_jobs(manager,operator,state,deadline);
CREATE INDEX IF NOT EXISTS relay_rewards ON relay_jobs(manager,settled);
CREATE INDEX IF NOT EXISTS relay_withdrawals ON contract_logs(chain_id,contract_address,(arguments->>'nullifierHash'))
    WHERE event_name='Withdrawal';
ALTER TABLE relay_jobs ADD COLUMN IF NOT EXISTS freeze_tx bytea,
    ADD COLUMN IF NOT EXISTS freeze_finalized boolean DEFAULT false;

-- Latest contract and subnet state, read by the indexer at a finalized block.
CREATE TABLE IF NOT EXISTS chain_state (
    chain_id bigint NOT NULL,
    name text NOT NULL,
    block_number bigint NOT NULL,
    block_time timestamptz NOT NULL,
    data jsonb NOT NULL,
    PRIMARY KEY (chain_id, name)
);
CREATE TABLE IF NOT EXISTS operator_state (
    chain_id bigint NOT NULL,
    operator text NOT NULL,
    block_number bigint NOT NULL,
    shares numeric(78,0) NOT NULL,
    alpha_rao numeric(78,0) NOT NULL,
    capacity_wei numeric(78,0) NOT NULL,
    unlock_at bigint NOT NULL,
    evidence text,
    frozen_at bigint NOT NULL,
    -- UID of the privately linked hotkey. Never include it in public responses.
    uid integer,
    PRIMARY KEY (chain_id, operator)
);
CREATE INDEX IF NOT EXISTS contract_logs_event ON contract_logs (chain_id, contract_address, event_name);
CREATE INDEX IF NOT EXISTS contract_logs_operator ON contract_logs (chain_id, (arguments->>'operator'))
    WHERE arguments ? 'operator';
-- Gas used at the block's base fee. Unknown for native EVM calls.
ALTER TABLE contract_transactions ADD COLUMN IF NOT EXISTS gas_cost_wei numeric(78,0);
-- The inputs of each epoch's rewards, collected once so that everyone calculates from the same ones.
CREATE TABLE IF NOT EXISTS epoch_inputs (
    chain_id bigint NOT NULL,
    netuid integer NOT NULL,
    epoch_block bigint NOT NULL,
    data jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (chain_id, netuid, epoch_block)
);
-- Weights already handed to validators. Each epoch is calculated once so that all of them agree.
CREATE TABLE IF NOT EXISTS epoch_weights (
    chain_id bigint NOT NULL,
    netuid integer NOT NULL,
    epoch_block bigint NOT NULL,
    data jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (chain_id, netuid, epoch_block)
);
-- Surplus TAO credited to the position. Only redeemTao pays it.
ALTER TABLE operator_state ADD COLUMN IF NOT EXISTS claimable_tao_wei numeric(78,0) NOT NULL DEFAULT 0;

-- Miner-level switches, keyed by hotkey. A miner is a supply maker by default and relays only after opting in.
CREATE TABLE IF NOT EXISTS miner_settings (
    chain_id bigint NOT NULL,
    hotkey text NOT NULL,
    relayer_enabled boolean NOT NULL DEFAULT false,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (chain_id, hotkey)
);

-- Owner kill switch for relaying across all miners. A missing row means enabled.
CREATE TABLE IF NOT EXISTS relay_settings (
    chain_id bigint PRIMARY KEY,
    enabled boolean NOT NULL DEFAULT true,
    updated_by text,
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- Owner-set multiplier of the gas reward, in percent. A missing row means the configured default.
CREATE TABLE IF NOT EXISTS reward_settings (
    chain_id bigint PRIMARY KEY,
    traffic_percent integer NOT NULL CHECK (traffic_percent BETWEEN 100 AND 200),
    updated_by text,
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- Web sessions of miners, opened by signing with a linked EVM wallet. Only a hash of the token is stored.
CREATE TABLE IF NOT EXISTS evm_sessions (
    token_hash bytea PRIMARY KEY,
    chain_id bigint NOT NULL,
    evm_address text NOT NULL,
    expires_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS evm_sessions_expiry_idx ON evm_sessions (expires_at);

-- Validator hotkeys that an admin added from the web app. VALIDATOR_HOTKEYS from the environment still applies.
CREATE TABLE IF NOT EXISTS validator_hotkeys (
    chain_id bigint NOT NULL,
    hotkey text NOT NULL,
    added_by text NOT NULL,
    added_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (chain_id, hotkey)
);

-- private: every withdrawal goes to the one relayer below, and miners get none.
-- public: the backend picks a miner's relayer at random, weighted by its stake.
ALTER TABLE relay_settings
    ADD COLUMN IF NOT EXISTS mode text NOT NULL DEFAULT 'private' CHECK (mode IN ('private', 'public')),
    ADD COLUMN IF NOT EXISTS private_relayer text;
DROP VIEW IF EXISTS relayed_withdrawals;

-- Each neuron's chain results for one epoch, stored by the indexer. The chain keeps only the latest ones.
CREATE TABLE IF NOT EXISTS epoch_neurons (
    chain_id bigint NOT NULL,
    netuid integer NOT NULL,
    epoch_block bigint NOT NULL,
    hotkey text NOT NULL,
    uid integer NOT NULL,
    coldkey text,
    incentive integer NOT NULL,
    emission_rao numeric(78,0) NOT NULL,
    alpha_price_wei numeric(78,0),
    PRIMARY KEY (chain_id, netuid, epoch_block, hotkey)
);

-- Emission is incentive plus dividends, so the miners' part needs both and the alpha that all miners shared.
-- miner_share is the fraction of the subnet's alpha that miners got. Null in epochs recorded before these.
ALTER TABLE epoch_neurons ADD COLUMN IF NOT EXISTS dividends integer,
    ADD COLUMN IF NOT EXISTS miner_share double precision,
    ADD COLUMN IF NOT EXISTS miner_pool_rao numeric(78,0);

-- Read-only web sessions of admins for the miner analytics. Only a hash of the token is stored.
CREATE TABLE IF NOT EXISTS admin_sessions (
    token_hash bytea PRIMARY KEY,
    chain_id bigint NOT NULL,
    evm_address text NOT NULL,
    expires_at timestamptz NOT NULL
);

-- The subnet's alpha price at every block. An epoch is priced at the average over its blocks.
CREATE TABLE IF NOT EXISTS block_prices (
    chain_id BIGINT NOT NULL,
    netuid INTEGER NOT NULL,
    block_number BIGINT NOT NULL,
    alpha_price_wei NUMERIC(78,0) NOT NULL,
    PRIMARY KEY (chain_id, netuid, block_number)
);
