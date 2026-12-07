-- Synthetic V2 namespace for the V1/V2 boundary integration test.
-- This approximation intentionally does not reproduce the private V2 source.
BEGIN;

CREATE TABLE public.v2_profiles (
    id uuid PRIMARY KEY REFERENCES auth.users,
    display_name text NOT NULL CHECK (btrim(display_name) <> ''),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE public.v2_groups (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name text NOT NULL CHECK (btrim(name) <> ''),
    created_by uuid NOT NULL REFERENCES public.v2_profiles,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE public.v2_group_members (
    group_id uuid REFERENCES public.v2_groups ON DELETE CASCADE,
    user_id uuid REFERENCES public.v2_profiles,
    role text NOT NULL CHECK (role IN ('admin', 'member')),
    joined_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (group_id, user_id)
);
CREATE INDEX ON public.v2_group_members(user_id);

CREATE FUNCTION public.v2_is_group_member(p_group_id uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = '' AS $$
    SELECT count(*) > 0 FROM public.v2_group_members
    WHERE (user_id, group_id) = (auth.uid(), p_group_id)
$$;

CREATE FUNCTION public.v2_is_group_admin(p_group_id uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = '' AS $$
    SELECT count(*) > 0 FROM public.v2_group_members
    WHERE (user_id, group_id, role) = (auth.uid(), p_group_id, 'admin')
$$;

CREATE FUNCTION public.v2_shares_group(p_user_id uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = '' AS $$
    SELECT count(*) > 0 FROM public.v2_group_members
    WHERE user_id = p_user_id AND public.v2_is_group_member(group_id)
$$;

CREATE FUNCTION public.v2_create_group(p_name text) RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
DECLARE new_id uuid := gen_random_uuid();
DECLARE actor uuid := auth.uid();
BEGIN
    IF coalesce(length(btrim(p_name)), 0) NOT BETWEEN 1 AND 100
       OR NOT EXISTS (SELECT FROM public.v2_profiles WHERE id = actor) THEN
        RAISE EXCEPTION 'Valid group name and V2 profile required';
    END IF;
    INSERT INTO public.v2_groups(id, name, created_by) VALUES (new_id, btrim(p_name), actor);
    INSERT INTO public.v2_group_members(group_id, user_id, role) VALUES (new_id, actor, 'admin');
    RETURN new_id;
END
$$;

CREATE POLICY fixture_v2_profile_self ON public.v2_profiles FOR SELECT
    TO authenticated USING (id = auth.uid());
CREATE POLICY fixture_v2_profile_peer ON public.v2_profiles FOR SELECT
    TO authenticated USING (public.v2_shares_group(id));
CREATE POLICY fixture_v2_profile_update ON public.v2_profiles FOR UPDATE
    TO authenticated USING (id = auth.uid()) WITH CHECK (id = auth.uid());
CREATE POLICY fixture_v2_group_read ON public.v2_groups FOR SELECT
    TO authenticated USING (public.v2_is_group_member(id));
CREATE POLICY fixture_v2_group_update ON public.v2_groups FOR UPDATE
    TO authenticated USING (public.v2_is_group_admin(id)) WITH CHECK (public.v2_is_group_admin(id));
CREATE POLICY fixture_v2_membership_read ON public.v2_group_members FOR SELECT
    TO authenticated USING (public.v2_is_group_member(group_id));

REVOKE ALL ON public.v2_profiles, public.v2_groups, public.v2_group_members
    FROM PUBLIC, anon, authenticated;
GRANT SELECT ON public.v2_profiles, public.v2_groups, public.v2_group_members TO authenticated;
GRANT UPDATE (display_name) ON public.v2_profiles TO authenticated;
GRANT UPDATE (name) ON public.v2_groups TO authenticated;
REVOKE ALL ON FUNCTION public.v2_is_group_member(uuid), public.v2_is_group_admin(uuid),
    public.v2_shares_group(uuid), public.v2_create_group(text) FROM PUBLIC, anon, service_role;
GRANT EXECUTE ON FUNCTION public.v2_is_group_member(uuid), public.v2_is_group_admin(uuid),
    public.v2_shares_group(uuid), public.v2_create_group(text) TO authenticated;

COMMIT;
