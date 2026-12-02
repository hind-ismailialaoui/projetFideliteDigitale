import os
import base64
import json
import re
import secrets
import sqlite3
import hashlib
import hmac
import time
import unicodedata
from datetime import timedelta
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from uuid import UUID

import click
import httpx
import phonenumbers
import segno
from babel import Locale
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from dotenv import load_dotenv
from email_validator import EmailNotValidError, validate_email
from flask import Flask, abort, flash, jsonify, redirect, render_template, request, send_file, session, url_for
from supabase import ClientOptions, create_client
from supabase_auth.errors import AuthApiError
import email_verification
import account_recovery as recovery
import business_registry
import loyalty
import wallet_pass

load_dotenv()


app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.environ.get("FLASK_SECRET_KEY") or secrets.token_hex(32),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE") == "true",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=1),
    MAX_CONTENT_LENGTH=16 * 1024,
    EMAIL_VERIFICATION_DB=os.environ.get("EMAIL_VERIFICATION_DB") or os.path.join(app.instance_path, "email_verification.sqlite3"),
    LOYALTY_DB=os.environ.get("LOYALTY_DB") or os.path.join(app.instance_path, "loyalty.sqlite3"),
    PRO_CONTACT_EMAIL=os.environ.get("PRO_CONTACT_EMAIL", "").strip(),
    WALLET_PASS_CERTIFICATE=os.environ.get("WALLET_PASS_CERTIFICATE"),
    WALLET_PASS_PASSWORD=os.environ.get("WALLET_PASS_PASSWORD"),
    WALLET_WWDR_CERTIFICATE=os.environ.get("WALLET_WWDR_CERTIFICATE"),
)


@app.errorhandler(RuntimeError)
def service_unavailable(error):
    return render_template("account_recovery.html", error="This service is temporarily unavailable. Please try again later."), 503


def auth_client():
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_PUBLISHABLE_KEY")
    if not url or not key:
        raise RuntimeError("SMS login is not available yet. Please try again later.")
    # A separate client per request prevents sharing authentication between users.
    return create_client(url, key, options=ClientOptions(
        auto_refresh_token=False, persist_session=False,
    )).auth


@app.before_request
def protect_forms():
    session.setdefault("csrf_token", secrets.token_urlsafe(32))
    if request.method == "POST" and not secrets.compare_digest(
        session["csrf_token"], request.form.get("csrf_token", "")
    ):
        abort(400)


def normalized_phone(value, region="FR"):
    if region not in phonenumbers.SUPPORTED_REGIONS:
        raise ValueError("Select a valid country code.")
    try:
        phone = phonenumbers.parse(value, region)
    except phonenumbers.NumberParseException:
        raise ValueError("Enter a valid international phone number.") from None
    if not phonenumbers.is_valid_number(phone):
        raise ValueError("Enter a valid international phone number.")
    if phone.country_code != phonenumbers.country_code_for_region(region):
        raise ValueError("The phone number does not match the selected country code.")
    return phonenumbers.format_number(phone, phonenumbers.PhoneNumberFormat.E164)


@app.context_processor
def phone_countries():
    names = Locale.parse("en").territories
    countries = sorted(({
        "region": region,
        "name": names.get(region, region),
        "dial": "+" + str(phonenumbers.country_code_for_region(region)),
    } for region in phonenumbers.SUPPORTED_REGIONS), key=lambda item: item["name"])
    return {"phone_countries": countries}


def city_search_key(value):
    return "".join(c for c in unicodedata.normalize("NFKD", value.casefold())
                   if not unicodedata.combining(c))


@lru_cache(maxsize=1)
def french_cities():
    # Keep the official directory in memory; never trust a city name sent by a form.
    try:
        response = httpx.get("https://geo.api.gouv.fr/communes", params={
            "fields": "nom,code,codesPostaux", "format": "json",
        }, timeout=20)
        response.raise_for_status()
        return {city["code"]: city for city in response.json()}
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        raise RuntimeError("City selection is temporarily unavailable. Please try again.") from None


