-- Rollback for 048: the server falls back to per-row updates when the function is missing.
drop function if exists public.catalogue_import_apply_analysis(uuid, jsonb);
