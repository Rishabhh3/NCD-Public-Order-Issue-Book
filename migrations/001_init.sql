-- Client master. Category is set here, never taken from an application request.
CREATE TABLE clients (
    client_code text PRIMARY KEY,
    pan         text NOT NULL,
    category    text NOT NULL CHECK (category IN ('I', 'II', 'III', 'IV')),
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX clients_pan_idx ON clients (pan);

CREATE TABLE issues (
    id               uuid PRIMARY KEY,
    name             text NOT NULL,
    face_value_paise bigint NOT NULL CHECK (face_value_paise > 0),
    min_units        bigint NOT NULL CHECK (min_units >= 1),
    status           text NOT NULL CHECK (status IN ('open', 'closed')),
    -- Last sequence number handed out. Bumped under the issue row lock,
    -- so numbers follow commit order.
    next_seq         bigint NOT NULL DEFAULT 0,
    created_at       timestamptz NOT NULL DEFAULT now(),
    closed_at        timestamptz
);

-- One counter row per category. The CHECK is a last safety net:
-- the database itself refuses to go over quota or below zero.
CREATE TABLE issue_categories (
    issue_id            uuid NOT NULL REFERENCES issues (id),
    code                text NOT NULL CHECK (code IN ('I', 'II', 'III', 'IV')),
    quota_units         bigint NOT NULL CHECK (quota_units >= 0),
    accepted_units      bigint NOT NULL DEFAULT 0,
    per_pan_limit_paise bigint CHECK (per_pan_limit_paise > 0),
    PRIMARY KEY (issue_id, code),
    CHECK (accepted_units >= 0 AND accepted_units <= quota_units)
);

-- One counter row per series, same idea against the series cap.
CREATE TABLE issue_series (
    issue_id       uuid NOT NULL REFERENCES issues (id),
    code           text NOT NULL,
    tenor_months   integer NOT NULL CHECK (tenor_months > 0),
    coupon_bps     integer NOT NULL CHECK (coupon_bps >= 0),
    frequency      text NOT NULL,
    cap_units      bigint NOT NULL CHECK (cap_units >= 0),
    accepted_units bigint NOT NULL DEFAULT 0,
    PRIMARY KEY (issue_id, code),
    CHECK (accepted_units >= 0 AND accepted_units <= cap_units)
);

-- Open amount per PAN per issue (only for categories with a per-PAN limit).
-- Keyed by PAN, not client code, so two accounts of one person share it.
CREATE TABLE pan_exposure (
    issue_id          uuid NOT NULL REFERENCES issues (id),
    pan               text NOT NULL,
    open_amount_paise bigint NOT NULL CHECK (open_amount_paise >= 0),
    PRIMARY KEY (issue_id, pan)
);

CREATE TABLE applications (
    id                uuid PRIMARY KEY,
    issue_id          uuid NOT NULL REFERENCES issues (id),
    client_code       text NOT NULL REFERENCES clients (client_code),
    pan               text NOT NULL,
    category          text NOT NULL,
    total_units       bigint NOT NULL CHECK (total_units > 0),
    amount_paise      bigint NOT NULL CHECK (amount_paise > 0),
    -- How much this application added to pan_exposure (0 if no PAN limit).
    pan_counted_paise bigint NOT NULL DEFAULT 0,
    sequence_no       bigint NOT NULL,
    status            text NOT NULL CHECK (status IN ('accepted', 'withdrawn')),
    idempotency_key   text NOT NULL,
    created_at        timestamptz NOT NULL DEFAULT clock_timestamp(),
    withdrawn_at      timestamptz,
    UNIQUE (issue_id, sequence_no)
);
CREATE INDEX applications_issue_cat_idx ON applications (issue_id, category, status);

CREATE TABLE application_lines (
    application_id uuid NOT NULL REFERENCES applications (id),
    series_code    text NOT NULL,
    units          bigint NOT NULL CHECK (units > 0),
    PRIMARY KEY (application_id, series_code)
);

-- Idempotency: one row per (client code, key). Written inside the same
-- transaction as the application it points to.
CREATE TABLE idempotency_keys (
    client_code    text NOT NULL,
    idem_key       text NOT NULL,
    request_hash   text NOT NULL,
    issue_id       uuid NOT NULL,
    application_id uuid NOT NULL,
    created_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (client_code, idem_key)
);
