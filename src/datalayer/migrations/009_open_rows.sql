-- The page behind each row, for the columns that the list leaves empty.
ALTER TABLE datasets ADD COLUMN open_rows BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE datasets DROP CONSTRAINT datasets_limit_reached_check,
    ADD CHECK (limit_reached IN ('pages', 'rows', 'time', 'row_pages'));
ALTER TABLE dataset_pages DROP CONSTRAINT dataset_pages_found_by_check,
    ADD CHECK (found_by IN ('given', 'search', 'next_page', 'row'));
-- Where the row's own name leads, as long as the row has an empty column.
ALTER TABLE dataset_rows ADD COLUMN own_page TEXT;
