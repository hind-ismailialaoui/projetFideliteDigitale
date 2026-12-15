import os
import base64
import re
import secrets
import sqlite3
import hashlib
import hmac
import json
import time
import unicodedata
from datetime import date, datetime, timedelta
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from urllib.parse import urlencode, urlsplit, urlunsplit
from uuid import UUID

import click
import httpx
import segno
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from dotenv import load_dotenv
from email_validator import EmailNotValidError, validate_email
from flask import Flask, abort, flash, g, jsonify, redirect, render_template, request, send_file, session, url_for
from itsdangerous import BadData
from supabase import ClientOptions, create_client
from supabase_auth.errors import AuthApiError, AuthError, AuthSessionMissingError
import auth_sessions
import card_design
import email_verification
import business_registry
import google_wallet
import insights
import loyalty
import wallet_pass

load_dotenv()


app = Flask(__name__)
JOIN_PATH = "/join/"
app.config.update(
    SECRET_KEY=os.environ.get("FLASK_SECRET_KEY") or secrets.token_hex(32),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE") == "true",
    PERMANENT_SESSION_LIFETIME=timedelta(days=90),
    PRO_SESSION_LIFETIME=timedelta(days=7),
    SESSION_REFRESH_EACH_REQUEST=False,
    MAX_CONTENT_LENGTH=16 * 1024,
    AUTH_CALLBACK_URL=os.environ.get("AUTH_CALLBACK_URL") or "http://127.0.0.1:5001/auth/confirm",
    EMAIL_VERIFICATION_DB=os.environ.get("EMAIL_VERIFICATION_DB") or os.path.join(app.instance_path, "email_verification.sqlite3"),
    AUTH_SESSION_DB=os.environ.get("AUTH_SESSION_DB"),
    LOYALTY_DB=os.environ.get("LOYALTY_DB") or os.path.join(app.instance_path, "loyalty.sqlite3"),
    PRO_CONTACT_EMAIL=os.environ.get("PRO_CONTACT_EMAIL", "").strip(),
    WALLET_PASS_CERTIFICATE=os.environ.get("WALLET_PASS_CERTIFICATE"),
    WALLET_PASS_PASSWORD=os.environ.get("WALLET_PASS_PASSWORD"),
    WALLET_WWDR_CERTIFICATE=os.environ.get("WALLET_WWDR_CERTIFICATE"),
    WALLET_APPLE_BADGE_FILE=os.environ.get("WALLET_APPLE_BADGE_FILE"),
    WALLET_GOOGLE_ISSUER_ID=os.environ.get("WALLET_GOOGLE_ISSUER_ID", "").strip(),
    WALLET_GOOGLE_SERVICE_ACCOUNT_FILE=os.environ.get("WALLET_GOOGLE_SERVICE_ACCOUNT_FILE"),
    WALLET_GOOGLE_CUSTOMERS_ENABLED=os.environ.get("WALLET_GOOGLE_CUSTOMERS_ENABLED") == "true",
)


@app.errorhandler(RuntimeError)
def service_unavailable(error):
    app.logger.error("Service unavailable", exc_info=error)
    return render_template("email_auth.html", title="Service unavailable",
                           message="Please try again later.", back="landing"), 503


@app.errorhandler(auth_sessions.AuthenticationUnavailable)
def authentication_unavailable(_error):
    message = "We couldn’t verify your session right now. Please try again in a moment."
    if request.endpoint in {"loyalty_scan", "pro_stamp", "loyalty_card"}:
        body = jsonify(error=message)
    else:
        body = render_template("email_auth.html", title="Sign-in unavailable",
                               message=message, back="landing")
    return body, 503, {"Cache-Control": "private, no-store", "Retry-After": "3"}


def auth_settings():
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_PUBLISHABLE_KEY")
    if not url or not key:
        raise RuntimeError("Email login is temporarily unavailable. Please try again later.")
    return url.rstrip("/"), key


def auth_client():
    url, key = auth_settings()
    # A separate client per request prevents sharing authentication between users.
    return create_client(url, key, options=ClientOptions(
        auto_refresh_token=False, persist_session=False, httpx_client=auth_http(),
    )).auth


def auth_http():
    if "auth_http" not in g:
        g.auth_http = httpx.Client(timeout=5)
    return g.auth_http


@app.teardown_appcontext
def close_auth_http(_error):
    client = g.pop("auth_http", None)
    if client:
        client.close()


@app.before_request
def protect_forms():
    if request.method == "POST" and request.endpoint in {"pro_dashboard", "pro_card"}:
        request.max_content_length = 2 * card_design.IMAGE_LIMIT + 16 * 1024
    session.setdefault("csrf_token", secrets.token_urlsafe(32))
    if request.method == "POST" and not secrets.compare_digest(
        session["csrf_token"], request.form.get("csrf_token", "")
    ):
        abort(400)


@app.after_request
def protect_auth_responses(response):
    if request.endpoint in {"login", "register", "pro_login", "pro_register", "pro_settings", "account", "customer_settings",
                            "confirm_email", "join_program", "join_offer", "forgot_password", "reset_password"}:
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
    return response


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


def normalized_email(value):
    try:
        return validate_email(value, check_deliverability=False).normalized.lower()
    except EmailNotValidError:
        raise ValueError("Enter a valid email address.") from None


def login_rate_limited(email=None):
    now = int(time.time())
    with email_verification.database(app.config["EMAIL_VERIFICATION_DB"]) as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS login_limits (bucket TEXT PRIMARY KEY, started INTEGER NOT NULL, attempts INTEGER NOT NULL)")
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("DELETE FROM login_limits WHERE started <= ?", (now - 600,))
        # Limit account enumeration across browser sessions, without storing raw IPs.
        limits = [("ip", request.remote_addr or "unknown", 20)]
        if email:
            limits.insert(0, ("email", email, 5))
        for kind, value, maximum in limits:
            bucket = hmac.new(app.secret_key.encode(), (kind + value).encode(), hashlib.sha256).hexdigest()
            row = connection.execute("SELECT * FROM login_limits WHERE bucket = ?", (bucket,)).fetchone()
            if row and row["attempts"] >= maximum:
                return True
            connection.execute("INSERT OR REPLACE INTO login_limits VALUES (?, ?, ?)",
                               (bucket, row["started"] if row else now, row["attempts"] + 1 if row else 1))
    return False


@app.get("/")
def landing():
    return render_template("landing.html", contact_email=app.config["PRO_CONTACT_EMAIL"])


def enrollment_url(code):
    callback = urlsplit(app.config["AUTH_CALLBACK_URL"])
    return urlunsplit((callback.scheme, callback.netloc, JOIN_PATH + code, "", ""))


def enrollment_payload(value):
    if value.startswith(loyalty.QR_PREFIX):
        return value
    try:
        path = urlsplit(value).path
    except ValueError:
        return ""
    if not path.startswith(JOIN_PATH):
        return ""
    code = path.removeprefix(JOIN_PATH)
    if re.fullmatch(loyalty.PROGRAM_CODE_PATTERN, code) and value == enrollment_url(code):
        return loyalty.QR_PREFIX + code
    return ""


def direct_checkout_offer(shop):
    offers = shop["offers"]
    if len(offers) == 1 and (not offers[0]["relaunched"] or offers[0]["enrolled"]):
        return offers[0]
    return None


@app.route(JOIN_PATH + "<code>", methods=["GET", "POST"])
def join_program(code):
    user = authenticated_user()
    # Forms already open at the original address still submit to their original offer.
    if request.method == "POST":
        return offer_signup(code, user)
    shop = loyalty.counter_shop(app.config["LOYALTY_DB"], code, user.id if user else None)
    if shop is None:
        return offer_signup(code, user)
    mode = "login" if request.args.get("mode") == "login" else None
    if offer := direct_checkout_offer(shop):
        return redirect(url_for("join_offer", code=offer["code"], mode=mode))
    for offer in shop["offers"]:
        offer["appearance"] = card_appearance(offer)
    return render_template("shop_offers.html", shop=shop, signed_in=bool(user), mode=mode)


@app.route(JOIN_PATH + "offer/<code>", methods=["GET", "POST"])
def join_offer(code):
    return offer_signup(code, authenticated_user())


def offer_signup(code, user):
    path = app.config["LOYALTY_DB"]
    program = loyalty.public_program(path, code)
    if program is None:
        abort(404)
    if program["enrollment_closed"] and not (user and loyalty.has_active_card(path, user.id, code)):
        return render_template("email_auth.html", title=program["name"],
                               message="Sign-ups for this card are closed.",
                               back="home" if user else "login", back_label="View your cards" if user else "Log in"), 410
    return email_form(register=request.args.get("mode") != "login", join=program, join_user=user)


