-- 048_catalogue_import_bulk_analysis.sql
-- Analyze used to write one catalogue_import_rows row per HTTP call (thousands of calls for a big file).
-- This function applies a whole batch of analysis results in one statement.
-- Additive: one new function; no table, column or existing function changes.
-- Only the server (service role) may call it: it takes a job id and trusts the caller to have checked ownership.

begin;

create or replace function public.catalogue_import_apply_analysis(p_job_id uuid, p_rows jsonb)
returns integer
language plpgsql
security invoker
set search_path = public
as $$
declare
  n integer;
begin
  update public.catalogue_import_rows r
     set normalized   = x.normalized,
         product_code = x.product_code,
         action       = x.action,
         changes      = x.changes,
         messages     = coalesce(x.messages, '[]'::jsonb),
         photo_refs   = coalesce(array(select jsonb_array_elements_text(x.photo_refs)), '{}'::text[])
    from jsonb_to_recordset(p_rows) as x(
           sheet text, row_number int, normalized jsonb, product_code text,
           action text, changes jsonb, messages jsonb, photo_refs jsonb)
   where r.job_id = p_job_id
     and r.sheet is not distinct from x.sheet
     and r.row_number = x.row_number;
  get diagnostics n = row_count;
  return n;
end;
$$;

revoke all on function public.catalogue_import_apply_analysis(uuid, jsonb) from public, anon, authenticated;
grant execute on function public.catalogue_import_apply_analysis(uuid, jsonb) to service_role;

commit;
