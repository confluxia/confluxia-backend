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
