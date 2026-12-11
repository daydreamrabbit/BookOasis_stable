-- Keep individual readers' feedback independent from imported book metadata.
-- A series digest is the existing rating identity within one library.
CREATE TABLE reader_series_ratings (
    library_id BIGINT NOT NULL REFERENCES libraries(id) ON DELETE CASCADE,
    series_digest TEXT NOT NULL CHECK (series_digest ~ '^[a-f0-9]{64}$'),
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    half_steps SMALLINT NOT NULL CHECK (half_steps BETWEEN 1 AND 10),
    PRIMARY KEY (library_id, series_digest, user_id)
);

CREATE TABLE reader_series_comments (
    library_id BIGINT NOT NULL REFERENCES libraries(id) ON DELETE CASCADE,
    series_digest TEXT NOT NULL CHECK (series_digest ~ '^[a-f0-9]{64}$'),
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    comment_text TEXT NOT NULL CHECK (char_length(btrim(comment_text)) BETWEEN 1 AND 2000),
    half_steps SMALLINT NOT NULL CHECK (half_steps BETWEEN 1 AND 10),
    PRIMARY KEY (library_id, series_digest, user_id)
);

CREATE INDEX ix_reader_series_ratings_by_user ON reader_series_ratings (user_id, library_id);
CREATE INDEX ix_reader_series_comments_by_user ON reader_series_comments (user_id);
