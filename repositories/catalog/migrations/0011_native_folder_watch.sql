CREATE TABLE library_folder_watches (
    library_id BIGINT PRIMARY KEY REFERENCES libraries(id) ON DELETE CASCADE,
    config JSONB NOT NULL CHECK (jsonb_typeof(config) = 'object')
);

CREATE TABLE library_folder_watch_sources (
    source_id BIGINT PRIMARY KEY,
    library_id BIGINT NOT NULL REFERENCES library_folder_watches(library_id) ON DELETE CASCADE,
    source_revision BIGINT NOT NULL,
    next_check_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    claim_token UUID,
    state JSONB NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(state) = 'object'),
    baseline JSONB,
    active_listing JSONB,
    FOREIGN KEY (source_id, library_id) REFERENCES library_sources(id, library_id) ON DELETE CASCADE
);

CREATE INDEX ix_library_folder_watch_due ON library_folder_watch_sources (next_check_at, source_id);