@app.route("/home")
def home():
    user = authenticated_user()
    if not user:
        return redirect(url_for("login"))
    if not customer_profile_complete(user):
        return redirect(url_for("account"))
    path = app.config["LOYALTY_DB"]
    initial_card = None
    join_unavailable = False
    if pending_code := session.get("join_code"):
        card = loyalty.enroll(path, user.id, loyalty.QR_PREFIX + pending_code)
        session.pop("join_code", None)
        if card:
            initial_card = card["id"]
        else:
            join_unavailable = True
    cards = [with_card_urls(card) for card in loyalty.cards_for(path, user.id)]
    return render_template(
        "home.html", display_name=user_display_name(user),
        initial_card=initial_card, join_unavailable=join_unavailable,
        cards=[card for card in cards if not card["archived_at"]],
        archived_cards=[card for card in cards if card["archived_at"]],
    ), {"Cache-Control": "private, no-store"}


@app.route("/pro", methods=["GET", "POST"])
@app.route("/pro/card", methods=["GET", "POST"], endpoint="pro_card")
def pro_dashboard():
    user = authenticated_user(pro=True)
    if not user:
        return redirect(url_for("pro_login"))
    path = app.config["LOYALTY_DB"]
    if registration := session.get("verified_pro_registration"):
        loyalty.save_merchant_profile(path, user.id, registration["email"], registration["establishment"])
        session.pop("verified_pro_registration", None)
    primary = loyalty.merchant_program(path, user.id)
    profile = loyalty.merchant_profile(path, user.id)
    ready = bool(profile and profile["email"])
    if request.method == "GET" and request.endpoint == "pro_dashboard" and ready and primary:
        return render_template("pro_dashboard.html", program=primary, profile=profile), {
            "Cache-Control": "private, no-store",
        }
    editor = request.endpoint == "pro_card"
    selected_code = request.args.get("card") if editor else None
    copy_code = request.args.get("copy") if editor else None
    new = editor and (request.args.get("new") == "1" or copy_code is not None)
    if selected_code is not None and new:
        abort(400)
    source = loyalty.merchant_program(path, user.id, copy_code) if copy_code is not None else None
    if copy_code is not None and (source is None or not source["enrollment_closed"]):
        abort(404)
    program = primary
    if selected_code is not None:
        program = loyalty.merchant_program(path, user.id, selected_code)
        if program is None:
            abort(404)
    if new:
        program = None
    if ready and program and program["enrollment_closed"]:
        return closed_card_view(program, save_blocked=request.method == "POST")
    establishment = profile["establishment"] if profile else None
    suggested_name = (establishment["trade_name"] or establishment["name"])[:80] if establishment and not primary else ""
    design_card = program or source
    settings = {"name": design_card["name"] if design_card else suggested_name,
                "stamp_goal": design_card["stamp_goal"] if design_card else loyalty.DEFAULT_STAMP_GOAL,
                "reward": design_card["reward"] if design_card else "",
                "appearance": card_appearance(design_card)}
    settings.update({field: (program[field] or "") if program else "" for field in loyalty.OFFER_DATE_KEYS})
    save_url = url_for("pro_card", card=selected_code, copy=copy_code, new="1" if new and not source else None)
    page = {"program": program, "source": source, "profile": profile, "ready": ready, "settings": settings,
            "max_stamp_goal": loyalty.MAX_STAMP_GOAL, "wallet_ready": wallet_pass.configured(app.config),
            "google_wallet_ready": google_wallet.configured(app.config),
            "terms_locked_message": loyalty.OFFER_TERMS_LOCKED_MESSAGE,
            "image_limit_mb": card_design.IMAGE_LIMIT_MB, "save_url": save_url, "has_offers": bool(primary)}
    if request.method == "GET":
        return render_template("pro.html", **page)
    if not ready:
        return redirect(url_for("pro_register"), code=303)
    name = request.form.get("business_name", settings["name"]).strip()
    reward = request.form.get("reward", settings["reward"]).strip()
    dates = {field: request.form.get(field, settings[field]).strip() or None for field in loyalty.OFFER_DATE_KEYS}
    settings.update({field: value or "" for field, value in dates.items()})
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
    colors, images = {}, {}
    try:
        for field in ("background", "stamp_color"):
            if field in request.form:
                colors[field] = card_design.color(request.form[field])
        for kind in card_design.ARTWORK_SIZES:
            if upload := request.files.get(kind):
                images[kind] = card_design.artwork(upload, kind)
            elif request.form.get(f"remove_{kind}") == "1":
                images[kind] = None
        saved = loyalty.save_merchant_program(path, user.id, name, goal, reward, design=colors, images=images,
                                              code=selected_code, new=new, copy_code=copy_code, **dates)
    except loyalty.OfferClosedError:
        return closed_card_view(loyalty.merchant_program(path, user.id, selected_code), save_blocked=True)
    except loyalty.OfferDeadlineError as exc:
        return render_template("pro.html", **page, field=exc.field, error=str(exc)), 400
    except ValueError as exc:
        if program and program["terms_locked"]:
            settings.update(stamp_goal=program["stamp_goal"], reward=program["reward"])
        return render_template("pro.html", **page, error=str(exc)), 400
    if saved is None:
        abort(404)
    flash("New offer published." if source else "Loyalty card saved.")
    return redirect(url_for("pro_cards") if new or not primary else save_url, code=303)


def closed_card_view(program, *, save_blocked=False):
    wallet_card = {**program, "appearance": card_appearance(program)}
    page = render_template("pro_card_view.html", program=program, wallet_card=wallet_card, save_blocked=save_blocked)
    return page, (409 if save_blocked else 200), {"Cache-Control": "private, no-store"}


@app.get("/pro/cards")
def pro_cards():
    user = authenticated_user(pro=True)
    if not user:
        return redirect(url_for("pro_login"))
    path = app.config["LOYALTY_DB"]
    profile = loyalty.merchant_profile(path, user.id)
    ready = bool(profile and profile["email"])
    offers = loyalty.merchant_offers(path, user.id)
    if not ready and not offers:
        return redirect(url_for("pro_dashboard"))
    for offer in offers:
        offer["appearance"] = card_appearance(offer)
    return render_template("pro_cards.html", offers=offers, ready=ready), {"Cache-Control": "private, no-store"}


@app.post("/pro/cards/<code>/enrollment")
def pro_card_enrollment(code):
    user = authenticated_user(pro=True)
    if not user:
        return redirect(url_for("pro_login"), code=303)
    path = app.config["LOYALTY_DB"]
    profile = loyalty.merchant_profile(path, user.id)
    if not profile or not profile["email"]:
        return redirect(url_for("pro_dashboard"), code=303)
    if request.form.get("state") != "closed":
        abort(400)
    if not loyalty.close_offer(path, user.id, code):
        abort(404)
    flash("Card closed to new sign-ups.")
    return redirect(url_for("pro_cards"), code=303)


@app.route("/pro/settings", methods=["GET", "POST"])
def pro_settings():
    user = authenticated_user(pro=True)
    if not user:
        return redirect(url_for("pro_login"))
    path = app.config["LOYALTY_DB"]
    profile = loyalty.merchant_profile(path, user.id)
    if not profile or not profile["email"]:
        return redirect(url_for("pro_register"))

    email = verified_email(user)
    if profile["email"] != email:
        loyalty.update_merchant_email(path, user.id, profile["email"], email)
    pending = session.get("email_auth") or {}
    pending_email = None
    if pending.get("email_change_owner") == user.id:
        if pending["expires"] <= time.time():
            session.pop("email_auth", None)
        elif pending["email"] != email:
            pending_email = pending["email"]
    submitted_email, error, status = "", None, 200
    if request.method == "POST" and request.form.get("action") not in {"google", "password"}:
        submitted_email = request.form.get("email", "").strip()
        try:
            new_email = normalized_email(submitted_email)
            if new_email == email:
                raise ValueError("Enter a different email address.")
            if login_rate_limited(new_email):
                return render_settings(user, pro=True, profile=profile, email=email, pending_email=pending_email,
                                       submitted_email=submitted_email[:254],
                                       error="Too many attempts. Please try again in 10 minutes.", status=429)
            verifier = secrets.token_urlsafe(48)
            request_pro_email_change(g.access_token, new_email, verifier)
            session["email_auth"] = {
                "email": new_email, "verifier": verifier, "pro": True, "establishment": None,
                "expires": int(time.time()) + 3600, "email_change_owner": user.id,
            }
            return redirect(url_for("pro_settings"), code=303)
        except ValueError as exc:
            error, status = str(exc), 400
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 429:
                error, status = "Too many email requests. Please try again later.", 429
            else:
                error, status = "Unable to send confirmation. Try again or use a different address.", 502
        except (RuntimeError, httpx.HTTPError):
            error, status = "Unable to send confirmation. Please try again later.", 502
    return render_settings(user, pro=True, profile=profile, email=email, pending_email=pending_email,
                           submitted_email=submitted_email[:254], error=error, status=status)