@app.get("/api/cities")
def cities():
    query = city_search_key(request.args.get("q", "").strip()[:100])
    if len(query) < 2:
        return jsonify([])
    try:
        matches = [city for city in french_cities().values()
                   if query in city_search_key(city["nom"])
                   or any(code.startswith(query) for code in city.get("codesPostaux", []))]
        matches.sort(key=lambda city: (not city_search_key(city["nom"]).startswith(query), city["nom"]))
        return jsonify([{
            "code": city["code"], "name": city["nom"],
            "label": city["nom"] + " (" + next(
                (postal for postal in city.get("codesPostaux", []) if postal.startswith(query)),
                next(iter(city.get("codesPostaux", [])), city["code"]),
            ) + ")",
        } for city in matches[:30]])
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 503


def recovery_email(value):
    try:
        return validate_email(value, check_deliverability=False).normalized
    except EmailNotValidError:
        raise ValueError("Enter a valid recovery email.") from None


def login_rate_limited(phone):
    now = int(time.time())
    with email_verification.database(app.config["EMAIL_VERIFICATION_DB"]) as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS login_limits (bucket TEXT PRIMARY KEY, started INTEGER NOT NULL, attempts INTEGER NOT NULL)")
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("DELETE FROM login_limits WHERE started <= ?", (now - 600,))
        # Limit account enumeration across browser sessions, without storing raw IPs.
        for kind, value, maximum in (("phone", phone, 5), ("ip", request.remote_addr or "unknown", 20)):
            bucket = hmac.new(app.secret_key.encode(), (kind + value).encode(), hashlib.sha256).hexdigest()
            row = connection.execute("SELECT * FROM login_limits WHERE bucket = ?", (bucket,)).fetchone()
            if row and row["attempts"] >= maximum:
                return True
            connection.execute("INSERT OR REPLACE INTO login_limits VALUES (?, ?, ?)",
                               (bucket, row["started"] if row else now, row["attempts"] + 1 if row else 1))
    return False


def phone_form(register=False, pro=False):
    template = "register.html" if register else "login.html"
    error = None
    status = 200
    registration_available = False
    phone_key = "pro_registration_phone" if pro else "registration_phone"
    phone_values = request.form if request.method == "POST" else session.pop(phone_key, {}) if register else {}
    form = {"phone_values": phone_values, "pro": pro, "contact_email": app.config["PRO_CONTACT_EMAIL"]}
    if request.method == "POST":
        session.pop("pending_phone", None)
        session.pop("pending_register", None)
        session.pop("pending_pro", None)
        session.pop("pending_pro_registration", None)
        session.pop("pro_registration_draft", None)
        try:
            phone = normalized_phone(request.form.get("phone", "").strip(),
                                     request.form.get("country", "FR"))
            options = {"should_create_user": register}
            if not register and login_rate_limited(phone):
                return render_template(template, error="Too many attempts. Please try again in 10 minutes.",
                                       **form), 429
            if register:
                code = request.form.get("city_code", "")
                if not re.fullmatch(r"[0-9A-Z]{5}", code):
                    raise ValueError("Select a city from the list.")
                city = french_cities().get(code)
                if not city:
                    raise ValueError("Select a city from the list.")
                metadata = {"city": city["nom"], "city_code": city["code"]}
                email = request.form.get("recovery_email", "").strip()
                if email:
                    metadata["recovery_email"] = recovery_email(email)
                options["data"] = metadata
            auth_client().sign_in_with_otp({"phone": phone, "options": options})
            session["pending_phone"] = phone
            session["pending_register"] = register
            if pro:
                session["pending_pro"] = True
            return redirect(url_for("verify_code"))
        except AuthApiError as exc:
            if not register and exc.code == "otp_disabled":
                error, status = "No account found with this number.", 400
                registration_available = True
                session[phone_key] = {"phone": request.form.get("phone", "").strip(),
                                      "country": request.form.get("country", "FR")}
            else:
                error, status = "Unable to send a code. Please try again later.", 502
        except ValueError as exc:
            error, status = str(exc), 400
        except RuntimeError as exc:
            error, status = str(exc), 503
        except Exception:
            error, status = "Unable to send a code. Please try again later.", 502
    return render_template(template, **form, error=error, registration_available=registration_available), status


