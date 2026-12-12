# SOGRA

SOGRA is a Flask app for digital loyalty cards. Customers collect stamps and
rewards from shop QR codes. Merchants configure their program, scan cards and
view activity in SOGRA Pro.

Start with [AGENTS.md](AGENTS.md) for the product decisions, visual direction
and code map. The live site is [sogra.alwaysdata.net](https://sogra.alwaysdata.net/).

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

## alwaysdata deployment

The host is `ssh-sogra.alwaysdata.net`. The app lives in `/home/sogra/sogra`,
with private SQLite databases under `/home/sogra/sogra-data`. In **Web → Sites**,
the Python 3.13 WSGI site uses `/home/sogra/sogra/wsgi.py` as its entry point,
`/home/sogra/sogra` as its working directory and `.venv` as its virtual
environment. See the [alwaysdata Python WSGI guide](https://help.alwaysdata.com/fr/docs/hebergement-web/langages/python/configuration/).

1. Prepare and test the release from Git. Push the commit to GitHub to save it there.
2. Transfer the application files from that commit to alwaysdata over SSH or
   SFTP. Test with the server virtual environment and temporary databases
   before replacing live files. Back up the files being replaced.
3. Keep the existing private `.env`, the stable `FLASK_SECRET_KEY`, the virtual
   environment and the data directory in place. The live callback is
   `https://sogra.alwaysdata.net/auth/confirm` and secure cookies are enabled.
   The environment controls `LOYALTY_DB`, `EMAIL_VERIFICATION_DB` and the optional
   `AUTH_SESSION_DB`. The session database defaults to `auth_sessions.sqlite3`
   beside the email verification database.
4. Restart the site in **Web → Sites → Redémarrer**, then verify the affected
   pages on the public URL. See the [alwaysdata restart guide](https://help.alwaysdata.com/fr/docs/hebergement-web/sites/redemarrer-un-site/).

## Authentication

- The public site links to customer **Log in** and **Register**, Pro sign-in
  through **Log in to SOGRA Pro**, and direct SIRET registration through
  **Register for SOGRA Pro**.
- Customers can sign up and log in with Google or use their email address and
  password. **Register** asks them to confirm the password and email address.
  **Forgot password?** sends a password reset link. An active customer session
  goes straight to the account from **Log in**. **Register** still opens the form
  to create another account with a different address.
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
  Both fields remain required when saving changes from Settings, where SOGRA
  also displays the verified sign-in email. Validation errors appear under the
  corresponding field in both screens.
- Email requests are rate-limited per address and source IP. The app stores the
  hashed rate-limit buckets in `instance/email_verification.sqlite3`, configurable
  with `EMAIL_VERIFICATION_DB`. Use persistent private storage for that file.
- The previous SMS test accounts require a separate email signup. The old
  recovery scripts and their database records are retained for maintenance.

The **Settings** page is available from both dashboards. It is the only screen
with **Log out**. Customers can use it after completing their profile, and
merchants can use it after registering their business. **Link Google account**
uses Supabase's automatic linking with the account's verified sign-in email.
The live Supabase project has the password-status function and requires the
current password when changing a password. For a new Supabase project, run
[`sql/settings_password_status.sql`](sql/settings_password_status.sql) once in
the SQL Editor and enable **Require current password when updating** in the Email
provider settings. The function only reports whether the caller has a password.

## Loyalty cards

Home lists active cards by name from A to Z. Each entry shows the saved shop
logo in a round thumbnail and the stamp progress. Select **View my card** to
open the full Web card design and its QR. Use the close button to return to the
list. On an iPhone or Android device, the matching Wallet action appears below
the QR when that service is enabled. Desktop and unrecognized devices show all
enabled Wallet actions.
Tap **+** to open the rear camera or choose a QR image. A recognized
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
Archived entries show the saved shop logo in a round thumbnail on a light gray
row. The archived card keeps its earned reward, stamp progress and the design
saved at redemption, including its colors, logo and banner. When upgrading an
older database, SOGRA saves the design available at the time of upgrade for
cards already archived.
From an archived card, **Open new card** opens the current card at the top.
On shorter screens, the close button stays visible while you scroll to the QR.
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
The Web, Apple Wallet and Google Wallet previews update together as they edit
and let them check empty, partially stamped and completed cards. The editor
places previews side by side when space allows and centers them as they wrap.
The Apple Wallet preview follows the store card layout with the shop's logo
and name on the left, the stamp count on the right, and a centered stamp strip
and sample QR.
The Google Wallet preview uses the loyalty pass's logo, card color, numerical
stamp count, reward, QR and optional hero image. Google Wallet renders those
fields on the device. Stamp color applies to the graphical stamps on Web and
Apple Wallet.
SOGRA stores images as PNGs and applies the saved design to existing customer
cards. Creating the card generates the shop QR, available as a PNG. Saving
settings later keeps the enrollment QR and customer card identifiers. Cards
start with zero stamps.

**Settings** on the Pro dashboard shows the registered business details and
lets the merchant request a new sign-in email. Follow the confirmation links
from Supabase in the same browser. The verified email updates on the original
account, which keeps its program, QR code and loyalty history.

After saving the card, tap **Scan** on the Pro dashboard and scan the QR
shown on the customer's card. Each scan adds one stamp to a card in that
merchant's program. Repeating the same request counts once, and the card
stops accepting stamps when it reaches the target. Scan the reward QR from
the same button when handing over the reward. **Insights** on the Pro dashboard
shows stamp activity, recorded redemptions and totals by reward for the last
7, 30 or 90 days, using Paris time. It compares with the preceding period
when there is recorded activity. Repeating a reward scan shows the existing record.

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

The web loyalty flow is available as-is. Apple Wallet pass downloads are
available when the signing certificates are configured. Pass updates require
a fresh download.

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
pass for each membership, using the colors, logo and banner saved by the merchant.
To display the official badge in Pro and on the customer card, obtain the
English SVG under Apple's [Wallet badge guidelines](https://developer.apple.com/wallet/add-to-apple-wallet-guidelines/)
through the Apple Developer account. Set `WALLET_APPLE_BADGE_FILE` to that file
on the server. The add action uses a text label when the badge file is absent.

### Native Google Wallet

Google Wallet uses a loyalty class for each shop program and a saved pass for
each customer membership. **Add to Google Wallet** opens the official save
flow. The pass uses the current stamp or reward QR. When a reward is redeemed,
the pass updates to the fresh cycle and the completed card stays in the SOGRA
archive. Pro can issue a test pass from the saved design with a sample QR.

1. Create a Google Wallet issuer in the [Google Pay & Wallet Console](https://pay.google.com/business/console/).
   Complete its business profile and note the issuer ID.
2. In Google Cloud, [enable Google Wallet API and create a service account](https://developers.google.com/wallet/retail/loyalty-cards/getting-started/auth/rest).
   Generate a JSON key and invite the service account email to your Wallet
   issuer as a **Developer**.
3. Store the key outside the web root and Git. Set `WALLET_GOOGLE_ISSUER_ID`
   and `WALLET_GOOGLE_SERVICE_ACCOUNT_FILE` to the issuer ID and private JSON
   path. `AUTH_CALLBACK_URL` supplies the public HTTPS origin that Google uses
   to retrieve the logo and banner. Restart after configuring the environment.
4. Save a card in Pro and use the Google Wallet test action to add it to an
   eligible test account. Check the native layout on Android. The issuer starts
   in demo mode and supports issuer admins, developers and configured test
   accounts. Use the console to [request publishing access](https://developers.google.com/wallet/retail/loyalty-cards/getting-started/request-publishing-access).
5. After approval, set `WALLET_GOOGLE_CUSTOMERS_ENABLED=true` and restart to
   display the public save action in the customer area. Verify an actual
   customer pass from enrollment through a stamp and reward redemption.

After enabling customer saves, run `python -m flask --app app sync-google-wallet`
every minute as a [scheduled task](https://help.alwaysdata.com/fr/docs/hebergement-web/taches-planifiees/).
For alwaysdata, use the app directory `/home/sogra/sogra` and run the command
with `/home/sogra/sogra/.venv/bin/python`. Scan updates are attempted after the
loyalty write commits. The task retries failed updates and pushes merchant design
edits to passes already requested by customers. Pending updates are stored in
the private loyalty SQLite database. The customer QR is still checked by SOGRA
at scan time.

The English **Add to Google Wallet** button is the official SVG from Google's
[brand guidelines](https://developers.google.com/wallet/retail/loyalty-cards/resources/brand-guidelines).

## Verification

Flask debug mode offers a few screens with sample data. Outside debug mode
these routes return 404.

| Route | Preview |
| --- | --- |
| `/preview/home` | Customer cards and scanner |
| `/preview/home?stack=1` | Customer home with four sample cards |
| `/preview/account` | Customer Settings |
| `/preview/account?pro=1` | Pro Settings |
| `/preview/pro` | Pro card editor with Web, Apple Wallet and Google Wallet previews and a demo QR |
| `/preview/pro?setup=1` | Pro setup |

Run `python3 -m unittest discover -s tests -v`. The tests mock email delivery.