@app.get("/pro/qr.png")
def pro_qr():
    user = authenticated_user(pro=True)
    if not user:
        return redirect(url_for("pro_login"))
    program = loyalty.merchant_program(app.config["LOYALTY_DB"], user.id)
    if program is None:
        abort(404)
    return qr_response(enrollment_url(program["code"]), "sogra-qr.png")


@app.post("/pro/stamps")
def pro_stamp():
    user = authenticated_user(pro=True)
    if not user:
        return jsonify(error="Sign in to SOGRA Pro to add a stamp."), 401
    payload = request.form.get("qr", "").strip()
    path = app.config["LOYALTY_DB"]
    if payload.startswith(loyalty.REWARD_QR_PREFIX):
        result = loyalty.redeem_reward(path, user.id, payload)
        if result is None:
            return jsonify(error="Scan a reward QR code for your loyalty program."), 404
        sync_google_wallet_after_scan(result.pop("card_id"))
        if result.get("expired"):
            return jsonify(error="The deadline to claim this reward has passed."), 410
        return jsonify(kind="reward", **result)
    scan_id = request.form.get("scan_id", "")
    if not re.fullmatch(r"[0-9a-f]{32}", scan_id):
        return jsonify(error="This scan could not be saved. Start a new scan."), 400
    card = loyalty.stamp_member_card(path, user.id, payload, scan_id)
    if card is None:
        return jsonify(error="Scan a customer card for your loyalty program."), 404
    sync_google_wallet_after_scan(card["id"])
    if card.get("expired"):
        return jsonify(error="The deadline to collect stamps for this card has passed."), 410
    return jsonify(card_name=card["name"], stamps=card["stamps"], stamp_goal=card["stamp_goal"], added=card["added"])


@app.get("/pro/rewards")
def pro_rewards():
    user = authenticated_user(pro=True)
    if not user:
        return redirect(url_for("pro_login"))
    path = app.config["LOYALTY_DB"]
    if loyalty.merchant_program(path, user.id) is None:
        return redirect(url_for("pro_dashboard"))
    today = date.fromisoformat(loyalty.shop_today())
    try:
        selected = date.fromisoformat(request.args.get("date", today.isoformat()))
        if not 2000 <= selected.year < 9999:
            raise ValueError
    except ValueError:
        selected = today
    period = "month" if request.args.get("period") == "month" else "week"
    days = None
    if "days" in request.args or not {"period", "date"}.intersection(request.args):
        requested_days = request.args.get("days", type=int)
        days = requested_days if requested_days in insights.DAY_RANGES else 30
        selected = min(selected, today)
    return render_template(
        "pro_rewards.html", period=period, selected=selected, today=today, days=days, day_ranges=insights.DAY_RANGES,
        **insights.report(path, user.id, selected, period, today, days=days),
    ), {"Cache-Control": "private, no-store"}


@app.get("/pro/wallet-test.pkpass")
def pro_wallet_test():
    user = authenticated_user(pro=True)
    if not user:
        return redirect(url_for("pro_login"))
    program = loyalty.merchant_program(app.config["LOYALTY_DB"], user.id, request.args.get("card"))
    if program is None:
        abort(404)
    serial = "preview-" + hashlib.sha256(program["code"].encode()).hexdigest()[:32]
    return wallet_response({**program, "id": serial}, test=True)


@app.post("/pro/google-wallet-test")
def pro_google_wallet_test():
    user = authenticated_user(pro=True)
    if not user:
        return redirect(url_for("pro_login"), code=303)
    if not google_wallet.configured(app.config):
        abort(404)
    program = loyalty.merchant_program(app.config["LOYALTY_DB"], user.id, request.args.get("card"))
    if program is None:
        abort(404)
    card = {**program, "id": "test", "program_code": program["code"], "program_name": program["name"]}
    try:
        with httpx.Client(timeout=5) as http:
            wallet = google_wallet.GoogleWallet(app.config, http)
            return google_wallet_redirect(wallet, wallet.sync_card(card, google_wallet_images(card), test=True))
    except google_wallet.GoogleWalletError as error:
        app.logger.warning("Google Wallet test pass unavailable: %s", error)
        abort(503, description="Google Wallet couldn’t prepare this test pass. Try again shortly.")


@app.get("/preview/pro")
def preview_pro():
    if not app.debug:
        abort(404)
    if request.args.get("setup") == "1":
        return render_template("pro.html", program=None, preview=True)
    return render_template("pro.html", program=loyalty.DEMO_CARD, preview=True,
                           settings={**loyalty.DEMO_CARD, "appearance": card_appearance(None)},
                           max_stamp_goal=loyalty.MAX_STAMP_GOAL, image_limit_mb=card_design.IMAGE_LIMIT_MB)


@app.get("/loyalty/stamps/<int:goal>.png")
def loyalty_stamp_strip(goal):
    if not 1 <= goal <= loyalty.MAX_STAMP_GOAL:
        abort(404)
    return send_file(BytesIO(wallet_pass.stamp_strip(goal, 2)), mimetype="image/png", max_age=3600)


def card_appearance(program):
    program = program or {}
    background = program.get("background") or card_design.DEFAULT_BACKGROUND
    stamp_color = program.get("stamp_color") or card_design.DEFAULT_STAMP_COLOR
    appearance = {
        "background": background, "foreground": card_design.foreground(background),
        "stamp_color": stamp_color, "stamp_background": card_design.foreground(stamp_color),
    }
    for kind in card_design.ARTWORK_SIZES:
        version = program.get(f"{kind}_version")
        if not version:
            appearance[kind] = ""
        elif program.get("archived_at"):
            appearance[kind] = url_for("loyalty_archived_artwork", card_id=UUID(hex=program["id"]),
                                       kind=kind, version=version)
        else:
            appearance[kind] = url_for("loyalty_artwork", code=program.get("program_code") or program["code"],
                                       kind=kind, version=version)
    return appearance


@app.get("/loyalty/artwork/<code>/<kind>/<version>.png")
def loyalty_artwork(code, kind, version):
    if (kind not in card_design.ARTWORK_SIZES or not re.fullmatch(loyalty.PROGRAM_CODE_PATTERN, code)
            or not re.fullmatch(r"[a-f0-9]{20}", version)):
        abort(404)
    artwork = loyalty.program_artwork(app.config["LOYALTY_DB"], code)
    if artwork.get(f"{kind}_version") != version or not artwork.get(kind):
        abort(404)
    data = artwork[kind]
    if request.args.get("wallet") == "google":
        data = google_wallet.prepare_image(data, kind)
        version = f"google-{version}"
    return send_file(BytesIO(data), mimetype="image/png", max_age=3600, etag=version)


def with_card_urls(card):
    card["appearance"] = card_appearance(card)
    card_id = UUID(hex=card["id"])
    archived = bool(card["archived_at"])
    reward_ready = bool(card.pop("reward_code")) and not archived
    card["details_url"] = url_for("loyalty_card", card_id=card_id)
    card["qr_url"] = url_for("loyalty_member_qr", card_id=card_id) if not archived and not reward_ready else None
    card["reward_qr_url"] = url_for("loyalty_reward_qr", card_id=card_id) if reward_ready else None
    card["wallet_url"] = (
        url_for("loyalty_wallet", card_id=card_id) if not archived and wallet_pass.configured(app.config) else None
    )
    card["google_wallet_url"] = (
        url_for("loyalty_google_wallet", card_id=card_id) if not archived and google_wallet_customers_enabled() else None
    )
    return card


