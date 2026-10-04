import os
import base64
import json
import re
import secrets
import hashlib
import hmac
import time
import unicodedata
from datetime import timedelta
from functools import lru_cache

import httpx
import phonenumbers
from babel import Locale
from dotenv import load_dotenv
from email_validator import EmailNotValidError, validate_email
from flask import Flask, abort, jsonify, redirect, render_template, request, session, url_for
from supabase import ClientOptions, create_client
from supabase_auth.errors import AuthApiError
import email_verification
import account_recovery as recovery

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


def phone_form(register=False):
    template = "register.html" if register else "login.html"
    error = None
    status = 200
    registration_available = False
    phone_values = request.form if request.method == "POST" else session.pop("registration_phone", {}) if register else {}
    if request.method == "POST":
        session.pop("pending_phone", None)
        session.pop("pending_register", None)
        try:
            phone = normalized_phone(request.form.get("phone", "").strip(),
                                     request.form.get("country", "FR"))
            options = {"should_create_user": register}
            if not register and login_rate_limited(phone):
                return render_template(template, error="Too many attempts. Please try again in 10 minutes.", phone_values=phone_values), 429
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
            return redirect(url_for("verify_code"))
        except AuthApiError as exc:
            if not register and exc.code == "otp_disabled":
                error, status = "No account found with this number.", 400
                registration_available = True
                session["registration_phone"] = {"phone": request.form.get("phone", "").strip(),
                                                  "country": request.form.get("country", "FR")}
            else:
                error, status = "Unable to send a code. Please try again later.", 502
        except ValueError as exc:
            error, status = str(exc), 400
        except RuntimeError as exc:
            error, status = str(exc), 503
        except Exception:
            error, status = "Unable to send a code. Please try again later.", 502
    return render_template(template, error=error, registration_available=registration_available,
                           phone_values=phone_values), status


@app.route("/")
@app.route("/home")
def home():
    user = authenticated_user()
    if not user:
        return redirect(url_for("login"))
    name = user_display_name(user)
    if not name:
        return redirect(url_for("choose_name"))
    return render_template("home.html", display_name=name)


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
    return render_template("home.html", display_name="Alex", preview=True)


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


@app.route("/verify-code", methods=["GET", "POST"])
def verify_code():
    phone = session.get("pending_phone")
    if not phone:
        return redirect(url_for("login"))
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
                session.clear()
                session.permanent = True
                session["access_token"] = result.session.access_token
                session["refresh_token"] = result.session.refresh_token
                session["recovery_version"] = recovery.revoked_at(app.config["EMAIL_VERIFICATION_DB"], result.user.id)
                return redirect(url_for("home" if user_display_name(result.user) else "choose_name"))
            except RuntimeError as exc:
                error, status = str(exc), 503
            except Exception:
                error, status = "This code is invalid or expired. Please try again.", 400
    return render_template("verify_code.html", phone=phone, error=error), status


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


if __name__ == "__main__":
    app.run(debug=True)
