CREATE TABLE metadata (
    key TEXT PRIMARY KEY NOT NULL,
    value BLOB NOT NULL
) STRICT;
CREATE TABLE events (
    sequence INTEGER PRIMARY KEY CHECK (sequence BETWEEN 1 AND 9007199254740991),
    kind TEXT NOT NULL,
    payload BLOB NOT NULL,
    previous_hash TEXT NOT NULL CHECK (length(previous_hash) = 64),
    event_hash TEXT NOT NULL CHECK (length(event_hash) = 64)
) STRICT;
CREATE INDEX events_by_kind ON events(kind, sequence);
CREATE TABLE participants (
    participant_id TEXT PRIMARY KEY NOT NULL,
    position INTEGER NOT NULL UNIQUE,
    active INTEGER NOT NULL CHECK (active IN (0, 1)),
    shown BLOB,
    first_visible_round INTEGER NOT NULL CHECK (first_visible_round >= 0),
    pending_reset INTEGER,
    activation_id TEXT
) STRICT;
CREATE TABLE resources (
    resource_id TEXT PRIMARY KEY NOT NULL,
    position INTEGER NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK (kind IN ('record', 'document', 'channel', 'factory')),
    name TEXT NOT NULL,
    namespace TEXT NOT NULL,
    owner TEXT,
    factory_id TEXT,
    version INTEGER NOT NULL CHECK (version BETWEEN 0 AND 9007199254740991),
    write_check TEXT NOT NULL CHECK (write_check IN ('version', 'none')),
    media_type TEXT,
    value BLOB,
    created_round INTEGER NOT NULL,
    closed TEXT,
    UNIQUE (kind, namespace, name)
) STRICT;
CREATE TABLE resource_versions (
    resource_id TEXT NOT NULL REFERENCES resources(resource_id),
    version INTEGER NOT NULL CHECK (version BETWEEN 0 AND 9007199254740991),
    value BLOB NOT NULL,
    sequence INTEGER NOT NULL REFERENCES events(sequence) DEFERRABLE INITIALLY DEFERRED,
    PRIMARY KEY (resource_id, version)
) STRICT;
CREATE INDEX resource_versions_by_event ON resource_versions(sequence);
CREATE TABLE channel_settings (
    channel_id TEXT PRIMARY KEY NOT NULL REFERENCES resources(resource_id),
    settings BLOB NOT NULL,
    -- Copies of two settings, so views and round starts read only the
    -- channels that take joins or that expire.
    join_mode TEXT NOT NULL CHECK (join_mode IN ('invite', 'open', 'request')),
    expires_round INTEGER
) STRICT;
CREATE INDEX channel_settings_joinable ON channel_settings(channel_id)
    WHERE join_mode <> 'invite';
CREATE INDEX channel_settings_expiring ON channel_settings(expires_round)
    WHERE expires_round IS NOT NULL;
CREATE TABLE access (
    row_id INTEGER PRIMARY KEY CHECK (row_id >= 1),
    holder TEXT NOT NULL,
    resource_id TEXT NOT NULL REFERENCES resources(resource_id),
    right TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'active', 'revoked')),
    grantor TEXT,
    parent_row INTEGER REFERENCES access(row_id),
    round INTEGER NOT NULL,
    cause TEXT NOT NULL,
    sequence INTEGER NOT NULL REFERENCES events(sequence) DEFERRABLE INITIALLY DEFERRED
) STRICT;
CREATE UNIQUE INDEX access_open ON access(holder, resource_id, right)
    WHERE status <> 'revoked';
CREATE INDEX access_by_resource ON access(resource_id, row_id)
    WHERE status <> 'revoked';
CREATE INDEX access_by_parent ON access(parent_row)
    WHERE status <> 'revoked';
CREATE INDEX access_by_holder ON access(holder, row_id)
    WHERE status <> 'revoked';