@app.post("/loyalty/scan")
def loyalty_scan():
    user = authenticated_user()
    if not user:
        return jsonify(error="Your session has expired. Sign in again to add a card."), 401
    if not customer_profile_complete(user):
        return jsonify(error="Complete your profile before adding a card."), 403
    payload = enrollment_payload(request.form.get("qr", "").strip())
    path = app.config["LOYALTY_DB"]
    code = payload.removeprefix(loyalty.QR_PREFIX)
    shop = loyalty.counter_shop(path, code, user.id)
    if shop is not None:
        if not (offer := direct_checkout_offer(shop)):
            return jsonify(shop_url=url_for("join_program", code=code))
        payload = loyalty.QR_PREFIX + offer["code"]
    card = loyalty.enroll(path, user.id, payload)
    if card is None:
        return jsonify(error="This QR code does not match a SOGRA loyalty program."), 400
    return jsonify(with_card_urls(card))


@app.get("/loyalty/cards/<uuid:card_id>")
def loyalty_card(card_id):
    user = authenticated_user()
    if not user:
        return jsonify(error="Sign in again to view your card."), 401
    path = app.config["LOYALTY_DB"]
    card = loyalty.owned_card(path, user.id, card_id.hex)
    if card is None:
        abort(404)
    if card["archived_at"]:
        next_card = loyalty.replacement_card(path, user.id, card_id.hex)
        if next_card:
            card["next_card"] = with_card_urls(next_card)
    return jsonify(with_card_urls(card)), {"Cache-Control": "private, no-store"}


@app.get("/loyalty/cards/<uuid:card_id>/artwork/<kind>/<version>.png")
def loyalty_archived_artwork(card_id, kind, version):
    if kind not in card_design.ARTWORK_SIZES or not re.fullmatch(r"[a-f0-9]{20}", version):
        abort(404)
    user = authenticated_user()
    if not user:
        abort(404)
    image = loyalty.archived_card_artwork(app.config["LOYALTY_DB"], user.id, card_id.hex, kind, version)
    if image is None:
        abort(404)
    response = send_file(BytesIO(image), mimetype="image/png")
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.get("/loyalty/cards/<uuid:card_id>/qr.png")
def loyalty_member_qr(card_id):
    user = authenticated_user()
    card = loyalty.owned_card(app.config["LOYALTY_DB"], user.id, card_id.hex) if user else None
    if card is None or card["archived_at"] or card["reward_code"]:
        abort(404)
    return qr_response(loyalty.MEMBER_QR_PREFIX + card_id.hex, "sogra-member-qr.png")


@app.get("/loyalty/cards/<uuid:card_id>/reward.png")
def loyalty_reward_qr(card_id):
    user = authenticated_user()
    card = loyalty.owned_card(app.config["LOYALTY_DB"], user.id, card_id.hex) if user else None
    if card is None or card["archived_at"] or not card["reward_code"]:
        abort(404)
    return qr_response(loyalty.REWARD_QR_PREFIX + card["reward_code"], "sogra-reward-qr.png")


@app.get("/loyalty/cards/<uuid:card_id>.pkpass")
def loyalty_wallet(card_id):
    user = authenticated_user()
    if not user:
        return redirect(url_for("login"))
    card = loyalty.owned_card(app.config["LOYALTY_DB"], user.id, card_id.hex)
    if card is None or card["archived_at"]:
        abort(404)
    return wallet_response(card)


def apple_wallet_badge_path():
    configured_badge = app.config["WALLET_APPLE_BADGE_FILE"]
    if configured_badge and wallet_pass.configured(app.config):
        path = Path(configured_badge).expanduser().resolve()
        if path.is_file():
            return path
    return None


@app.template_global()
def apple_wallet_badge_url():
    return url_for("apple_wallet_badge") if apple_wallet_badge_path() else None


@app.template_filter()
def offer_date(iso_date):
    return date.fromisoformat(iso_date).strftime("%d %b %Y")


@app.get("/wallet/apple-wallet-badge.svg")
def apple_wallet_badge():
    path = apple_wallet_badge_path()
    if path is None:
        abort(404)
    return send_file(path, mimetype="image/svg+xml", max_age=3600)


@app.post("/loyalty/cards/<uuid:card_id>/google-wallet")
def loyalty_google_wallet(card_id):
    if not google_wallet_customers_enabled():
        abort(404)
    user = authenticated_user()
    if not user:
        return redirect(url_for("login"), code=303)
    path = app.config["LOYALTY_DB"]
    if not loyalty.track_google_wallet_card(path, user.id, card_id.hex):
        abort(404)
    try:
        with httpx.Client(timeout=5) as http:
            wallet = google_wallet.GoogleWallet(app.config, http)
            pass_ids = sync_google_wallet_card(card_id.hex, wallet.sync_card)
            if pass_ids is None:
                abort(503, description="Your Google Wallet pass is being updated. Try again shortly.")
            return google_wallet_redirect(wallet, pass_ids)
    except google_wallet.GoogleWalletError as error:
        app.logger.warning("Google Wallet pass unavailable: %s", error)
        abort(503, description="Google Wallet couldn’t prepare your pass. Try again shortly.")


def google_wallet_customers_enabled():
    return app.config["WALLET_GOOGLE_CUSTOMERS_ENABLED"] and google_wallet.configured(app.config)


def google_wallet_redirect(wallet, pass_ids):
    response = redirect(wallet.save_link(*pass_ids), code=303)
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def google_wallet_images(card):
    origin = google_wallet.public_origin(app.config)
    images = {"logo": origin + url_for("static", filename="wallet/google-wallet-logo.png"), "banner": None}
    for kind in card_design.ARTWORK_SIZES:
        if version := card.get(f"{kind}_version"):
            images[kind] = origin + url_for("loyalty_artwork", code=card["program_code"], kind=kind,
                                            version=version, wallet="google")
    return images


def sync_google_wallet_card(card_id, update):
    path = app.config["LOYALTY_DB"]
    card = loyalty.claim_google_wallet_card(path, card_id)
    if card is None:
        return None
    pass_ids = None
    try:
        pass_ids = update(card, google_wallet_images(card))
        return pass_ids
    finally:
        loyalty.finish_google_wallet_sync(path, card, synced=pass_ids is not None)


def sync_google_wallet_after_scan(card_id):
    if not google_wallet.configured(app.config):
        return

    def update(card, images):
        with httpx.Client(timeout=2) as http:
            return google_wallet.GoogleWallet(app.config, http).sync_card(card, images)

    try:
        sync_google_wallet_card(card_id, update)
    except (google_wallet.GoogleWalletError, sqlite3.Error) as error:
        app.logger.warning("Google Wallet update queued for retry: %s", error)


@app.cli.command("sync-google-wallet")
@click.option("--limit", type=click.IntRange(1, 200), default=30, show_default=True)
def sync_google_wallet(limit):
    """Retry pending Google Wallet updates for customers who requested a pass."""
    if not google_wallet.configured(app.config):
        raise click.ClickException("Configure Google Wallet before running the sync.")
    path = app.config["LOYALTY_DB"]
    loyalty.archive_expired_cards(path)
    pending = loyalty.pending_google_wallet_cards(path, limit)
    if not pending:
        return
    with app.test_request_context(), httpx.Client(timeout=5) as http:
        try:
            wallet = google_wallet.GoogleWallet(app.config, http)
        except google_wallet.GoogleWalletError as error:
            raise click.ClickException(str(error)) from error
        synced = failed = 0
        for card_id in pending:
            try:
                if sync_google_wallet_card(card_id, wallet.sync_card):
                    synced += 1
            except google_wallet.GoogleWalletError as error:
                failed += 1
                click.echo(str(error), err=True)
        click.echo(f"Updated {synced} Google Wallet passes.")
        if failed:
            raise click.ClickException(f"{failed} passes remain queued for retry.")


