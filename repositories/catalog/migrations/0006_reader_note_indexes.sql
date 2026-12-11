CREATE INDEX ix_epub_bookmarks_reader_volume
    ON epub_bookmarks (user_id, item_id, chapter_idx, created_at, id);

CREATE INDEX ix_book_annotations_reader_volume
    ON book_annotations (user_id, item_id, chapter_idx, start_offset, id);
