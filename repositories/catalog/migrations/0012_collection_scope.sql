ALTER TABLE collections
    ADD COLUMN collection_kind TEXT NOT NULL DEFAULT 'general'
        CHECK (collection_kind IN ('general', 'adult', 'audiobook', 'video'));

CREATE INDEX ix_collections_owner_kind ON collections (owner_user_id, collection_kind, updated_at DESC);
CREATE UNIQUE INDEX ux_collection_catalog_item ON collection_items (collection_id, item_id) WHERE item_id IS NOT NULL;
CREATE UNIQUE INDEX ux_collection_catalog_series ON collection_items (collection_id, series_id) WHERE series_id IS NOT NULL;