@app.get("/")
def landing():
    return render_template("landing.html", contact_email=app.config["PRO_CONTACT_EMAIL"])


@app.route("/home")
def home():
    user = authenticated_user()
    if not user:
        return redirect(url_for("login"))
    name = user_display_name(user)
    if not name:
        return redirect(url_for("choose_name"))
    cards = [with_wallet_url(card) for card in loyalty.cards_for(app.config["LOYALTY_DB"], user.id)]
    return render_template("home.html", display_name=name, cards=cards)


@app.route("/pro", methods=["GET", "POST"])
def pro_dashboard():
    user = authenticated_user()
    if not user:
        return redirect(url_for("pro_login"))
    path = app.config["LOYALTY_DB"]
    if registration := session.get("verified_pro_registration"):
        loyalty.save_merchant_profile(path, user.id, registration["email"], registration["establishment"])
        session.pop("verified_pro_registration", None)
    program = loyalty.merchant_program(path, user.id)
    profile = loyalty.merchant_profile(path, user.id)
    ready = bool(profile and profile["email"])
    establishment = profile["establishment"] if profile else None
    suggested_name = (establishment["trade_name"] or establishment["name"])[:80] if establishment else ""
    settings = {"name": program["name"] if program else suggested_name,
                "stamp_goal": program["stamp_goal"] if program else loyalty.DEFAULT_STAMP_GOAL,
                "reward": program["reward"] if program else ""}
    page = {"program": program, "profile": profile, "ready": ready, "qr_url": url_for("pro_qr"),
            "download_url": url_for("pro_qr", download=1), "settings": settings,
            "max_stamp_goal": loyalty.MAX_STAMP_GOAL, "wallet_ready": wallet_pass.configured(app.config)}
    if request.method == "GET":
        return render_template("pro.html", **page)
    if not ready:
        return redirect(url_for("pro_register"), code=303)
    name = request.form.get("business_name", settings["name"]).strip()
    reward = request.form.get("reward", settings["reward"]).strip()
    raw_goal = request.form.get("stamp_goal", str(settings["stamp_goal"]))
    goal = int(raw_goal) if re.fullmatch(r"[0-9]{1,2}", raw_goal) else 0
    settings.update(name=name[:80], reward=reward[:80])
    if 1 <= goal <= loyalty.MAX_STAMP_GOAL:
        settings["stamp_goal"] = goal
    if not valid_program_name(name):
        return render_template("pro.html", **page, field="business-name",
                               error="Enter a card title between 1 and 80 characters."), 400
    if not 1 <= goal <= loyalty.MAX_STAMP_GOAL:
        return render_template("pro.html", **page, field="stamp-goal",
                               error=f"Choose between 1 and {loyalty.MAX_STAMP_GOAL} stamps."), 400
    if reward and not valid_program_name(reward):
        return render_template("pro.html", **page, field="reward",
                               error="Enter a reward of up to 80 characters."), 400
    loyalty.save_merchant_program(path, user.id, name, goal, reward)
    flash("Loyalty card saved.")
    return redirect(url_for("pro_dashboard"), code=303)


@app.get("/pro/qr.png")
def pro_qr():
    user = authenticated_user()
    if not user:
        return redirect(url_for("pro_login"))
    program = loyalty.merchant_program(app.config["LOYALTY_DB"], user.id)
    if program is None:
        abort(404)
    return qr_response(loyalty.QR_PREFIX + program["code"], "sogra-qr.png")


@app.get("/pro/wallet-test.pkpass")
def pro_wallet_test():
    user = authenticated_user()
    if not user:
        return redirect(url_for("pro_login"))
    program = loyalty.merchant_program(app.config["LOYALTY_DB"], user.id)
    if program is None:
        abort(404)
    serial = "preview-" + hashlib.sha256(program["code"].encode()).hexdigest()[:32]
    return wallet_response({**program, "id": serial}, test=True)


