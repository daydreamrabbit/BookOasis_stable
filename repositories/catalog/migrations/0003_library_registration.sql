-- Preserve the library administration scopes of the four existing media tabs.
-- The user creates all classifications and groups from an empty installation.
ALTER TABLE libraries
    DROP CONSTRAINT libraries_kind_code_media_type_fkey,
    DROP CONSTRAINT libraries_group_id_fkey,
    ADD COLUMN is_adult BOOLEAN NOT NULL DEFAULT FALSE CHECK (NOT is_adult OR media_type = 'book'),
    ADD COLUMN is_remote BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN scan_status TEXT NOT NULL DEFAULT 'ready',
    ADD CONSTRAINT libraries_name_per_media_tab UNIQUE (media_type, is_adult, name);

ALTER TABLE library_kinds
    DROP CONSTRAINT library_kinds_pkey,
    DROP CONSTRAINT library_kinds_media_type_name_key,
    DROP CONSTRAINT library_kinds_code_media_type_key,
    ADD COLUMN is_adult BOOLEAN NOT NULL DEFAULT FALSE CHECK (NOT is_adult OR media_type = 'book'),
    ADD PRIMARY KEY (code, media_type, is_adult),
    ADD UNIQUE (media_type, is_adult, name);

ALTER TABLE library_groups
    DROP CONSTRAINT library_groups_name_key,
    ADD COLUMN media_type MEDIA_FORMAT NOT NULL DEFAULT 'book',
    ADD COLUMN is_adult BOOLEAN NOT NULL DEFAULT FALSE CHECK (NOT is_adult OR media_type = 'book'),
    ADD UNIQUE (media_type, is_adult, name),
    ADD UNIQUE (id, media_type, is_adult);

ALTER TABLE libraries
    ADD CONSTRAINT libraries_kind_per_media_tab
        FOREIGN KEY (kind_code, media_type, is_adult) REFERENCES library_kinds (code, media_type, is_adult),
    ADD CONSTRAINT libraries_group_per_media_tab
        FOREIGN KEY (group_id, media_type, is_adult) REFERENCES library_groups (id, media_type, is_adult)
        ON DELETE SET NULL (group_id);

ALTER TABLE library_sources ADD COLUMN position INTEGER NOT NULL DEFAULT 0 CHECK (position >= 0);

CREATE INDEX ix_library_sources_enabled_order ON library_sources (library_id, position, id) WHERE enabled;
CREATE INDEX ix_libraries_by_group ON libraries (group_id, media_type, is_adult) WHERE group_id IS NOT NULL;
CREATE INDEX ix_libraries_by_kind ON libraries (kind_code, media_type, is_adult) WHERE kind_code IS NOT NULL;