@app.cli.command("maintain-offers")
@click.option("--send-notices", is_flag=True, help="Send reminders to customers with a deadline in the next seven days.")
@click.option("--limit", type=click.IntRange(1, 200), default=50, show_default=True)
def maintain_offers(send_notices, limit):
    """Archive expired loyalty cards and optionally send offer deadline reminders."""
    path = app.config["LOYALTY_DB"]
    archived = loyalty.archive_expired_cards(path)
    click.echo(f"Archived {archived} ended cards.")
    if not send_notices:
        return
    if not all(os.environ.get(key) for key in ("SUPABASE_URL", "SUPABASE_SECRET_KEY", "SENDGRID_API_KEY", "EMAIL_FROM")):
        raise click.ClickException("Configure the server-only Supabase and SendGrid credentials for offer reminders.")

    from account_recovery import admin_client

    admin = admin_client()
    callback = urlsplit(app.config["AUTH_CALLBACK_URL"])
    home_url = urlunsplit((callback.scheme, callback.netloc, "/home", "", ""))
    sent = 0
    for _ in range(limit):
        notice = loyalty.claim_offer_notice(path)
        if notice is None:
            break
        try:
            try:
                user = admin.get_user_by_id(notice["user_id"]).user
            except AuthApiError as error:
                if error.status != 404 and error.code != "user_not_found":
                    raise
                user = None
            recipient = verified_email(user)
            if not loyalty.offer_notice_is_current(path, notice):
                continue
            if recipient:
                details = json.loads(notice["registry_details"] or "{}")
                shop = details.get("trade_name") or details.get("name") or notice["name"]
                stamp_day = offer_date(notice["stamp_ends_on"])
                reward_day = offer_date(notice["reward_ends_on"])
                action = (f"You can claim your earned reward through {reward_day}." if notice["kind"] == "reward"
                          else f"You can collect stamps through {stamp_day}. If you earn the reward, claim it through {reward_day}.")
                email_verification.send_message(
                    recipient, f"Deadline for your {notice['name']} loyalty card",
                    f"Your loyalty offer at {shop} is ending.\n\n{action} All dates use Paris time.\n\n"
                    f"Open your SOGRA card: {home_url}",
                )
                sent += 1
            loyalty.finish_offer_notice(path, notice)
        except (AuthError, httpx.HTTPError, RuntimeError) as error:
            raise click.ClickException(f"Sent {sent} reminders. Delivery is unavailable and will be retried.") from error
    click.echo(f"Sent {sent} offer reminders.")


def wallet_response(card, *, test=False):
    if not wallet_pass.configured(app.config):
        abort(503, description="Apple Wallet is not configured yet.")
    try:
        artwork = loyalty.program_artwork(app.config["LOYALTY_DB"], card.get("program_code") or card.get("code"))
        card = {**card, "appearance": card_appearance(card), "artwork": artwork}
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
    code = loyalty.program_qr(app.config["LOYALTY_DB"], slug, name).removeprefix(loyalty.QR_PREFIX)
    payload = enrollment_url(code)
    if output:
        segno.make(payload, micro=False).save(str(output), kind="png", scale=10)
    click.echo(payload)


def valid_program_name(name):
    return 1 <= len(name) <= 80 and not any(unicodedata.category(c).startswith("C") for c in name)


def verified_email(user):
    if user and user.email and user.email_confirmed_at:
        return user.email.lower()
    return None


def auth_session_path():
    return app.config["AUTH_SESSION_DB"] or Path(
        app.config["EMAIL_VERIFICATION_DB"],
    ).with_name("auth_sessions.sqlite3")


def create_auth_session(access_token, refresh_token, *, pro=False, session_id=None):
    now = int(time.time())
    pro_expiry = now + int(app.config["PRO_SESSION_LIFETIME"].total_seconds())
    expiry = pro_expiry if pro else now + int(app.permanent_session_lifetime.total_seconds())
    return auth_sessions.create(
        auth_session_path(), access_token, refresh_token, expires_at=expiry,
        pro_expires_at=pro_expiry, session_id=session_id,
    )


def session_key(pro):
    return "pro_auth_session_id" if pro else "customer_auth_session_id"


def token_sign_in_method(token):
    # This is display information from an access token already checked by Supabase.
    try:
        payload = token.split(".")[1]
        methods = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))).get("amr") or []
        method = methods[0]["method"] if methods else None
    except (ValueError, KeyError, IndexError, TypeError):
        return None
    return {"oauth": "google", "password": "password", "otp": "email", "magiclink": "email"}.get(method)


def legacy_browser_session_id():
    session_id = session.get("auth_session_id")
    if session_id:
        return session_id
    access_token = session.get("access_token")
    refresh_token = session.get("refresh_token")
    if not (access_token and refresh_token):
        return None
    # Apply the previous one-hour cookie limit before accepting a legacy session.
    signer = app.session_interface.get_signing_serializer(app)
    try:
        signer.loads(request.cookies[app.config["SESSION_COOKIE_NAME"]], max_age=3600)
    except (BadData, KeyError):
        session.pop("access_token", None)
        session.pop("refresh_token", None)
        session.pop("verified_pro_registration", None)
        return None
    legacy_id = "legacy-" + hmac.new(app.secret_key.encode(), refresh_token.encode(), hashlib.sha256).hexdigest()
    session_id = create_auth_session(access_token, refresh_token, session_id=legacy_id)
    session.pop("access_token", None)
    session.pop("refresh_token", None)
    session["auth_session_id"] = session_id
    session.permanent = True
    return session_id


def user_from_access_token(token):
    try:
        response = auth_client().get_user(token)
        return response.user if response else None
    except AuthApiError as error:
        if error.status in (401, 403) or error.code in {"bad_jwt", "session_not_found", "session_expired"}:
            return None
        raise auth_sessions.AuthenticationUnavailable() from None
    except (AuthError, httpx.HTTPError) as error:
        raise auth_sessions.AuthenticationUnavailable() from error


def refresh_tokens(refresh_token):
    try:
        result = auth_client().refresh_session(refresh_token)
    except AuthSessionMissingError:
        return None
    except AuthApiError as error:
        if error.status in (401, 403) or error.code in {
            "refresh_token_not_found", "refresh_token_already_used", "session_not_found",
            "session_expired", "user_not_found", "user_banned",
        }:
            return None
        raise auth_sessions.AuthenticationUnavailable() from None
    except (AuthError, httpx.HTTPError) as error:
        raise auth_sessions.AuthenticationUnavailable() from error
    if not result.session or not result.session.access_token or not result.session.refresh_token:
        raise auth_sessions.AuthenticationUnavailable()
    return result.session.access_token, result.session.refresh_token


def authenticated_user(*, pro=False):
    key = session_key(pro)
    legacy = key not in session
    session_id = legacy_browser_session_id() if legacy else session[key]
    if not session_id:
        return None
    path = auth_session_path()
    record = auth_sessions.get(path, session_id)
    if record and pro and record["pro_expires_at"] <= time.time():
        return None
    if record:
        user = user_from_access_token(record["access_token"])
        if user is None:
            record = auth_sessions.renew(path, record, refresh_tokens)
            user = user_from_access_token(record["access_token"]) if record else None
        if verified_email(user):
            try:
                kind = check_account_type(user, pro=pro)
                if legacy:
                    was_pro = record["expires_at"] == record["pro_expires_at"]
                    if (pro and not was_pro and kind != "pro") or (not pro and was_pro):
                        return None
                if not pro and kind is None:
                    loyalty.register_customer(app.config["LOYALTY_DB"], user.id)
            except loyalty.AccountTypeMismatch:
                return None
            if legacy:
                session.pop("auth_session_id", None)
                session[key] = session_id
            g.access_token = record["access_token"]
            g.sign_in_method = session.get(f"{key}_method") or token_sign_in_method(g.access_token)
            return user
        if record:
            auth_sessions.revoke(path, session_id)
    session.pop("auth_session_id" if legacy else key, None)
    return None


def update_customer_metadata(access_token, changes):
    url, key = auth_settings()
    response = auth_http().put(
        f"{url}/auth/v1/user",
        headers={"apikey": key, "Authorization": f"Bearer {access_token}"},
        json={"data": changes},
    )
    response.raise_for_status()


def user_display_name(user):
    name = (user.user_metadata or {}).get("display_name")
    return name.strip() if isinstance(name, str) else ""


def customer_profile_complete(user):
    metadata = user.user_metadata or {}
    return metadata.get("customer_profile_completed") is True or bool(
        user_display_name(user) and metadata.get("city") and metadata.get("city_code")
    )


def check_account_type(user, *, pro):
    kind = loyalty.account_type(app.config["LOYALTY_DB"], user.id)
    if pro and (kind == "customer" or (kind is None and customer_profile_complete(user))):
        raise loyalty.AccountTypeMismatch("customer")
    if not pro and kind == "pro":
        raise loyalty.AccountTypeMismatch("pro")
    return kind


