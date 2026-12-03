-- 049_catalogue_import_pending_rows_index.sql
-- The commit fetches "the next 100 rows of this job not yet linked to a product, by id".
-- Without this index Postgres walked the primary key across EVERY import row of every job
-- (93,813 rows on 4 Dec 2026: 4.8 s idle), hit the 8 s statement timeout under load and
-- stopped an 8,394-row import at 7,336 products. With it: 14 ms.
-- Additive only: one partial index; no table, column, data or function change.
create index if not exists catalogue_import_rows_pending_idx
  on public.catalogue_import_rows (job_id, id)
  where product_id is null;
