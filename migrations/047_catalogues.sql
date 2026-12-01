-- 047_catalogues.sql
-- Multiple catalogues: allow each wholesaler to organize products into named catalogues
-- in addition to the implicit "Main catalogue" (products with catalogue_id IS NULL).
--
-- Additive only: one new table (public.catalogues) with RLS, nullable catalogue_id columns
-- on products, catalogue_import_jobs, and catalogue_import_profiles, plus a duplicate-pair
-- helper function. Every foreign key specifies ON DELETE.

begin;

create table public.catalogues (
  id uuid primary key default gen_random_uuid(),
  wholesaler_id uuid not null references auth.users(id) on delete cascade,
  name text not null,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  constraint catalogues_name_check check (
    char_length(btrim(name)) between 1 and 40
    and lower(btrim(name)) <> 'main catalogue'
  )
);

create unique index catalogues_wholesaler_name_uniq
  on public.catalogues (wholesaler_id, lower(btrim(name)));

alter table public.catalogues enable row level security;

create policy "catalogues_select_own"
  on public.catalogues
  for select
  to authenticated
  using (auth.uid() = wholesaler_id);

create policy "catalogues_insert_own"
  on public.catalogues
  for insert
  to authenticated
  with check (auth.uid() = wholesaler_id);

create policy "catalogues_update_own"
  on public.catalogues
  for update
  to authenticated
  using (auth.uid() = wholesaler_id)
  with check (auth.uid() = wholesaler_id);

create policy "catalogues_delete_own"
  on public.catalogues
  for delete
  to authenticated
  using (auth.uid() = wholesaler_id);

alter table public.products
  add column if not exists catalogue_id uuid references public.catalogues(id) on delete set null;

create index if not exists products_wholesaler_catalogue_idx
  on public.products (wholesaler_id, catalogue_id);

alter table public.catalogue_import_jobs
  add column if not exists catalogue_id uuid references public.catalogues(id) on delete set null;

alter table public.catalogue_import_profiles
  add column if not exists catalogue_id uuid references public.catalogues(id) on delete set null;

create or replace function public.catalogue_duplicate_pairs(p_a uuid, p_b uuid)
returns table (
  a_id uuid,
  b_id uuid,
  title text,
  jewellery_type text,
  gross_weight numeric,
  a_image text,
  b_image text,
  a_code text,
  b_code text
)
language sql
stable
security invoker
set search_path = public
as $$
  with best_per_a as (
    select distinct on (a.id)
      a.id as a_id,
      b.id as b_id,
      a.title,
      a.jewellery_type,
      a.gross_weight,
      coalesce(a.processed_image_url, a.raw_image_url, a.image_url) as a_image,
      coalesce(b.processed_image_url, b.raw_image_url, b.image_url) as b_image,
      a.product_code as a_code,
      b.product_code as b_code,
      abs(a.gross_weight - b.gross_weight) as weight_diff
    from public.products a
    join public.products b
      on b.wholesaler_id = auth.uid()
     and b.catalogue_id is not distinct from p_b
     and lower(btrim(b.jewellery_type)) = lower(btrim(a.jewellery_type))
     and lower(btrim(b.title)) = lower(btrim(a.title))
     and b.gross_weight is not null
     and abs(a.gross_weight - b.gross_weight) <= 0.05
    where p_a is distinct from p_b
      and a.wholesaler_id = auth.uid()
      and a.catalogue_id is not distinct from p_a
      and a.gross_weight is not null
    order by a.id, abs(a.gross_weight - b.gross_weight), b.id
  )
  select distinct on (b_id)
    a_id,
    b_id,
    title,
    jewellery_type,
    gross_weight,
    a_image,
    b_image,
    a_code,
    b_code
  from best_per_a
  order by b_id, weight_diff, a_id;
$$;

grant execute on function public.catalogue_duplicate_pairs(uuid, uuid) to authenticated;

commit;