@app.get("/preview/pro")
def preview_pro():
    if not app.debug:
        abort(404)
    if request.args.get("setup") == "1":
        return render_template("pro.html", program=None, preview=True)
    return render_template("pro.html", program=loyalty.DEMO_CARD, preview=True,
                           settings=loyalty.DEMO_CARD, max_stamp_goal=loyalty.MAX_STAMP_GOAL,
                           qr_url=url_for("preview_loyalty_qr"),
                           download_url=url_for("preview_loyalty_qr", download=1))


@app.get("/loyalty/stamps/<int:goal>.png")
def loyalty_stamp_strip(goal):
    if not 1 <= goal <= loyalty.MAX_STAMP_GOAL:
        abort(404)
    return send_file(BytesIO(wallet_pass.stamp_strip(goal, 2)), mimetype="image/png", max_age=3600)


def with_wallet_url(card):
    card["wallet_url"] = (
        url_for("loyalty_wallet", card_id=UUID(hex=card["id"])) if wallet_pass.configured(app.config) else None
    )
    return card


@app.post("/loyalty/scan")
def loyalty_scan():
    user = authenticated_user()
    if not user:
        return jsonify(error="Your session has expired. Sign in again to add a card."), 401
    if not user_display_name(user):
        return jsonify(error="Finish setting up your profile before adding a card."), 403
    card = loyalty.enroll(app.config["LOYALTY_DB"], user.id, request.form.get("qr", "").strip())
    if card is None:
        return jsonify(error="This QR code does not match a SOGRA loyalty program."), 400
    return jsonify(with_wallet_url(card))


@app.get("/loyalty/cards/<uuid:card_id>.pkpass")
def loyalty_wallet(card_id):
    user = authenticated_user()
    if not user:
        return redirect(url_for("login"))
    card = loyalty.owned_card(app.config["LOYALTY_DB"], user.id, card_id.hex)
    if card is None:
        abort(404)
    return wallet_response(card)


