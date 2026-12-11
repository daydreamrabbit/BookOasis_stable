CREATE INDEX ix_catalog_trash_media_deleted ON catalog_items (media_type, deleted_at DESC, id DESC)
WHERE deleted_at IS NOT NULL;
