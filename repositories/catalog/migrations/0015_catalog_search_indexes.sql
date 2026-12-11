CREATE INDEX ix_catalog_standalone_library_active ON catalog_items (library_id, id)
    WHERE deleted_at IS NULL AND series_id IS NULL;

CREATE INDEX ix_book_details_publisher_hash ON book_details USING hash (publisher)
    WHERE publisher IS NOT NULL;
