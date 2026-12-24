-- Wrong passwords of the last day, to slow down guessing. The account is kept as
-- a hash: what people type there is not always an account's address.
CREATE TABLE IF NOT EXISTS sign_in_attempts (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    account TEXT NOT NULL,
    address TEXT NOT NULL,
    at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_sign_in_attempts_account ON sign_in_attempts (account, at);
CREATE INDEX IF NOT EXISTS idx_sign_in_attempts_address ON sign_in_attempts (address, at);
CREATE INDEX IF NOT EXISTS idx_sign_in_attempts_at ON sign_in_attempts (at);
