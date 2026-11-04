-- Apply only to databases initialized from the original schema without these
-- columns. New installations already include both columns in schema.sql.
ALTER TABLE journal ADD COLUMN last_error TEXT;
ALTER TABLE journal ADD COLUMN last_http_status INTEGER;
