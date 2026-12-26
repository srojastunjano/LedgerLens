-- One row per reporting owner and reported transaction or holding row of an ownership filing
-- (Form 4). Owners of the same filing share the row's block, so the same shares appear once
-- per owner: count each block once when summing.
-- entity_id is the watched company the document was found under, which is not always the
-- issuer: it may be the reporting owner of another company's shares.
CREATE TABLE insider_trades (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    entity_id bigint NOT NULL REFERENCES entities (id),
    block_id bigint NOT NULL REFERENCES blocks (id) ON DELETE CASCADE,
    issuer_cik text NOT NULL CHECK (issuer_cik ~ '^[0-9]{10}$'),
    issuer_name text NOT NULL,
    insider_name text NOT NULL,
    insider_cik text NOT NULL CHECK (insider_cik ~ '^[0-9]{10}$'),
    relationship text,
    security text,
    is_derivative boolean NOT NULL,
    is_holding boolean NOT NULL,  -- the row reports a position, not a transaction
    trade_date date,
    code text CHECK (code ~ '^[A-Z]$'),  -- SEC transaction code
    acquired_disposed text CHECK (acquired_disposed IN ('A', 'D')),
    shares numeric CHECK (shares >= 0),
    price numeric CHECK (price >= 0),  -- NULL: the filing gives none, which is not 0
    shares_after numeric,
    ownership text CHECK (ownership IN ('D', 'I')),
    ownership_nature text,
    exercise_price numeric CHECK (exercise_price >= 0),
    expiration_date date,
    underlying_security text,
    underlying_shares numeric CHECK (underlying_shares >= 0),
    -- The filing's Rule 10b5-1 box, for the whole filing, not this row. NULL: no such box.
    plan_10b5_1 boolean,
    UNIQUE (block_id, insider_cik),
    CHECK (NOT is_holding OR (trade_date IS NULL AND code IS NULL AND acquired_disposed IS NULL
        AND shares IS NULL AND price IS NULL)),
    CHECK (is_derivative OR (exercise_price IS NULL AND expiration_date IS NULL
        AND underlying_security IS NULL AND underlying_shares IS NULL))
);
CREATE INDEX ON insider_trades (entity_id, trade_date);