CREATE INDEX access_by_event ON access(sequence);
CREATE INDEX access_history ON access(holder, resource_id);
CREATE TABLE ceilings (
    resource_id TEXT NOT NULL REFERENCES resources(resource_id),
    right TEXT NOT NULL,
    -- A group reference or a participant ID, as the creation effect lists it.
    ref TEXT NOT NULL,
    PRIMARY KEY (resource_id, right, ref)
) STRICT;
CREATE TABLE messages (
    sequence INTEGER PRIMARY KEY REFERENCES events(sequence) DEFERRABLE INITIALLY DEFERRED,
    channel_id TEXT NOT NULL REFERENCES resources(resource_id),
    sender TEXT NOT NULL,
    body BLOB NOT NULL,
    round INTEGER NOT NULL
) STRICT;
CREATE INDEX messages_by_channel ON messages(channel_id, round);
CREATE TABLE inbox (
    participant_id TEXT NOT NULL,
    sequence INTEGER NOT NULL REFERENCES events(sequence) DEFERRABLE INITIALLY DEFERRED,
    slot INTEGER NOT NULL CHECK (slot >= 0),
    kind TEXT NOT NULL
        CHECK (kind IN ('result', 'message', 'notice', 'history_message')),
    round INTEGER NOT NULL,
    channel_id TEXT,
    ref INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'delivered', 'dropped')),
    -- The logged fields of a notice, so delivery reads no event payload.
    notice BLOB,
    CHECK ((kind = 'notice') = (notice IS NOT NULL)),
    PRIMARY KEY (participant_id, sequence, slot)
) STRICT;
CREATE INDEX inbox_pending ON inbox(participant_id, sequence, slot)
    WHERE status = 'pending';
CREATE INDEX inbox_by_event ON inbox(sequence);
CREATE TABLE actions (
    participant_id TEXT NOT NULL,
    action_id TEXT NOT NULL,
    request_digest TEXT NOT NULL CHECK (length(request_digest) = 64),
    round INTEGER NOT NULL CHECK (round BETWEEN 0 AND 9007199254740991),
    sequence INTEGER NOT NULL UNIQUE REFERENCES events(sequence) DEFERRABLE INITIALLY DEFERRED,
    result BLOB NOT NULL,
    PRIMARY KEY (participant_id, action_id)
) STRICT;
CREATE INDEX actions_by_round ON actions(round, participant_id);
CREATE TABLE views (
    view_id TEXT PRIMARY KEY NOT NULL,
    participant_id TEXT NOT NULL,
    round INTEGER NOT NULL CHECK (round BETWEEN 0 AND 9007199254740991),
    envelope BLOB NOT NULL,
    sequence INTEGER NOT NULL REFERENCES events(sequence) DEFERRABLE INITIALLY DEFERRED,
    UNIQUE (participant_id, round)
) STRICT;
CREATE INDEX views_by_event ON views(sequence);
CREATE TABLE decisions (
    participant_id TEXT NOT NULL,
    round INTEGER NOT NULL CHECK (round BETWEEN 0 AND 9007199254740991),
    view_id TEXT NOT NULL REFERENCES views(view_id),
    status TEXT NOT NULL
        CHECK (status IN ('started', 'completed', 'failed', 'unknown', 'interrupted')),
    sequence INTEGER NOT NULL REFERENCES events(sequence) DEFERRABLE INITIALLY DEFERRED,
    actions BLOB,
    -- A controlled participant's plan, logged before its writing request.
    plan BLOB,
    PRIMARY KEY (participant_id, round),
    CHECK ((status IN ('completed', 'failed', 'unknown')) = (actions IS NOT NULL))
) STRICT;
CREATE INDEX decisions_by_round ON decisions(round, status);
CREATE INDEX decisions_by_view ON decisions(view_id);
CREATE INDEX decisions_by_event ON decisions(sequence);
CREATE TABLE usage (
    key TEXT PRIMARY KEY NOT NULL,
    counters BLOB NOT NULL
) STRICT;
CREATE TABLE workers (
    activation_id TEXT PRIMARY KEY NOT NULL,
    worker TEXT NOT NULL,
    factory_id TEXT NOT NULL REFERENCES resources(resource_id),
    parent TEXT NOT NULL,
    parent_activation_id TEXT REFERENCES workers(activation_id),
    requested_round INTEGER NOT NULL,
    effective_round INTEGER NOT NULL,
    expires_round INTEGER NOT NULL,
    documents BLOB NOT NULL,
    activated INTEGER NOT NULL CHECK (activated IN (0, 1)),
    closed_reason TEXT,
    CHECK (parent <> worker)
) STRICT;
CREATE UNIQUE INDEX workers_open ON workers(worker) WHERE closed_reason IS NULL;
CREATE TABLE provider_accounts (
    participant_id TEXT PRIMARY KEY NOT NULL,
    configuration BLOB NOT NULL
) STRICT;
CREATE TABLE provider_dispatches (
    dispatch_id TEXT PRIMARY KEY NOT NULL,
    participant_id TEXT NOT NULL REFERENCES provider_accounts(participant_id),
    view_id TEXT NOT NULL,
    round INTEGER NOT NULL CHECK (round BETWEEN 0 AND 9007199254740991),
    step INTEGER NOT NULL CHECK (step BETWEEN 0 AND 64),
    attempt INTEGER NOT NULL CHECK (attempt BETWEEN 0 AND 64),
    state TEXT NOT NULL,
    record BLOB NOT NULL,
    unresolved INTEGER NOT NULL CHECK (unresolved IN (0, 1)),
    UNIQUE (participant_id, round, step, attempt)
) STRICT;
CREATE INDEX provider_dispatches_open ON provider_dispatches(state)
    WHERE state IN ('counting', 'counted', 'reserved', 'dispatched');
