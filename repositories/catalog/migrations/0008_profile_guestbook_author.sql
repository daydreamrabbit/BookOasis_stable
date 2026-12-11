CREATE INDEX ix_profile_guestbook_author_time ON profile_posts (author_user_id, created_at DESC)
    WHERE kind = 'guestbook';
