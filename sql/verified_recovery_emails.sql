BEGIN;

CREATE TABLE public.verified_recovery_emails (
    user_id uuid PRIMARY KEY REFERENCES auth.users(id) ON DELETE CASCADE,
    email text NOT NULL UNIQUE CHECK (length(email) BETWEEN 3 AND 254),
    verified_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE public.verified_recovery_emails ENABLE ROW LEVEL SECURITY;
-- No client policies: only the server service role may access this table.
REVOKE ALL ON public.verified_recovery_emails FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.verified_recovery_emails TO service_role;
COMMENT ON TABLE public.verified_recovery_emails IS
    'Trusted recovery email confirmations. Server-only; no client policies.';

COMMIT;
