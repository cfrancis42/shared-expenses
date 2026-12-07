CREATE ROLE anon NOLOGIN;
CREATE ROLE authenticated NOLOGIN;
CREATE ROLE service_role NOLOGIN;
-- Model explicit grants in an older Supabase project.
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT EXECUTE ON FUNCTIONS TO anon, authenticated, service_role;
CREATE SCHEMA IF NOT EXISTS auth;
CREATE FUNCTION auth.uid() RETURNS uuid LANGUAGE sql STABLE AS $$
  SELECT coalesce(nullif(current_setting('request.jwt.claim.sub', true), ''),
                  nullif(current_setting('request.jwt.claims', true), '')::jsonb->>'sub')::uuid
$$;
GRANT USAGE ON SCHEMA auth TO authenticated;
CREATE TABLE public.profiles (id uuid PRIMARY KEY, full_name text NOT NULL, role text NOT NULL);
CREATE TABLE public.categories (id integer PRIMARY KEY, name text NOT NULL);
CREATE TABLE public.purchases (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    purchase_date date NOT NULL,
    description text NOT NULL DEFAULT 'Synthetic',
    category_id integer REFERENCES public.categories,
    amount numeric(12,2) NOT NULL CHECK (amount > 0),
    paid_by uuid NOT NULL REFERENCES public.profiles,
    entered_by uuid NOT NULL REFERENCES public.profiles,
    split_percentage numeric NOT NULL DEFAULT 50,
    receipt_path text
);
CREATE TABLE public.v2_profiles (id uuid PRIMARY KEY);
ALTER TABLE public.profiles ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.purchases ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.categories ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.v2_profiles ENABLE ROW LEVEL SECURITY;
GRANT SELECT ON public.profiles, public.purchases, public.categories TO authenticated;
GRANT INSERT, UPDATE, DELETE ON public.purchases TO authenticated;
CREATE POLICY visible_profiles ON public.profiles FOR SELECT TO authenticated USING (true);
CREATE POLICY purchase_read ON public.purchases FOR SELECT TO authenticated USING (EXISTS (
    SELECT FROM public.profiles WHERE id = auth.uid()
));
CREATE POLICY purchase_insert ON public.purchases FOR INSERT TO authenticated WITH CHECK (entered_by = auth.uid());
CREATE POLICY purchase_update ON public.purchases FOR UPDATE TO authenticated
    USING (entered_by = auth.uid() OR EXISTS (
        SELECT FROM public.profiles WHERE id = auth.uid() AND role = 'admin'
    ));
CREATE POLICY purchase_delete ON public.purchases FOR DELETE TO authenticated USING (EXISTS (
    SELECT FROM public.profiles WHERE id = auth.uid() AND role = 'admin'
));
INSERT INTO public.profiles VALUES
 ('00000000-0000-0000-0000-000000000001', 'Synthetic A', 'admin'),
 ('00000000-0000-0000-0000-000000000002', 'Synthetic B', 'member');
INSERT INTO public.v2_profiles VALUES ('00000000-0000-0000-0000-000000000003');
INSERT INTO public.purchases(id, purchase_date, amount, paid_by, entered_by, receipt_path) VALUES (
    '10000000-0000-0000-0000-000000000001', '2025-01-01', 100.00,
    '00000000-0000-0000-0000-000000000001', '00000000-0000-0000-0000-000000000001',
    'synthetic/receipt.png'
);
