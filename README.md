# SOGRA

Flask pages for a digital loyalty card with Google and email/password sign-in.

## Local setup

1. Install dependencies with `python3 -m pip install -r requirements.txt`.
2. Create `.env` from `.env.example`. Set `SUPABASE_URL`, `SUPABASE_PUBLISHABLE_KEY`,
   and a stable random `FLASK_SECRET_KEY`.
3. In Supabase, enable the Email provider, new signups and **Confirm email**. Under **Authentication**
   → **URL Configuration** → **Redirect URLs**, add
   `http://127.0.0.1:5001/auth/confirm`. Keep the confirmation URL in the
   signup and password recovery email templates.
4. To enable **Continue with Google**, create a Web OAuth client in Google Auth
   Platform. Add the Google callback shown in Supabase's Google provider settings
   as an authorized redirect URI in Google. Save the client ID and secret in
   Supabase and enable Google there. Follow the
   [Supabase Google setup guide](https://supabase.com/docs/guides/auth/social-sign-in/auth-google).
5. Run `python3 app.py` and open `http://127.0.0.1:5001`.

Use the same address (including the host and port) to request and open the link.
When deploying, set `AUTH_CALLBACK_URL` to the public HTTPS address ending in
`/auth/confirm`, add that exact URL in Supabase, and set `SESSION_COOKIE_SECURE=true`.

[Supabase’s built-in email service](https://supabase.com/docs/guides/auth/auth-smtp)
works for testing with project team email addresses and is limited to two
messages per hour per project. To send signup confirmations and password resets
to customers outside the team, configure an SMTP provider in Supabase.

## alwaysdata test deployment

1. Upload the application to a directory such as `$HOME/sogra` via SSH or SFTP.
2. In that directory, create a Python virtual environment with
   `python -m venv .venv` and install the dependencies with
   `.venv/bin/python -m pip install -r requirements.txt`.
3. In alwaysdata **Web → Sites**, configure the test address as a
   [Python WSGI site](https://help.alwaysdata.com/fr/docs/hebergement-web/langages/python/configuration/).
   Set the application file to `wsgi.py` in the uploaded directory, the working
   directory to that directory, and the virtual environment to its `.venv`.
   Select the same Python version used to create the virtual environment.
4. On the host, set `SUPABASE_URL`, `SUPABASE_PUBLISHABLE_KEY` and a new stable
   `FLASK_SECRET_KEY`. Enable HTTPS, set `SESSION_COOKIE_SECURE=true`, and set
   `AUTH_CALLBACK_URL=https://<account>.alwaysdata.net/auth/confirm`. Add the
   same callback URL to the Supabase redirect list.
5. Set `LOYALTY_DB` and `EMAIL_VERIFICATION_DB` to file paths in a private,
   persistent directory outside the uploaded application, such as `$HOME/sogra-data`.
   By default the session database, `auth_sessions.sqlite3`, uses that same
   directory. Use `AUTH_SESSION_DB` to select another private, persistent path.

## Authentication

- The public site links to **Log in**, **Register** and **SOGRA Pro**.
- Customers can sign up and log in with Google or use their email address and
  password. **Register** asks them to confirm the password and email address.
  **Forgot password?** sends a password reset link.
- Open signup and password reset links in the browser used to request them.
  The `/auth/confirm` callback uses PKCE for Google, signup confirmations and
  password resets. Reset links open a dedicated password form before login.
- Customer and Pro accounts use different verified email addresses. SOGRA
  checks the account type after authentication, including Google sign-in.
  The same browser can hold both sessions. Customer sessions last up to 90
  days from sign-in and Pro sessions last up to 7 days. The browser keeps a
  signed session cookie. SOGRA stores the Supabase
  tokens in its private session database and renews them when the access token
  expires. Concurrent requests share the renewed tokens. A temporary outage
  returns a retryable error and preserves the session.
- On the first visit to Home, customers choose a preferred name and their
  city of residence. City options come from the official French communes API.
  The profile stays editable from Settings, alongside the verified sign-in email.
- Email requests are rate-limited per address and source IP. The app stores the
  hashed rate-limit buckets in `instance/email_verification.sqlite3`, configurable
  with `EMAIL_VERIFICATION_DB`. Use persistent private storage for that file.
- The previous SMS test accounts require a separate email signup. The old
  recovery scripts and their database records are retained for maintenance.

The **Settings** page is available from both dashboards. **Link Google account**
uses Supabase's automatic linking with the account's verified sign-in email.
Run `sql/settings_password_status.sql` once in the project's SQL Editor to enable
the password form. That function only returns a boolean for the authenticated
caller. Enable **Require current password when changing password** in the
Supabase Auth settings so Supabase also enforces the requirement when users
submit changes concurrently.

## Loyalty cards

On Home, tap **+** to open the rear camera or choose a QR image. A recognized
SOGRA code adds the card to the signed-in account and opens its confirmation.
The printable shop QR opens the shop's loyalty card from the phone's Camera
app when the customer is signed in. If this is their first visit to the shop,
SOGRA creates their card and opens it. A signed-out customer can continue with
Google or use the email form. SOGRA resumes the scanned card after sign-in and
first-time profile setup.
Previously printed SOGRA codes still work in the in-app scanner.
Scanning the same program again opens the existing card. Each card includes
a customer QR and displays the saved stamp count. While a card is open, it
checks for new stamps automatically. At the target, the card shows the earned
reward and a dedicated redemption QR. After the reward is recorded in Pro,
the original card moves to **Archived cards** and a fresh card starts at zero.
The customer QR is stable for an active card. The next card gets a new QR.
The camera requires HTTPS or a local loopback address. Camera frames and
photos are decoded in the browser.

- In debug mode, open `/preview/home` and use the demo QR linked inside the
  scanner. The demo is stored only in the preview's browser session.
- To create a program and its printable enrollment QR, run
  `python3 -m flask --app app loyalty-qr bakery "Bakery Rewards" --output bakery-qr.png`.
  Running it again with the same slug keeps the QR and lets you update the name.
- Programs, account memberships and stamps are stored in `instance/loyalty.sqlite3`.
  Set `LOYALTY_DB` to change the path and keep the database on persistent private storage.

### SOGRA Pro

Open `/pro` from the public site. On the Pro **Register** form, enter the
shop’s 14-digit French SIRET and continue with Google or a professional email
and password. SOGRA looks up the establishment before creating the workspace.
If you already have an active Pro session, you can register the shop with
your verified email and SIRET. Returning merchants can log in with Google or
their email and password. Under **My card**, the merchant can
edit the suggested card title, choose 1–20 stamp spaces and add an optional reward.
Merchants can set the card and stamp colors and upload a logo and banner.
The Web and Apple Wallet previews update together as they edit and let them
check empty, partially stamped and completed cards. SOGRA stores images as PNGs
and applies the saved design to existing customer cards. Creating the card generates the
shop QR, available as a PNG. Saving settings later keeps the enrollment QR and
customer card identifiers. Cards start with zero stamps.

**Settings** on the Pro dashboard shows the registered business details and
lets the merchant request a new sign-in email. Follow the confirmation links
from Supabase in the same browser. The verified email updates on the original
account, which keeps its program, QR code and loyalty history.

After saving the card, tap **Scan** on the Pro dashboard and scan the QR
shown on the customer's card. Each scan adds one stamp to a card in that
merchant's program. Repeating the same request counts once, and the card
stops accepting stamps when it reaches the target. Scan the reward QR from
the same button when handing over the reward. **Insights** on the Pro dashboard
shows each recorded redemption and totals by reward for a selected week or
month, using Paris time. Repeating a reward scan shows the existing record.

The earned reward is saved in `loyalty_rewards`. The time recorded in
`loyalty_cards.archived_at` marks its redemption. Previously completed test
cards keep their stamps and can now claim a reward. New stamps are dated in
`loyalty_stamps.stamped_at` in UTC. The **Insights** page shows dated stamps
for the selected period in Paris time. Older stamps retain an unknown date.

Each account can set up one program. SOGRA links the program to the verified
Supabase account ID in the `merchant_programs` table of the loyalty SQLite
database. The same QR can be downloaded again and scanned by multiple customers.
SOGRA checks the exact SIRET with the [French business search API](https://recherche-entreprises.api.gouv.fr/docs/)
and requires an active establishment listed in the public register for new Pro registrations.
The contact email, SIRET and selected registry details are saved in the private
`merchant_establishments` table after the email is confirmed. The registry lookup
checks the establishment’s existence and status. Merchants with an existing QR can complete
their business details from the dashboard and keep using the same QR.
Set `PRO_CONTACT_EMAIL` to show a public contact link on the site and Pro sign-in.
In debug mode, `/preview/pro?setup=1` shows the start of Pro setup, and `/preview/pro`
shows a demo QR that works in `/preview/home`.

### Native Apple Wallet

1. In Apple Developer, [register a Pass Type ID and issue its signing certificate](https://developer.apple.com/help/account/capabilities/create-wallet-identifiers-and-certificates/).
   Use a [certificate signing request from Keychain Access](https://developer.apple.com/help/account/certificates/create-a-certificate-signing-request/).
2. Import the downloaded `.cer` on the Mac that created the request. In Keychain
   Access, export the certificate and matching private key together as a protected
   `.p12`. Keep the `.p12` out of `static/` and Git. Set `WALLET_PASS_CERTIFICATE`
   to its local path and `WALLET_PASS_PASSWORD` to the export password in `.env`.
3. Set `WALLET_WWDR_CERTIFICATE` to the matching Apple intermediate certificate in
   PEM or DER format. Apple currently lists [WWDR G4 for Pass Type ID](https://developer.apple.com/help/account/certificates/wwdr-intermediate-certificates).
   Restart SOGRA after updating `.env`.

Save a card in Pro and use **Test in Apple Wallet** to get a signed `.pkpass`
with a test serial number. Open the pass on your iPhone, or download it on your
Mac and transfer the file to your iPhone. The native Wallet UI renders the pass.
Customers can use **Add to Apple Wallet** on their own SOGRA card. SOGRA signs a
pass for each membership, using the latest saved settings on download.

## Verification

In Flask debug mode, `/preview/home`, `/preview/account` and `/preview/pro`
show the demo screens without signing in. Outside debug mode they return 404.

Run `python3 -m unittest discover -s tests -v`. The tests mock email delivery.
