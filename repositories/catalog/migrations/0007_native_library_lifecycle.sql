-- Preserve omitted and archived catalog records without reserving archived library names.
ALTER TABLE catalog_items
    ADD COLUMN scan_missing BOOLEAN NOT NULL DEFAULT FALSE,
    ADD CONSTRAINT catalog_missing_has_deleted_at CHECK (NOT scan_missing OR deleted_at IS NOT NULL);

ALTER TABLE libraries DROP CONSTRAINT libraries_name_per_media_section;
CREATE UNIQUE INDEX libraries_name_per_media_section
    ON libraries (media_type, is_adult, section_id, name) NULLS NOT DISTINCT
    WHERE status <> 'disabled';
