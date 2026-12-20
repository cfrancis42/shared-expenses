-- V1 shared household category management. Apply before the matching frontend.
-- Additive: no purchase rows, payment ledger, or V2 objects are modified.
BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE public.categories ADD COLUMN archived boolean NOT NULL DEFAULT false;
ALTER TABLE public.categories ADD CONSTRAINT categories_name_format CHECK (
    char_length(name) BETWEEN 1 AND 60
    AND name = btrim(regexp_replace(name, '[[:space:]]+', ' ', 'g'))
    AND name !~ '[[:cntrl:]]'
);
-- Reserve names even while archived so a duplicate cannot hide historical
-- references or create an ambiguous Restore operation. Existing duplicates
-- or invalid names abort the migration rather than modifying history.
CREATE UNIQUE INDEX categories_name_case_insensitive ON public.categories (lower(name));

-- The existing SELECT policy already requires V1 membership. Give both
-- authorized household members the same narrow write permissions.
ALTER TABLE public.categories ENABLE ROW LEVEL SECURITY;
REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON public.categories FROM PUBLIC, anon, authenticated;
GRANT INSERT (name), UPDATE (name, archived) ON public.categories TO authenticated;
CREATE POLICY "V1 members can add categories" ON public.categories
    FOR INSERT TO authenticated WITH CHECK ((SELECT public.is_app_member()) AND NOT archived);
CREATE POLICY "V1 members can manage categories" ON public.categories
    FOR UPDATE TO authenticated
    USING ((SELECT public.is_app_member()))
    WITH CHECK ((SELECT public.is_app_member()));

-- Cached clients may still display the old dropdown. Lock the selected
-- category row to serialize a new assignment with archiving. Retaining an
-- existing archived category while editing another field is allowed.
CREATE FUNCTION public.v13_require_active_category()
RETURNS trigger LANGUAGE plpgsql SECURITY INVOKER SET search_path = ''
AS $$
DECLARE
    is_archived boolean;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF NEW.category_id IS NOT DISTINCT FROM OLD.category_id THEN
            RETURN NEW;
        END IF;
    END IF;
    IF NEW.category_id IS NULL THEN
        RETURN NEW;
    END IF;
    SELECT c.archived INTO is_archived
    FROM public.categories AS c
    WHERE c.id = NEW.category_id
    FOR SHARE;
    IF NOT FOUND OR is_archived THEN
        RAISE EXCEPTION 'This category is archived or unavailable. Please select an active category.'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION public.v13_require_active_category() FROM PUBLIC, anon, authenticated, service_role;
CREATE TRIGGER v13_require_active_category
    BEFORE INSERT OR UPDATE OF category_id ON public.purchases
    FOR EACH ROW EXECUTE FUNCTION public.v13_require_active_category();

COMMIT;
