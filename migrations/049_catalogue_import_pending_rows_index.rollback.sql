-- Rollback for 049: imports keep working, only slower on large tables.
drop index if exists public.catalogue_import_rows_pending_idx;