CREATE INDEX provider_dispatches_blocked ON provider_dispatches(state)
    WHERE state IN ('unknown', 'dispatched');
CREATE INDEX provider_dispatches_unresolved ON provider_dispatches(unresolved)
    WHERE unresolved = 1;
CREATE TABLE provider_blobs (
    digest TEXT PRIMARY KEY NOT NULL CHECK (length(digest) = 64),
    participant_id TEXT NOT NULL REFERENCES provider_accounts(participant_id),
    kind TEXT NOT NULL CHECK (kind IN ('request', 'response')),
    -- The accounting event that holds the body. The log is its only copy.
    sequence INTEGER NOT NULL CHECK (sequence >= 1)
) STRICT;
CREATE TABLE provider_parts (
    digest TEXT PRIMARY KEY NOT NULL CHECK (length(digest) = 64),
    -- The accounting event whose body adds the part.
    sequence INTEGER NOT NULL CHECK (sequence >= 1)
) STRICT;
CREATE TABLE provider_usage (
    participant_id TEXT PRIMARY KEY NOT NULL REFERENCES provider_accounts(participant_id),
    calls INTEGER NOT NULL CHECK (calls BETWEEN 0 AND 9007199254740991),
    counts INTEGER NOT NULL CHECK (counts BETWEEN 0 AND 9007199254740991),
    input_tokens INTEGER NOT NULL CHECK (input_tokens BETWEEN 0 AND 9007199254740991),
    output_tokens INTEGER NOT NULL CHECK (output_tokens BETWEEN 0 AND 9007199254740991),
    cost_nanodollars INTEGER NOT NULL
        CHECK (cost_nanodollars BETWEEN 0 AND 9007199254740991)
) STRICT;
CREATE TABLE provider_payer_usage (
    -- The totals of each shared payer, kept beside its members' totals, so
    -- a reservation reads one row whatever the number of members.
    payer_id TEXT PRIMARY KEY NOT NULL,
    calls INTEGER NOT NULL CHECK (calls BETWEEN 0 AND 9007199254740991),
    counts INTEGER NOT NULL CHECK (counts BETWEEN 0 AND 9007199254740991),
    input_tokens INTEGER NOT NULL CHECK (input_tokens BETWEEN 0 AND 9007199254740991),
    output_tokens INTEGER NOT NULL CHECK (output_tokens BETWEEN 0 AND 9007199254740991),
    cost_nanodollars INTEGER NOT NULL
        CHECK (cost_nanodollars BETWEEN 0 AND 9007199254740991)
) STRICT;
CREATE TABLE accounting_events (
    sequence INTEGER PRIMARY KEY CHECK (sequence BETWEEN 1 AND 9007199254740991),
    kind TEXT NOT NULL,
    payload BLOB NOT NULL,
    previous_hash TEXT NOT NULL CHECK (length(previous_hash) = 64),
    event_hash TEXT NOT NULL CHECK (length(event_hash) = 64)
) STRICT;
