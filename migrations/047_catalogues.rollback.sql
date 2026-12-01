-- 047_catalogues.rollback.sql
-- Rollback for 047_catalogues.sql. Drops only what 047 added.

begin;

drop function if exists public.catalogue_duplicate_pairs(uuid, uuid);

drop policy if exists "catalogues_delete_own" on public.catalogues;
drop policy if exists "catalogues_update_own" on public.catalogues;
drop policy if exists "catalogues_insert_own" on public.catalogues;
drop policy if exists "catalogues_select_own" on public.catalogues;

alter table public.catalogue_import_profiles
  drop column if exists catalogue_id;

alter table public.catalogue_import_jobs
  drop column if exists catalogue_id;

alter table public.products
  drop column if exists catalogue_id;

drop index if exists public.products_wholesaler_catalogue_idx;
drop index if exists public.catalogues_wholesaler_name_uniq;

drop table if exists public.catalogues;

commit;
