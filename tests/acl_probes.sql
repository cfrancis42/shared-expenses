BEGIN;
CREATE TABLE public.fixture_postgres_default();
CREATE SEQUENCE public.fixture_postgres_sequence;
CREATE FUNCTION public.fixture_postgres_function() RETURNS void LANGUAGE sql AS 'SELECT';

SET LOCAL ROLE supabase_admin;
CREATE TABLE public.fixture_admin_default();
CREATE SEQUENCE public.fixture_admin_sequence;
CREATE FUNCTION public.fixture_admin_function() RETURNS void LANGUAGE sql AS 'SELECT';
RESET ROLE;

WITH clients AS (
    SELECT unnest(ARRAY['anon','authenticated','service_role']) AS client
), tables AS (
    SELECT unnest(ARRAY['public.profiles','public.categories','public.purchases',
        'public.v2_profiles','public.v2_groups','public.v2_group_members']) AS relation
), private_tables AS (
    SELECT c.oid
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'v11_payments' AND c.relkind IN ('r','S')
)
SELECT jsonb_build_object(
    'six_table_rls', (
        SELECT bool_and(c.relrowsecurity) FROM tables t JOIN pg_class c ON c.oid = t.relation::regclass
    ),
    'anon_no_select', (SELECT NOT bool_or(has_table_privilege('anon', relation, 'SELECT')) FROM tables),
    'authenticated_select_no_truncate', (
        SELECT bool_and(has_table_privilege('authenticated', relation, 'SELECT')
                        AND NOT has_table_privilege('authenticated', relation, 'TRUNCATE')) FROM tables
    ),
    'bypass_role_flags', (SELECT count(*) = 4 AND bool_and(
            rolbypassrls = (rolname IN ('postgres', 'service_role')))
        FROM pg_roles WHERE rolname IN ('anon','authenticated','postgres','service_role')
    ),
    'role_graph', (SELECT bool_and(pg_has_role('authenticator', client, 'MEMBER')
                              AND NOT pg_has_role('authenticator', client, 'USAGE')) FROM clients),
    'postgres_public_defaults', (
        SELECT bool_and(NOT has_table_privilege(client, 'public.fixture_postgres_default', 'SELECT')
            AND NOT has_table_privilege(client, 'public.fixture_postgres_default', 'INSERT,UPDATE,DELETE')
            AND has_table_privilege(client, 'public.fixture_postgres_default', 'TRUNCATE')
            AND has_table_privilege(client, 'public.fixture_postgres_default', 'REFERENCES')
            AND has_table_privilege(client, 'public.fixture_postgres_default', 'TRIGGER')
            AND has_table_privilege(client, 'public.fixture_postgres_default', 'MAINTAIN')
            AND NOT has_function_privilege(client, 'public.fixture_postgres_function()', 'EXECUTE')
            AND NOT has_sequence_privilege(client, 'public.fixture_postgres_sequence', 'USAGE,SELECT,UPDATE'))
        FROM clients
    ),
    'supabase_admin_public_defaults', (
        SELECT bool_and(has_table_privilege(client, 'public.fixture_admin_default', 'SELECT')
            AND has_function_privilege(client, 'public.fixture_admin_function()', 'EXECUTE')
            AND has_sequence_privilege(client, 'public.fixture_admin_sequence', 'USAGE'))
        FROM clients
    ),
    'public_create_rls_event', (SELECT bool_and(relrowsecurity) FROM pg_class
        WHERE oid IN ('public.fixture_admin_default'::regclass, 'public.fixture_postgres_default'::regclass)
    ),
    'effective_private_access', (
        SELECT count(*) >= 3 AND bool_and(
            CASE c.relkind WHEN 'S' THEN
                NOT has_sequence_privilege(r.client, c.oid, 'USAGE,SELECT,UPDATE')
            ELSE
                NOT has_table_privilege(r.client, c.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE')
            END)
        FROM clients r CROSS JOIN private_tables p JOIN pg_class c ON c.oid = p.oid
    ),
    'private_rpc_acls', (
        SELECT has_schema_privilege('authenticated', 'v11_payments', 'USAGE')
            AND NOT has_schema_privilege('anon', 'v11_payments', 'USAGE')
            AND NOT has_schema_privilege('service_role', 'v11_payments', 'USAGE')
            AND has_function_privilege('authenticated', 'public.v11_balance()', 'EXECUTE')
            AND NOT has_function_privilege('anon', 'public.v11_balance()', 'EXECUTE')
            AND NOT has_function_privilege('service_role', 'public.v11_balance()', 'EXECUTE')
            AND has_function_privilege('authenticated', 'public.v11_resolve_request(uuid,boolean)', 'EXECUTE')
            AND NOT has_function_privilege('anon', 'public.v11_resolve_request(uuid,boolean)', 'EXECUTE')
            AND NOT has_function_privilege('service_role', 'public.v11_resolve_request(uuid,boolean)', 'EXECUTE')
            AND NOT has_function_privilege('authenticated', 'v11_payments.activate(uuid,uuid,numeric)', 'EXECUTE')
            AND NOT has_function_privilege('authenticated', 'v11_payments.purchase_write()', 'EXECUTE')
    )
);
ROLLBACK;