@app.get("/preview/home")
def preview_home():
    if not app.debug:
        abort(404)
    cards = [loyalty.DEMO_CARD] if session.get("loyalty_preview_added") else []
    if request.args.get("stack") == "1":
        sample_qr = url_for("static", filename="brand/preview-qr.png")
        for slug, name, background, stamps, goal, reward in (
            ("maison", "Maison Canelle", "#e8cdb8", 7, 10, "A free pastry"),
            ("epicerie", "Épicerie du Canal", "#e5e9d8", 3, 8, "€5 off your next visit"),
            ("studio", "Studio Tilleul", "#2c3b35", 1, 6, "A free class"),
            ("cafe", "Café des Fleurs", "#302522", 5, 10, "A free coffee"),
        ):
            card = {**loyalty.DEMO_CARD, "id": f"demo-{slug}", "name": name, "background": background,
                    "stamps": stamps, "stamp_goal": goal, "reward": reward, "qr_url": sample_qr}
            cards.append({**card, "appearance": card_appearance(card)})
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
@app.route("/settings", methods=["GET", "POST"], endpoint="customer_settings")
def account():
    user = authenticated_user()
    if not user:
        return redirect(url_for("login"))
    metadata = user.user_metadata or {}
    setup = not customer_profile_complete(user)
    profile = {
        "display_name": user_display_name(user),
        "city": metadata.get("city") or "",
        "city_code": metadata.get("city_code") or "",
        "email": verified_email(user),
    }
    error, status = None, 200
    field_errors = {}
    if request.method == "POST" and (setup or request.form.get("action") not in {"google", "password"}):
        for field in ("display_name", "city", "city_code"):
            profile[field] = request.form.get(field, "").strip()
        try:
            name = " ".join(profile["display_name"].split())
            if not name:
                raise FieldValidationError("display_name", "Enter the name you’d like us to use.")
            if len(name) > 40 or any(unicodedata.category(c).startswith("C") for c in name):
                raise FieldValidationError("display_name", "Enter a display name of up to 40 characters.")
            code = profile["city_code"]
            city = french_cities().get(code) if re.fullmatch(r"[0-9A-Z]{5}", code) else None
            if not city:
                profile["city_code"] = ""
                raise FieldValidationError("city", "Select a city from the list.")
            profile["city"] = city["nom"]
            changes = {
                "display_name": name, "city": profile["city"], "city_code": code,
                "customer_profile_completed": True,
            }
            update_customer_metadata(g.access_token, changes)
            if not setup and request.endpoint == "customer_settings":
                flash("Profile saved.", "success")
                return redirect(url_for("customer_settings"), code=303)
            return redirect(url_for("home"), code=303)
        except FieldValidationError as exc:
            field_errors[exc.field] = str(exc)
            status = 400
        except ValueError as exc:
            error, status = str(exc), 400
        except RuntimeError as exc:
            error, status = str(exc), 503
        except Exception:
            error, status = "Unable to save your account. Please try again.", 502
    if setup:
        return render_template("account.html", profile=profile, error=error, field_errors=field_errors), status
    return render_settings(user, profile=profile, email=profile["email"], error=error,
                           field_errors=field_errors, status=status)


@app.get("/preview/account")
def preview_account():
    if not app.debug:
        abort(404)
    pro = request.args.get("pro") == "1"
    email = "hello@maisoncanelle.example" if pro else "alex@example.com"
    profile = ({"siret": "12345678901234", "establishment": {
        "trade_name": "Maison Canelle", "address": "10 rue des Tilleuls, Paris",
    }} if pro else {"display_name": "Alex", "city": "Paris", "city_code": "75056", "email": email})
    return render_template("settings.html", preview=True, pro=pro, profile=profile, email=email,
                           google_linked=not pro, sign_in_method="password" if pro else "google",
                           has_password=pro)


def pkce_challenge(verifier):
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def request_pro_email_change(access_token, email, verifier):
    url, key = auth_settings()
    response = auth_http().put(
        f"{url}/auth/v1/user",
        headers={"apikey": key, "Authorization": f"Bearer {access_token}"},
        params={"redirect_to": app.config["AUTH_CALLBACK_URL"]},
        json={"email": email, "code_challenge": pkce_challenge(verifier), "code_challenge_method": "s256"},
    )
    response.raise_for_status()


def request_email_link(email, *, register, verifier):
    url, key = auth_settings()
    # The pinned Python SDK's sign_in_with_otp omits the email PKCE challenge.
    return httpx.post(
        f"{url}/auth/v1/otp",
        headers={"apikey": key},
        params={"redirect_to": app.config["AUTH_CALLBACK_URL"]},
        json={
            "email": email,
            "create_user": register,
            "code_challenge": pkce_challenge(verifier),
            "code_challenge_method": "s256",
        },
        timeout=10,
    )


def request_password_email(email, verifier, *, password=None):
    url, key = auth_settings()
    details = {"email": email, "code_challenge": pkce_challenge(verifier), "code_challenge_method": "s256"}
    endpoint = "recover" if password is None else "signup"
    if password is not None:
        details["password"] = password
    response = auth_http().post(
        f"{url}/auth/v1/{endpoint}", headers={"apikey": key},
        params={"redirect_to": app.config["AUTH_CALLBACK_URL"]}, json=details,
    )
    response.raise_for_status()


def google_authorize_url(verifier, *, login_hint=None):
    url, key = auth_settings()
    settings = auth_http().get(f"{url}/auth/v1/settings", headers={"apikey": key})
    settings.raise_for_status()
    if not settings.json().get("external", {}).get("google"):
        raise RuntimeError("Google sign-in is currently unavailable. Try again later.")
    query = {
        "provider": "google", "redirect_to": app.config["AUTH_CALLBACK_URL"],
        "code_challenge": pkce_challenge(verifier), "code_challenge_method": "s256",
        "prompt": "select_account",
    }
    if login_hint:
        query["login_hint"] = login_hint
    return f"{url}/auth/v1/authorize?{urlencode(query)}"


class FieldValidationError(ValueError):
    def __init__(self, field, message):
        super().__init__(message)
        self.field = field


def new_password():
    password = request.form.get("password", "")
    if len(password) < 8 or len(password.encode("utf-8")) > 72:
        raise FieldValidationError("password", "Use a password of at least 8 characters and at most 72 bytes.")
    if password != request.form.get("confirm_password"):
        raise FieldValidationError("confirm_password", "The passwords don’t match.")
    return password


def google_identity(user):
    return next((identity for identity in getattr(user, "identities", None) or []
                 if identity.provider == "google"), None)


def password_status(user):
    if getattr(user, "identities", None) is None:
        return None
    try:
        url, key = auth_settings()
        response = auth_http().post(
            f"{url}/rest/v1/rpc/sogra_has_password",
            headers={"apikey": key, "Authorization": f"Bearer {g.access_token}"},
            json={},
        )
        response.raise_for_status()
        has_password = response.json()
        return has_password if isinstance(has_password, bool) else None
    except (RuntimeError, ValueError, httpx.HTTPError):
        return None


def update_settings_password(user, *, has_password):
    password = new_password()
    current = request.form.get("current_password", "")
    data = {"password": password}
    if has_password:
        if not current:
            raise FieldValidationError("current_password", "Enter your current password.")
        if len(current.encode("utf-8")) > 72:
            raise FieldValidationError("current_password", "Check your current password.")
        if login_rate_limited(verified_email(user)):
            raise FieldValidationError("current_password", "Too many attempts. Try again in 10 minutes.")
        try:
            proof = auth_client().sign_in_with_password({"email": verified_email(user), "password": current})
        except AuthApiError as error:
            if error.code == "invalid_credentials":
                raise FieldValidationError("current_password", "Your current password is incorrect.") from None
            raise
        if not proof.session or not proof.user or proof.user.id != user.id:
            raise FieldValidationError("current_password", "Your current password is incorrect.")
        data["current_password"] = current
    url, key = auth_settings()
    try:
        response = auth_http().put(
            f"{url}/auth/v1/user", json=data,
            headers={"apikey": key, "Authorization": f"Bearer {g.access_token}"},
        )
        response.raise_for_status()
    finally:
        if has_password:
            try:
                # Close the temporary session used to verify the current password.
                auth_http().post(
                    f"{url}/auth/v1/logout", params={"scope": "local"},
                    headers={"apikey": key, "Authorization": f"Bearer {proof.session.access_token}"},
                )
            except httpx.HTTPError:
                pass


