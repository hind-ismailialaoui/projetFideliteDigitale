# SOGRA

Flask pages for a digital loyalty card, with phone-only SMS authentication.

## Local setup

1. Install dependencies: `python3 -m pip install -r requirements.txt`.
2. Create `.env` using the variables in `.env.example`.
3. Set `SUPABASE_URL`, `SUPABASE_PUBLISHABLE_KEY` and a random, stable
   `FLASK_SECRET_KEY` (generate one with `python3 -c "import secrets; print(secrets.token_hex(32))"`).
4. Enable phone authentication and configure an SMS provider in Supabase.
5. Run `python3 app.py` and open `http://127.0.0.1:5000/login`.

Set `SESSION_COOKIE_SECURE=true` when serving over HTTPS. The random fallback
Flask secret is for local development and changes when the process restarts.

## Authentication

- `/register`: international phone number and city required, recovery email optional.
- `/login`: sends an SMS OTP only for an existing account. Unknown numbers show a
  Register link; the next registration form retains the number and country in the
  signed session, not in the URL. Provider failures remain generic. Since this
  reveals account existence, attempts are limited to five per number and twenty
  per source IP in ten minutes, across browser sessions, using hashed identifiers.
- `/verify-code`: verifies the SMS code, then asks users without a display name
  to choose one at `/choose-name`. Other users go straight to `/home`.
- `/choose-name`: saves a name (1 to 40 characters) in the authenticated user's
  Supabase `user_metadata.display_name`, then redirects to Home. Home enforces
  this step and greets the user by name. Names do not need to be unique.
- `/logout`: removes the local session. Expired Supabase access tokens require login again.
- `/account`: edits display name, official city and optional recovery email, with
  Save at the bottom. The phone is read-only: changing it requires SMS verification.
  Settings on Home links to Account above Logout. Saving a changed, nonempty email
  automatically sends its code and opens verification. Verification returns to
  Account with a green check beside the email; editing the address hides the check.
  Saving an unchanged email does not send another code; an unverified saved email
  still has a Verify recovery email button.
- Country calling codes are selected separately, with France selected by default.
  National numbers are validated with libphonenumber and normalized to E.164.
- A number already registered is authenticated by SMS on the existing account;
  it does not create a duplicate user. Confirmed existing users retain their metadata.
- Cities are selected by name or postal code from the official French communes API.
  The server stores the official name and INSEE code (`city_code`) for consistent
  statistics. The directory is cached in memory until the Flask process restarts.
  City selection requires JavaScript and access to `https://geo.api.gouv.fr`.
- City and optional recovery email are stored in Supabase user metadata at signup.
  Metadata must never be used for authorization decisions.
- Recovery email is not passed as the Supabase login email and is not used for marketing.
- Requests validate a CSRF token; Supabase errors do not expose account details.

## Account recovery

### Recovery email verification

Set `SENDGRID_API_KEY` and `EMAIL_FROM` (an approved SendGrid sender) in `.env`.
In Account, Save automatically sends a six-digit SendGrid code when the recovery
email changes; `/account/email-verification` accepts it. Failed delivery keeps the
user on verification with a retry button and a saved-profile notice. Codes expire in
10 minutes, allow five attempts, and cannot be reused. Sending is limited to one
email per minute and five per hour per authenticated user. Provider acceptance
does not guarantee inbox delivery; check spam and SendGrid activity if needed.

Email verification is NOT stored as a trusted flag in editable Supabase metadata.
The trusted association is stored in `public.verified_recovery_emails` in Supabase:
`user_id`, `email`, `verified_at`. RLS is enabled and all privileges are revoked
from `anon`, `authenticated` and `PUBLIC`. Only the Flask server's secret key can
read/write it through the API. You can inspect it in Supabase Table Editor.
The setup SQL is in `sql/verified_recovery_emails.sql` (already applied to sogra-mvp).
`SUPABASE_SECRET_KEY` is required for email confirmation as well as recovery.
There is no fallback to a local proof if Supabase is unavailable.

For existing local confirmations, run `python3 migrate_verified_emails.py` once.
The command checks the current account email, preserves its verification date,
checks the remote copy, then removes only successfully transferred local proof.
It does not send email or SMS, and safely skips changed or conflicting emails.

Hashed pending codes, recovery challenges, rate limits and session revocation state
still use the private local SQLite database `instance/email_verification.sqlite3`.
Set `EMAIL_VERIFICATION_DB` to change its location. Keep it on persistent private
storage and back it up; multiple app instances need shared suitable storage before
deployment. Losing this file no longer loses the confirmed email association.
`.gitignore` excludes the default directory. A stable `FLASK_SECRET_KEY` is needed
for pending codes.
Changing or removing the email invalidates its confirmation. The verification
is always checked against the current email in Supabase; it does not enable email login.

### Recovering a lost phone number

Add these server-only credentials to `.env` (see `.env.example`):

- `SUPABASE_SECRET_KEY`: the project's secret API key (or legacy service-role key).
  This is NOT the public/publishable key. Never expose it in HTML or JavaScript.
- `TWILIO_ACCOUNT_SID`: your Twilio account SID (`AC...`).
- `TWILIO_AUTH_TOKEN`: that account's Auth Token, not a SendGrid API key.
- `TWILIO_VERIFY_SERVICE_SID`: your Twilio Verify service SID (`VA...`).

These can use the same Twilio account and Verify service configured in Supabase.
No extra provider or package is required. Restart Flask after configuring them.
If any required credential is missing, recovery stays unavailable.

1. `/account-recovery` asks for the previously confirmed recovery email.
2. `/account-recovery/email-code` verifies a new six-digit email code.
3. `/account-recovery/phone` asks for the new number with a separate country selector.
4. `/account-recovery/sms-code` verifies that number directly with Twilio Verify.
5. Only after both proofs, the server updates the original Supabase user by ID,
   confirming the new phone and keeping their name, city and other account data.
   An already-owned number is rejected; accounts are never merged or created here.
6. The user returns to login with their new number. No automatic login is created.

The public email response does not disclose whether an account exists. Unconfirmed
or unknown emails receive no code. Challenges are private, hashed, single-use and
expire after ten minutes per email/phone stage. Each code allows five attempts.
Email requests are limited per email and source IP; SMS requests allow at most
three sends per challenge with a one-minute interval. Twilio errors or number
conflicts never expose another user's details. Provider errors during completion
require starting again. Behind a proxy, configure trusted client IP handling before
production; never blindly trust client-supplied forwarding headers.

Recovery checks the private confirmed association and the current Supabase email.
Changing/removing the email blocks pending recovery. All other challenges for that
user are consumed on success. Existing SOGRA browser sessions are invalidated
using a server-side recovery version and token issuance cutoff.
This does NOT globally revoke Supabase refresh tokens or already-issued JWTs:
before exposing direct database/storage access or deploying to production, add
global Supabase session revocation and review RLS. Keep the private SQLite data
persistent; it contains pending challenges and session revocation state.
Aggregated merchant statistics are also pending.

## Verification

For layout work without SMS, `/preview/home` renders Home only in Flask debug
mode (`python3 app.py` or `python3 -m flask --app app run --debug`). It does not
create a login session. Outside debug mode it returns 404; `/home` stays protected.
`/preview/choose-name` previews the name form under the same restriction. Its
Continue button requires a real authenticated session to save to Supabase.

Run `python3 -m unittest discover -s tests -v`. Tests mock Supabase and do not send SMS.
