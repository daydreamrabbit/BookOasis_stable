-- Keep the separate media permissions used by the existing settings and session contracts.
ALTER TABLE users
    ADD COLUMN has_adult_access BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN has_audiobook_access BOOLEAN NOT NULL DEFAULT TRUE,
    ADD COLUMN has_video_access BOOLEAN NOT NULL DEFAULT TRUE;