def render_settings(user, *, pro=False, status=200, **page):
    action = request.form.get("action") if request.method == "POST" else None
    back = url_for("pro_settings" if pro else "customer_settings")
    linked = google_identity(user) is not None
    if action == "google" and not linked:
        try:
            verifier = secrets.token_urlsafe(48)
            email = verified_email(user)
            destination = google_authorize_url(verifier, login_hint=email)
            session["email_auth"] = {
                "flow": "link_google", "pro": pro, "email": email, "verifier": verifier,
                "owner": user.id, "session_id": session[session_key(pro)],
                "expires": int(time.time()) + 600,
            }
            return redirect(destination, code=303)
        except (RuntimeError, httpx.HTTPError):
            page["google_error"] = "Google is temporarily unavailable. Please try again."
            status = 503

    has_password = password_status(user)
    if action == "password":
        if has_password is None:
            page["password_error"] = "Password settings are temporarily unavailable."
            status = 503
        else:
            try:
                update_settings_password(user, has_password=has_password)
                flash("Password changed." if has_password else "Password created.", "success")
                return redirect(back, code=303)
            except FieldValidationError as error:
                page.update(password_field=error.field, password_error=str(error))
                status = 400
            except httpx.HTTPStatusError as error:
                if error.response.status_code in {400, 422}:
                    page.update(password_field="password", password_error="Choose a different password or use Forgot password? to reset it.")
                    status = 400
                else:
                    page["password_error"] = "Unable to update your password. Please try again."
                    status = 502
            except (AuthError, httpx.HTTPError, RuntimeError):
                page["password_error"] = "Unable to update your password. Please try again."
                status = 502
    return render_template("settings.html", **page, pro=pro, has_password=has_password,
                           google_linked=linked, sign_in_method=getattr(g, "sign_in_method", None)), status


def complete_login(result, *, pro, join_code=None, establishment=None, change_owner=None, method=None):
    user = result.user
    path = app.config["LOYALTY_DB"]
    try:
        kind = check_account_type(user, pro=pro)
        if not pro and kind is None:
            loyalty.register_customer(path, user.id)
        if pro and establishment:
            profile = loyalty.merchant_profile(path, user.id)
            if not profile or not profile["email"]:
                loyalty.save_merchant_profile(path, user.id, verified_email(user), establishment)
    except sqlite3.OperationalError as error:
        raise auth_sessions.AuthenticationUnavailable() from error
    key = session_key(pro)
    previous = session.get(key)
    pending_recovery = session.get("password_recovery") or {}
    session_id = create_auth_session(result.session.access_token, result.session.refresh_token, pro=pro)
    auth_sessions.revoke(auth_session_path(), previous)
    if pending_recovery.get("pro") == pro:
        auth_sessions.revoke(auth_session_path(), pending_recovery["id"])
        session.pop("password_recovery")
    session.pop("email_auth", None)
    session.permanent = True
    session[key] = session_id
    if method:
        session[f"{key}_method"] = method
    elif not change_owner:
        session.pop(f"{key}_method", None)
    session.pop("verified_pro_registration" if pro else "join_code", None)
    if change_owner:
        flash("Sign-in email updated.", "success")
        return redirect(url_for("pro_settings"))
    if join_code:
        session["join_code"] = join_code
    return redirect(url_for("pro_dashboard" if pro else "home"))


def email_form(*, register=False, pro=False, join=None, join_user=None):
    user = join_user if join else authenticated_user(pro=pro)
    if join and user and request.method in {"GET", "POST"}:
        session["join_code"] = join["code"]
        return redirect(url_for("home"), code=303)
    current_customer = user if register and not pro and not join else None
    if current_customer:
        user = None
    email = verified_email(user) if user else request.form.get("email", "").strip()
    registering_pro = pro and register
    path = app.config["LOYALTY_DB"]
    profile = loyalty.merchant_profile(path, user.id) if user and registering_pro else None
    destination = "pro_dashboard" if pro else "home"
    if user and not join and (not registering_pro or (profile and profile["email"])):
        return redirect(url_for(destination))
    siret = profile["siret"] if profile else request.form.get("siret", "").strip()
    page = {
        "pro": pro, "register": register, "signed_in": bool(user), "email": email[:254],
        "siret": siret[:32], "siret_locked": bool(profile), "contact_email": app.config["PRO_CONTACT_EMAIL"],
        "join": join, "join_endpoint": "join_offer" if join and join["merchant_offer"] else "join_program",
        "password_auth": True, "registering_another_account": bool(current_customer),
    }
    error, status = None, 200
    if request.method == "POST":
        google = request.form.get("action") == "google"
        use_password = not google and ("password" in request.form or request.form.get("action") == "password")
        try:
            email = None if google and not user else normalized_email(email)
            if current_customer and email == verified_email(current_customer):
                raise ValueError("This is your current sign-in email. Use a different address to register.")
            if login_rate_limited(email):
                return render_template("email_auth.html", **page,
                                       error="Too many attempts. Please try again in 10 minutes."), 429
            establishment = business_registry.verify_siret(siret) if registering_pro else None
            if user:
                loyalty.save_merchant_profile(path, user.id, email, establishment)
                return redirect(url_for(destination), code=303)

            verifier = secrets.token_urlsafe(48)
            pending = {
                "email": email, "verifier": verifier, "pro": pro, "register": register,
                "establishment": establishment, "expires": int(time.time()) + 3600,
                "join_code": join["code"] if join else None,
            }
            if current_customer:
                pending["current_customer_id"] = current_customer.id
            if google:
                authorize_url = google_authorize_url(verifier)
                session["email_auth"] = {**pending, "flow": "google"}
                return redirect(authorize_url, code=303)
            if use_password:
                if register:
                    request_password_email(email, verifier, password=new_password())
                    session.permanent = True
                    session["email_auth"] = {**pending, "flow": "signup"}
                    return render_template("email_auth.html", **page, sent=True, confirmation=True,
                                           establishment=establishment)
                password = request.form.get("password", "")
                if not password or len(password.encode("utf-8")) > 72:
                    raise ValueError("Enter your password.")
                result = auth_client().sign_in_with_password({"email": email, "password": password})
                if not result.session or verified_email(result.user) != email:
                    return render_template("email_auth.html", **page,
                                           error="Check your email to confirm your account before signing in."), 401
                return complete_login(result, pro=pro, join_code=pending["join_code"], method="password")

            response = request_email_link(email, register=register, verifier=verifier)
            if not response.is_success:
                try:
                    code = response.json().get("error_code")
                except (ValueError, AttributeError):
                    code = None
                if response.status_code == 429:
                    return render_template("email_auth.html", **page,
                                           error="Too many email requests. Please try again later."), 429
                if register or code not in {"otp_disabled", "user_not_found"}:
                    response.raise_for_status()
            session.permanent = True
            session["email_auth"] = pending
            return render_template("email_auth.html", **page, sent=True, establishment=establishment)
        except ValueError as exc:
            error, status = str(exc), 400
        except RuntimeError as exc:
            error, status = str(exc), 503
        except AuthApiError as exc:
            if exc.status == 429:
                error, status = "Too many sign-in attempts. Please try again later.", 429
            elif exc.code == "email_not_confirmed":
                error, status = "Check your email to confirm your account before signing in.", 401
            elif exc.status in {400, 401, 403, 422}:
                error, status = "Check your email address and password.", 401
            else:
                error, status = "Unable to sign in. Please try again later.", 502
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 429:
                error, status = "Too many email requests. Please try again later.", 429
            elif use_password and register and exc.response.status_code in {400, 422}:
                error, status = "Unable to create the account. Check your email and choose a stronger password.", 400
            else:
                error, status = "Unable to send a link. Please try again later." if not google else "Google sign-in is temporarily unavailable.", 502
        except httpx.HTTPError:
            error, status = ("Unable to sign in. Please try again later." if google or (use_password and not register)
                             else "Unable to send a link. Please try again later."), 502
    return render_template("email_auth.html", **page, error=error), status


@app.route("/login", methods=["GET", "POST"])
def login():
    return email_form()


@app.route("/register", methods=["GET", "POST"])
def register():
    return email_form(register=True)


@app.route("/pro/login", methods=["GET", "POST"])
def pro_login():
    return email_form(pro=True)


@app.route("/pro/register", methods=["GET", "POST"])
def pro_register():
    return email_form(pro=True, register=True)


