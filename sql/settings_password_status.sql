-- Authenticated users can check only whether their own account has a password.
CREATE OR REPLACE FUNCTION public.sogra_has_password()
RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = ''
AS $$
    SELECT EXISTS (
        SELECT 1
        FROM auth.users
        WHERE id = (SELECT auth.uid())
          AND COALESCE(encrypted_password, '') <> ''
    );
$$;

REVOKE ALL ON FUNCTION public.sogra_has_password() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sogra_has_password() TO authenticated;
