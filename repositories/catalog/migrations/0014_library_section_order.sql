ALTER TABLE library_sections ADD COLUMN sort_order BIGINT CHECK (sort_order > 0);