def reset_login_destination(pro, join_code=None):
    if join_code:
        program = loyalty.public_program(app.config["LOYALTY_DB"], join_code)
        return ("join_offer" if program and program["merchant_offer"] else "join_program"), {
            "code": join_code, "mode": "login",
        }
    return ("pro_login" if pro else "login"), {}


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    pro = request.args.get("pro") == "1"
    join_code = request.args.get("shop", "")
    if pro or not re.fullmatch(loyalty.PROGRAM_CODE_PATTERN, join_code):
        join_code = None
    back, back_args = reset_login_destination(pro, join_code)
    page = {"pro": pro, "back": back, "back_args": back_args, "mode": "request",
            "email": request.form.get("email", "")[:254]}
    if request.method == "GET":
        return render_template("password_reset.html", **page)
    try:
        email = normalized_email(request.form.get("email", "").strip())
        if login_rate_limited(email):
            return render_template("password_reset.html", **page,
                                   error="Too many attempts. Please try again in 10 minutes."), 429
        verifier = secrets.token_urlsafe(48)
        request_password_email(email, verifier)
        session.permanent = True
        session["email_auth"] = {
            "flow": "recovery", "email": email, "verifier": verifier, "pro": pro, "establishment": None,
            "expires": int(time.time()) + 3600, "join_code": join_code,
        }
        return render_template("password_reset.html", **page, sent=True)
    except ValueError as exc:
        return render_template("password_reset.html", **page, error=str(exc)), 400
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 429:
            return render_template("password_reset.html", **page,
                                   error="Too many requests. Please try again later."), 429
        return render_template("password_reset.html", **page,
                               error="Unable to send a reset link. Please try again later."), 502
    except (httpx.HTTPError, RuntimeError):
        return render_template("password_reset.html", **page,
                               error="Unable to send a reset link. Please try again later."), 502


@app.route("/reset-password", methods=["GET", "POST"])
def reset_password():
    recovery = session.get("password_recovery") or {}
    pro, join_code = recovery.get("pro", False), recovery.get("join_code")
    back, back_args = reset_login_destination(pro, join_code)
    retry = url_for("forgot_password", pro="1" if pro else None, shop=join_code)
    record = auth_sessions.get(auth_session_path(), recovery.get("id"))
    if not record:
        session.pop("password_recovery", None)
        return redirect(retry)
    page = {"pro": pro, "back": back, "back_args": back_args, "mode": "change"}
    if request.method == "GET":
        return render_template("password_reset.html", **page)
    try:
        password = new_password()
        url, key = auth_settings()
        response = auth_http().put(
            f"{url}/auth/v1/user", json={"password": password},
            headers={"apikey": key, "Authorization": f"Bearer {record['access_token']}"},
        )
        response.raise_for_status()
    except ValueError as exc:
        return render_template("password_reset.html", **page, error=str(exc)), 400
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in {401, 403}:
            auth_sessions.revoke(auth_session_path(), recovery["id"])
            session.pop("password_recovery", None)
            return redirect(retry)
        if exc.response.status_code in {400, 422}:
            return render_template("password_reset.html", **page, error="Choose a different password."), 400
        return render_template("password_reset.html", **page,
                               error="Unable to reset your password. Please try again later."), 502
    except (httpx.HTTPError, RuntimeError):
        return render_template("password_reset.html", **page,
                               error="Unable to reset your password. Please try again later."), 502
    end_browser_session(pro=pro)
    flash("Password updated. Log in with your new password.", "success")
    return redirect(url_for(back, **back_args), code=303)


@app.get("/auth/confirm")
def confirm_email():
    pending = session.get("email_auth")
    code = request.args.get("code")
    join_code = pending.get("join_code") if pending else None
    change_owner = pending.get("email_change_owner") if pending else None
    flow = pending.get("flow") if pending else None
    if flow == "link_google":
        return confirm_google_link(pending, code)
    back, _ = reset_login_destination(pending and pending["pro"], join_code)
    if change_owner:
        back = "pro_settings"
        if (pending["expires"] > time.time() and not code and request.args.get("message") ==
                "Confirmation link accepted. Please proceed to confirm link sent to the other email"):
            flash("One address confirmed. Open the link in your other inbox to finish.")
            return redirect(url_for(back))
    if pending and code and pending["expires"] > time.time():
        try:
            result = auth_client().exchange_code_for_session({
                "auth_code": code, "code_verifier": pending["verifier"],
            })
        except (AuthError, httpx.HTTPError, RuntimeError):
            result = None
        email = verified_email(result.user) if result and result.session else None
        if (email and (flow == "google" or email == pending["email"])
                and (not change_owner or result.user.id == change_owner)):
            if result.user.id == pending.get("current_customer_id"):
                session.pop("email_auth", None)
                return render_template(
                    "email_auth.html", title="Use a different email",
                    message="You’re already signed in with this account. Use a different email to register.",
                    back="register", back_label="Try another email",
                ), 409
            try:
                if flow == "recovery":
                    check_account_type(result.user, pro=pending["pro"])
                    previous = session.get("password_recovery") or {}
                    session_id = auth_sessions.create(
                        auth_session_path(), result.session.access_token, result.session.refresh_token,
                        expires_at=int(time.time()) + 900, pro_expires_at=0,
                    )
                    auth_sessions.revoke(auth_session_path(), previous.get("id"))
                    session.pop("email_auth", None)
                    session["password_recovery"] = {"id": session_id, "pro": pending["pro"], "join_code": join_code}
                    return redirect(url_for("reset_password"))
                return complete_login(result, pro=pending["pro"], join_code=join_code,
                                      establishment=pending["establishment"], change_owner=change_owner,
                                      method=None if change_owner else "google" if flow == "google" else "email")
            except loyalty.AccountTypeMismatch as error:
                session.pop("email_auth", None)
                back_args = {}
                if flow == "recovery":
                    back, back_args = "forgot_password", {"pro": "1" if pending["pro"] else None, "shop": join_code}
                elif join_code:
                    back_args = {"code": join_code, "mode": None if pending.get("register") else "login"}
                elif pending.get("register"):
                    back = "pro_register" if pending["pro"] else "register"
                return render_template(
                    "email_auth.html", pro=pending["pro"], title="Use a different email",
                    message=str(error), back=back, back_args=back_args, back_label="Try another email",
                ), 403
    if flow == "google":
        if pending.get("register") and not join_code:
            back = "pro_register" if pending["pro"] else "register"
        return render_template("email_auth.html", title="Google sign-in wasn’t completed",
                               message="Return to SOGRA to try again.", back=back,
                               back_args={"code": join_code} if join_code else {}), 400
    if flow == "recovery":
        return render_template("email_auth.html", title="This reset link couldn’t be opened",
                               message="Request a new link and open it in the same browser.",
                               back="forgot_password", back_args={"pro": "1" if pending["pro"] else None,
                                                                  "shop": join_code}), 400
    return render_template(
        "email_auth.html", title="This link couldn’t sign you in",
        message="Open the latest email in the browser where you requested the link, or request a new link.",
        back=back, back_args={"code": join_code} if join_code else {},
    ), 400


def confirm_google_link(pending, code):
    session.pop("email_auth", None)
    pro = pending["pro"]
    back = url_for("pro_settings" if pro else "customer_settings")
    current = authenticated_user(pro=pro)
    if not current:
        return redirect(url_for("pro_login" if pro else "login"))
    if (not code or pending["expires"] <= time.time() or pending["owner"] != current.id
            or pending["session_id"] != session.get(session_key(pro))):
        flash("Start again from Settings to link your Google account.", "error")
        return redirect(back, code=303)
    try:
        result = auth_client().exchange_code_for_session({
            "auth_code": code, "code_verifier": pending["verifier"],
        })
    except (AuthError, httpx.HTTPError, RuntimeError):
        flash("Google couldn’t finish the connection. Please try again.", "error")
        return redirect(back, code=303)
    linked = result.user if result.session else None
    identity = google_identity(linked)
    google_email = ((identity.identity_data or {}).get("email") or "").lower() if identity else None
    if (linked and identity and linked.id == current.id
            and google_email == verified_email(linked) == verified_email(current) == pending["email"]):
        flash("Google account linked.", "success")
    else:
        flash("Choose the Google account that matches your sign-in email.", "error")
    return redirect(back, code=303)


def end_browser_session(*, pro):
    key = session_key(pro)
    session.pop(f"{key}_method", None)
    auth_sessions.revoke(auth_session_path(), session.pop(key, None))
    if "auth_session_id" in session or "access_token" in session:
        authenticated_user(pro=pro)
        auth_sessions.revoke(auth_session_path(), session.pop(key, None))
    pending = session.get("email_auth") or {}
    if pending.get("pro") == pro:
        session.pop("email_auth")
    recovery = session.get("password_recovery") or {}
    if recovery.get("pro") == pro:
        auth_sessions.revoke(auth_session_path(), recovery["id"])
        session.pop("password_recovery")
    session.pop("verified_pro_registration" if pro else "join_code", None)


@app.post("/logout")
def logout():
    end_browser_session(pro=False)
    return redirect(url_for("login"))


@app.post("/pro/logout")
def pro_logout():
    end_browser_session(pro=True)
    return redirect(url_for("pro_login"))


if __name__ == "__main__":
    app.run(port=5001, debug=True)
