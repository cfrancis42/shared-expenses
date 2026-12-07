-- Disposable fixture derived from the Step 11B metadata summary.
-- The exact hosted role graph, policies and event trigger body are unavailable.
CREATE ROLE authenticator NOINHERIT LOGIN;
CREATE ROLE supabase_admin NOLOGIN;
ALTER ROLE service_role BYPASSRLS;
GRANT anon, authenticated, service_role TO authenticator;

-- Dxtm means TRUNCATE, REFERENCES, TRIGGER and MAINTAIN in PostgreSQL 17.
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public
    GRANT TRUNCATE, REFERENCES, TRIGGER, MAINTAIN ON TABLES TO anon, authenticated, service_role;
ALTER DEFAULT PRIVILEGES FOR ROLE postgres REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public
    REVOKE EXECUTE ON FUNCTIONS FROM anon, authenticated, service_role;
ALTER DEFAULT PRIVILEGES FOR ROLE supabase_admin IN SCHEMA public
    GRANT ALL ON TABLES TO anon, authenticated, service_role;
ALTER DEFAULT PRIVILEGES FOR ROLE supabase_admin IN SCHEMA public
    GRANT ALL ON SEQUENCES TO anon, authenticated, service_role;
ALTER DEFAULT PRIVILEGES FOR ROLE supabase_admin IN SCHEMA public
    GRANT EXECUTE ON FUNCTIONS TO anon, authenticated, service_role;
GRANT USAGE, CREATE ON SCHEMA public TO supabase_admin;

CREATE FUNCTION auth.fixture_v1_member() RETURNS boolean LANGUAGE sql STABLE
SECURITY DEFINER SET search_path = '' AS $$
    SELECT EXISTS (SELECT 1 FROM public.profiles WHERE id = auth.uid())
$$;
REVOKE ALL ON FUNCTION auth.fixture_v1_member() FROM PUBLIC, anon;
GRANT EXECUTE ON FUNCTION auth.fixture_v1_member() TO authenticated;
ALTER POLICY visible_profiles ON public.profiles USING (auth.fixture_v1_member());
CREATE POLICY category_member_read ON public.categories FOR SELECT TO authenticated
    USING (auth.fixture_v1_member());

-- Model automatic RLS for publicly created tables; this is a fixture
-- implementation and does not establish what the hosted trigger executes.
CREATE FUNCTION auth.fixture_enable_public_rls() RETURNS event_trigger LANGUAGE plpgsql
SET search_path = '' AS $$
DECLARE created record;
BEGIN
    FOR created IN SELECT * FROM pg_event_trigger_ddl_commands() LOOP
        IF created.schema_name = 'public' AND created.object_type = 'table' THEN
            EXECUTE 'ALTER TABLE ' || created.object_identity || ' ENABLE ROW LEVEL SECURITY';
        END IF;
    END LOOP;
END
$$;
CREATE EVENT TRIGGER fixture_enable_public_rls
    ON ddl_command_end WHEN TAG IN ('CREATE TABLE', 'CREATE TABLE AS', 'SELECT INTO')
    EXECUTE FUNCTION auth.fixture_enable_public_rls();

DROP TABLE public.v2_profiles;