def wallet_response(card, *, test=False):
    if not wallet_pass.configured(app.config):
        abort(503, description="Apple Wallet is not configured yet.")
    try:
        bundle = wallet_pass.build_pass(card, app.config, test=test)
    except (OSError, ValueError, InvalidSignature, UnsupportedAlgorithm):
        app.logger.exception("Unable to build an Apple Wallet pass")
        abort(503, description="This Apple Wallet pass is temporarily unavailable.")
    filename = "sogra-wallet-test.pkpass" if test else "sogra.pkpass"
    response = send_file(bundle, mimetype="application/vnd.apple.pkpass", download_name=filename)
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.cli.command("loyalty-qr")
@click.argument("slug")
@click.argument("name")
@click.option("--output", type=click.Path(dir_okay=False, path_type=Path), help="QR image filename (PNG).")
def issue_loyalty_qr(slug, name, output):
    """Create or rename a loyalty program and print its enrollment QR payload."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,59}", slug):
        raise click.BadParameter("Use up to 60 lowercase letters, numbers or hyphens.", param_hint="slug")
    name = name.strip()
    if not valid_program_name(name):
        raise click.BadParameter("Enter a program name between 1 and 80 characters.", param_hint="name")
    payload = loyalty.program_qr(app.config["LOYALTY_DB"], slug, name)
    if output:
        segno.make(payload, micro=False).save(str(output), kind="png", scale=10)
    click.echo(payload)


def valid_program_name(name):
    return 1 <= len(name) <= 80 and not any(unicodedata.category(c).startswith("C") for c in name)


def authenticated_user():
    token = session.get("access_token")
    if not token:
        return None
    try:
        user = auth_client().get_user(token).user
        if not user:
            raise ValueError("Invalid session")
        cutoff = recovery.revoked_at(app.config["EMAIL_VERIFICATION_DB"], user.id)
        if session.get("recovery_version") != cutoff:
            raise ValueError("Session revoked after recovery")
        if cutoff is not None:
            # Decode only after Supabase has authenticated this token.
            payload = token.split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
            if claims.get("iat", 0) <= cutoff:
                raise ValueError("Session revoked after recovery")
        return user
    except Exception:
        session.clear()
        return None


def user_display_name(user):
    name = (user.user_metadata or {}).get("display_name")
    return name.strip() if isinstance(name, str) else ""


@app.route("/choose-name", methods=["GET", "POST"])
def choose_name():
    user = authenticated_user()
    if not user:
        return redirect(url_for("login"))
    if user_display_name(user):
        return redirect(url_for("home"))
    error = None
    status = 200
    if request.method == "POST":
        name = " ".join(request.form.get("display_name", "").split())
        if not name or len(name) > 40 or any(unicodedata.category(c).startswith("C") for c in name):
            error, status = "Choose a name between 1 and 40 characters.", 400
        elif not session.get("refresh_token"):
            return redirect(url_for("login"))
        else:
            try:
                auth = auth_client()
                auth.set_session(session["access_token"], session["refresh_token"])
                result = auth.update_user({"data": {"display_name": name}})
                if not result.user or user_display_name(result.user) != name:
                    raise ValueError("Name was not saved")
                return redirect(url_for("home"))
            except Exception:
                error, status = "Unable to save your name. Please try again.", 502
    return render_template("choose_name.html", error=error), status


@app.get("/preview/home")
def preview_home():
    if not app.debug:
        abort(404)
    cards = [loyalty.DEMO_CARD] if session.get("loyalty_preview_added") else []
    return render_template("home.html", display_name="Alex", preview=True, cards=cards)


@app.post("/preview/loyalty/scan")
def preview_loyalty_scan():
    if not app.debug:
        abort(404)
    if request.form.get("qr", "").strip() != loyalty.DEMO_QR:
        return jsonify(error="Use the demo QR code linked below to try this preview."), 400
    added = not session.get("loyalty_preview_added")
    session["loyalty_preview_added"] = True
    return jsonify({**loyalty.DEMO_CARD, "added": added})


@app.get("/preview/loyalty/qr.png")
def preview_loyalty_qr():
    if not app.debug:
        abort(404)
    return qr_response(loyalty.DEMO_QR, "sogra-demo-qr.png")


def qr_response(payload, filename):
    image = BytesIO()
    segno.make(payload, micro=False).save(image, kind="png", scale=12)
    image.seek(0)
    response = send_file(image, mimetype="image/png", download_name=filename,
                         as_attachment=request.args.get("download") == "1")
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.route("/account", methods=["GET", "POST"])
def account():
    user = authenticated_user()
    if not user:
        return redirect(url_for("login"))
    metadata = user.user_metadata or {}
    profile = {
        "display_name": user_display_name(user),
        "city": metadata.get("city") or "",
        "city_code": metadata.get("city_code") or "",
        "recovery_email": metadata.get("recovery_email") or "",
        "phone": "+" + user.phone.lstrip("+") if user.phone else "",
    }
    error = None
    status = 200
    if request.method == "POST":
        for field in ("display_name", "city", "city_code", "recovery_email"):
            profile[field] = request.form.get(field, "").strip()
        try:
            name = " ".join(profile["display_name"].split())
            if not name or len(name) > 40 or any(unicodedata.category(c).startswith("C") for c in name):
                raise ValueError("Choose a name between 1 and 40 characters.")
            code = profile["city_code"]
            if not re.fullmatch(r"[0-9A-Z]{5}", code):
                raise ValueError("Select a city from the list.")
            city = french_cities().get(code)
            if not city:
                raise ValueError("Select a city from the list.")
            email = recovery_email(profile["recovery_email"]) if profile["recovery_email"] else None
            if not session.get("refresh_token"):
                return redirect(url_for("login"))
            auth = auth_client()
            auth.set_session(session["access_token"], session["refresh_token"])
            result = auth.update_user({"data": {
                "display_name": name, "city": city["nom"], "city_code": code,
                "recovery_email": email,
            }})
            if not result.user:
                raise RuntimeError("Unable to save your account. Please try again.")
            if email != (metadata.get("recovery_email") or None):
                email_verification.invalidate(app.config["EMAIL_VERIFICATION_DB"], user.id)
                if email:
                    # The profile is already saved; delivery failures belong to verification.
                    try:
                        email_verification.send_code(app.config["EMAIL_VERIFICATION_DB"], app.secret_key, user.id, email)
                    except ValueError as exc:
                        return render_template("verify_email.html", email=email, error=str(exc)), 429
                    except RuntimeError as exc:
                        return render_template("verify_email.html", email=email, error="Your account was saved. " + str(exc)), 503
                    return redirect(url_for("verify_recovery_email"))
            return redirect(url_for("home"))
        except ValueError as exc:
            error, status = str(exc), 400
        except RuntimeError as exc:
            error, status = str(exc), 503
        except Exception:
            error, status = "Unable to save your account. Please try again.", 502
    verified = bool(profile["recovery_email"]) and email_verification.is_verified(
        app.config["EMAIL_VERIFICATION_DB"], user.id, profile["recovery_email"])
    return render_template("account.html", profile=profile, error=error, email_verified=verified,
                           saved_email=metadata.get("recovery_email") or ""), status


@app.route("/account/email-verification", methods=["GET", "POST"])
def verify_recovery_email():
    user = authenticated_user()
    if not user:
        return redirect(url_for("login"))
    email = (user.user_metadata or {}).get("recovery_email")
    if not email:
        return redirect(url_for("account"))
    email = recovery_email(email)
    path = app.config["EMAIL_VERIFICATION_DB"]
    if email_verification.is_verified(path, user.id, email):
        return redirect(url_for("account"))
    error = None
    status = 200
    if request.method == "POST":
        code = request.form.get("code", "").strip()
        # Invalid formats also count as attempts; the code is checked only on the server.
        if email_verification.verify_code(path, app.secret_key, user.id, email, code):
            return redirect(url_for("account"))
        error, status = "Invalid or expired code. Please try again or request a new code.", 400
    return render_template("verify_email.html", email=email, error=error), status


@app.post("/account/email-verification/send")
def send_recovery_email_code():
    user = authenticated_user()
    if not user:
        return redirect(url_for("login"))
    email = (user.user_metadata or {}).get("recovery_email")
    if not email:
        return redirect(url_for("account"))
    try:
        email = recovery_email(email)
        path = app.config["EMAIL_VERIFICATION_DB"]
        if email_verification.is_verified(path, user.id, email):
            return redirect(url_for("account"))
        email_verification.send_code(path, app.secret_key, user.id, email)
        return redirect(url_for("verify_recovery_email"))
    except ValueError as exc:
        return render_template("verify_email.html", email=email, error=str(exc)), 429
    except RuntimeError as exc:
        return render_template("verify_email.html", email=email, error=str(exc)), 503


@app.get("/preview/account")
def preview_account():
    if not app.debug:
        abort(404)
    return render_template("account.html", preview=True, profile={
        "display_name": "Alex", "phone": "+33612345678", "city": "Paris",
        "city_code": "75056", "recovery_email": "",
    })


@app.get("/preview/choose-name")
def preview_choose_name():
    if not app.debug:
        abort(404)
    return render_template("choose_name.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    return phone_form()


@app.route("/register", methods=["GET", "POST"])
def register():
    return phone_form(register=True)


@app.route("/pro/login", methods=["GET", "POST"])
def pro_login():
    return phone_form(pro=True)


@app.route("/pro/register", methods=["GET", "POST"])
def pro_register():
    user = authenticated_user()
    session.setdefault("csrf_token", secrets.token_urlsafe(32))
    owner = str(user.id) if user else None
    profile = loyalty.merchant_profile(app.config["LOYALTY_DB"], user.id) if user else None
    if profile and profile["email"]:
        return redirect(url_for("pro_dashboard"))
    draft = session.get("pro_registration_draft") or session.get("pending_pro_registration") or {}
    values = draft.get("values", {}) if draft.get("owner") == owner else {}
    error, field, status = None, None, 200
    if request.method == "POST":
        session.pop("pro_registration_draft", None)
        values = {
            "phone": request.form.get("phone", "").strip()[:30],
            "country": request.form.get("country", "FR")[:2],
            "email": request.form.get("email", "").strip()[:254],
            "siret": request.form.get("siret", "")[:32],
        }
        try:
            field = "phone"
            phone = None if user else normalized_phone(request.form.get("phone", "").strip(), values["country"])
            field = "email"
            email = validate_email(request.form.get("email", "").strip(), check_deliverability=False).normalized
            field = None
            if login_rate_limited(phone or f"pro:{owner}"):
                error, status = "Too many attempts. Please try again in 10 minutes.", 429
            else:
                field = "siret"
                establishment = business_registry.verify_siret(profile["siret"] if profile else request.form.get("siret", ""))
                values.update(email=email, siret=establishment["siret"])
                session["pro_registration_draft"] = {
                    "id": secrets.token_urlsafe(18), "owner": owner, "phone": phone, "email": email,
                    "establishment": establishment, "values": values,
                }
                return redirect(url_for("pro_register_confirm"), code=303)
        except EmailNotValidError:
            error, status = "Enter a valid professional email address.", 400
        except ValueError as exc:
            error, status = str(exc), 400
        except RuntimeError as exc:
            error, status = str(exc), 503
    return render_template("pro_register.html", signed_in=bool(user), values=values, profile=profile,
                           error=error, field=field, contact_email=app.config["PRO_CONTACT_EMAIL"]), status, {
        "Cache-Control": "private, no-store",
    }


@app.route("/pro/register/confirm", methods=["GET", "POST"])
def pro_register_confirm():
    draft = session.get("pro_registration_draft")
    if draft is None:
        return redirect(url_for("pro_register"))
    user = authenticated_user()
    if draft["owner"] != (str(user.id) if user else None):
        session.pop("pro_registration_draft", None)
        return redirect(url_for("pro_register"))
    error, status = None, 200
    if request.method == "POST":
        if request.form.get("draft_id") != draft["id"]:
            return redirect(url_for("pro_register_confirm"), code=303)
        if user:
            loyalty.save_merchant_profile(app.config["LOYALTY_DB"], user.id, draft["email"], draft["establishment"])
            session.pop("pro_registration_draft", None)
            return redirect(url_for("pro_dashboard"), code=303)
        try:
            auth_client().sign_in_with_otp({"phone": draft["phone"], "options": {"should_create_user": True}})
        except Exception:
            error, status = "Unable to send a code. Please try again later.", 502
        else:
            session.pop("pro_registration_draft", None)
            session.update(pending_phone=draft["phone"], pending_register=True, pending_pro=True,
                           pending_pro_registration=draft)
            return redirect(url_for("verify_code"), code=303)
    return render_template("pro_register_confirm.html", draft=draft, signed_in=bool(user), error=error), status, {
        "Cache-Control": "private, no-store",
    }


@app.route("/verify-code", methods=["GET", "POST"])
def verify_code():
    phone = session.get("pending_phone")
    if not phone:
        return redirect(url_for("login"))
    pro = bool(session.get("pending_pro"))
    retry_endpoint = "register" if session.get("pending_register") else "login"
    if pro:
        retry_endpoint = "pro_" + retry_endpoint
    error = None
    status = 200
    if request.method == "POST":
        code = request.form.get("code", "").strip()
        if not re.fullmatch(r"[0-9]{6}", code):
            error, status = "Enter the 6-digit verification code.", 400
        else:
            try:
                result = auth_client().verify_otp({"phone": phone, "token": code, "type": "sms"})
                if not result.session or not result.user:
                    raise ValueError("Invalid code")
                registration = session.get("pending_pro_registration") if pro and session.get("pending_register") else None
                session.clear()
                session.permanent = True
                session["access_token"] = result.session.access_token
                session["refresh_token"] = result.session.refresh_token
                session["recovery_version"] = recovery.revoked_at(app.config["EMAIL_VERIFICATION_DB"], result.user.id)
                if pro:
                    if registration and registration["phone"] == phone:
                        profile = {"email": registration["email"], "establishment": registration["establishment"]}
                        try:
                            loyalty.save_merchant_profile(app.config["LOYALTY_DB"], result.user.id, **profile)
                        except (OSError, sqlite3.Error):
                            app.logger.exception("Unable to save verified Pro registration")
                            session["verified_pro_registration"] = profile
                    return redirect(url_for("pro_dashboard"))
                return redirect(url_for("home" if user_display_name(result.user) else "choose_name"))
            except RuntimeError as exc:
                error, status = str(exc), 503
            except Exception:
                error, status = "This code is invalid or expired. Please try again.", 400
    return render_template("verify_code.html", phone=phone, error=error, pro=pro,
                           retry_endpoint=retry_endpoint), status


@app.route("/account-recovery", methods=["GET", "POST"])
def account_recovery():
    error = None
    status = 200
    if request.method == "POST":
        try:
            email = recovery_email(request.form.get("recovery_email", "").strip())
            if not recovery.configured():
                raise RuntimeError("Account recovery is not available yet. Please try again later.")
            session["recovery_token"] = recovery.start(
                app.config["EMAIL_VERIFICATION_DB"], app.secret_key, email, request.remote_addr or "unknown")
            return redirect(url_for("recovery_email_code"))
        except ValueError as exc:
            error, status = str(exc), 400
        except Exception:
            error, status = "Account recovery is not available yet. Please try again later.", 503
    return render_template("account_recovery.html", error=error), status


@app.route("/account-recovery/email-code", methods=["GET", "POST"])
def recovery_email_code():
    token = session.get("recovery_token")
    if not token:
        return redirect(url_for("account_recovery"))
    error = None
    if request.method == "POST":
        if recovery.verify_email(app.config["EMAIL_VERIFICATION_DB"], app.secret_key, token,
                                 request.form.get("code", "").strip()):
            return redirect(url_for("recovery_phone"))
        error = "Invalid or expired code. Please try again or start again."
    return render_template("recovery_step.html", step="email", error=error), 400 if error else 200


@app.route("/account-recovery/phone", methods=["GET", "POST"])
def recovery_phone():
    token = session.get("recovery_token", "")
    path = app.config["EMAIL_VERIFICATION_DB"]
    if not recovery.get_request(path, token, "phone") and not recovery.get_request(path, token, "sms"):
        return redirect(url_for("account_recovery"))
    error = None
    status = 200
    if request.method == "POST":
        try:
            phone = normalized_phone(request.form.get("phone", "").strip(), request.form.get("country", "FR"))
            recovery.send_sms(path, token, phone)
            return redirect(url_for("recovery_sms_code"))
        except ValueError as exc:
            error, status = str(exc), 400
        except RuntimeError as exc:
            error, status = str(exc), 503
    return render_template("recovery_step.html", step="phone", error=error), status


@app.route("/account-recovery/sms-code", methods=["GET", "POST"])
def recovery_sms_code():
    token = session.get("recovery_token", "")
    path = app.config["EMAIL_VERIFICATION_DB"]
    pending = recovery.get_request(path, token, "sms")
    if not pending:
        return redirect(url_for("account_recovery"))
    error = None
    if request.method == "POST":
        if recovery.finish(path, token, request.form.get("code", "").strip()):
            session.clear()
            return redirect(url_for("recovery_complete"))
        error = "Unable to confirm this number. Check the code or start again."
    return render_template("recovery_step.html", step="sms", phone=pending["phone"], error=error), 400 if error else 200


@app.get("/account-recovery/complete")
def recovery_complete():
    return render_template("recovery_step.html", step="complete")


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.post("/pro/logout")
def pro_logout():
    session.clear()
    return redirect(url_for("pro_login"))


if __name__ == "__main__":
    app.run(debug=True)
