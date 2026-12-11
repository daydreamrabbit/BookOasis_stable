ALTER TABLE daily_item_activity
    ADD COLUMN reading_seconds BIGINT NOT NULL DEFAULT 0 CHECK (reading_seconds >= 0),
    ADD CONSTRAINT activity_reading_seconds_for_books CHECK (media_type = 'book' OR reading_seconds = 0);
