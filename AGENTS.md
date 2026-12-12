# Working on SOGRA

Read [README.md](README.md) for setup, routes, data and deployment. The Git
repository is the handoff between agents. Review the current diff and recent
commits before changing an existing flow.

## Keep the handoff up to date

When a task changes documented product behavior, setup or deployment, update
[README.md](README.md) in the same change. Update this file when the owner
validates a lasting design or product decision that future agents should
follow. Record the current decision and use Git history for change-by-change
details.

## Product context

- SOGRA is a digital loyalty card for customers and local shops. Customers join
  by scanning a shop QR. Merchants use SOGRA Pro to configure their program,
  add stamps, redeem rewards and see insights. The UI is currently in English.
- The long-term customer experience is Wallet-first on Apple Wallet and Google
  Wallet. The current web flow is usable today. Apple pass downloads depend on
  signing configuration. Google Wallet has its own Pro preview and test pass.
  Enable customer saves after issuer approval and testing on Android. Google
  Wallet uses a single pass per customer and program across reward cycles.
- Customer and merchant accounts are distinct, with separate browser sessions
  and different verified email addresses. Pro registration requires a French
  SIRET. The storefront keeps **Log in** and **Register** as separate actions.
  An active customer session opens the account from **Log in** and still allows
  entry to **Register** for another account.
- Customers must provide a preferred name and select a city of residence when
  setting up their profile or saving edits in Settings.
- Keep shop enrollment QR codes stable across design edits. Stamp scans and reward
  redemptions are scoped to the merchant and idempotent on retry. A redeemed card
  keeps its earned reward and the design saved at redemption. The customer gets
  a fresh card at zero stamps.

## Visual direction

- Use the existing SOGRA identity. The wordmark and stamp mark are in
  [design/brand](design/brand). The site uses the copies in [static/brand](static/brand).
  Preserve the outlined oval Pro badge.
- Use Notion's clarity and spacing, Preply's readable account settings and
  insights, and Ollama's visual restraint as references. Keep SOGRA's own
  layout, assets and copy.
- The public UI uses white, black and neutral grays. Keep pages centered with a
  comfortable reading width, thin borders and modest corner rounding. Use pill
  shapes for action buttons across the storefront, customer area and Pro. Use
  red for validation errors and **Log out**. Show field validation inline with
  the same red border and message style used in registration.
- The storefront centers the approved heading **Digital loyalty cards for local
  shops.** and its supporting paragraph. Keep their wording on layout changes.
  On desktop, place **Log in to SOGRA Pro** on the left, the logo in
  the center, and **Log in** and **Register** on the right. On mobile, place the
  logo on the left and the two customer actions on the right. The main black
  **Register for SOGRA Pro** button opens the SIRET form on both layouts.
- Both Pro auth pages have a black surround with a white wordmark, heading and
  links, plus a white form with dark text. The customer auth pages have a white
  surround. Show **Log out** only at the bottom of Settings for authenticated
  customers with a completed profile and merchants with a registered business.
- In the Pro card editor, center each preview and give it enough width to read
  at card size. Keep the Web card content centered. Give each Wallet preview
  its platform's field layout and use a signed pass to verify the native result.
- Use round thumbnails with the saved merchant logo on customer Home. Give
  archived entries a light gray background. Label the action **View my card**
  and open the merchant's full Web card design with a close button and a QR for
  active cards.
- On customer cards, show the matching Wallet action on recognized iPhones
  and Android devices. Show all enabled actions on other devices.
- For UI changes, show a local preview and check both desktop and narrow mobile
  widths. The owner has reviewed visual changes locally before asking to publish
  them. GitHub and alwaysdata are separate steps.

## Code map

- [app.py](app.py) defines the Flask routes and auth flows.
  [templates/landing.html](templates/landing.html),
  [templates/email_auth.html](templates/email_auth.html) and
  [templates/settings.html](templates/settings.html) cover the main entry and
  settings pages. Shared CSS is in [static/style.css](static/style.css) and
  [static/site.css](static/site.css).
- [loyalty.py](loyalty.py) owns the loyalty database and card lifecycle.
  [auth_sessions.py](auth_sessions.py) holds browser sessions.
  [business_registry.py](business_registry.py) verifies the SIRET.
  [insights.py](insights.py) builds merchant reports and
  [wallet_pass.py](wallet_pass.py) signs Apple Wallet passes. [google_wallet.py](google_wallet.py)
  signs Google Wallet save links and sends class and pass updates.
- Run `python3 -m unittest discover -s tests -v`. Use the debug previews in
  the README for isolated visual checks. Production databases, environment
  files and Wallet certificates belong outside Git.
