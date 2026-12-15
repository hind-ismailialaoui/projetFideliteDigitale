import hashlib
import json
import re
import time
from datetime import date
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from PIL import Image, ImageOps

from card_design import DEFAULT_BACKGROUND
from loyalty import MEMBER_QR_PREFIX, REWARD_QR_PREFIX


API_URL = "https://walletobjects.googleapis.com/walletobjects/v1"
TOKEN_URL = "https://oauth2.googleapis.com/token"
WALLET_SCOPE = "https://www.googleapis.com/auth/wallet_object.issuer"
SAVE_URL = "https://pay.google.com/gp/v/save/"
TEST_BARCODE = "sogra:google-wallet-test"
STAMP_LABEL = "Stamps"
STAMP_ACTION = "Collect a stamp"
REWARD_ACTION = "Claim your reward"


class GoogleWalletError(RuntimeError):
    pass


def public_origin(config):
    callback = urlsplit(config["AUTH_CALLBACK_URL"])
    if callback.scheme == "https" and callback.hostname and not callback.username and not callback.password:
        return f"https://{callback.netloc}"
    return ""


def configured(config):
    issuer = config.get("WALLET_GOOGLE_ISSUER_ID") or ""
    key_path = config.get("WALLET_GOOGLE_SERVICE_ACCOUNT_FILE")
    return bool(re.fullmatch(r"[0-9]+", issuer) and public_origin(config)
                and key_path and Path(key_path).expanduser().is_file())


def prepare_image(data, kind):
    with Image.open(BytesIO(data), formats=("PNG",)) as original:
        image = original.convert("RGBA")
        if kind == "logo":
            canvas = Image.new("RGBA", (660, 660), "white")
            logo = ImageOps.contain(image, (462, 462), Image.Resampling.LANCZOS)
            canvas.alpha_composite(logo, ((660 - logo.width) // 2, (660 - logo.height) // 2))
        else:
            canvas = ImageOps.fit(image, (1032, 812), Image.Resampling.LANCZOS)
        output = BytesIO()
        canvas.save(output, format="PNG", optimize=True)
        return output.getvalue()


def wallet_image(uri, description):
    return {"sourceUri": {"uri": uri}, "contentDescription": {
        "defaultValue": {"language": "en-US", "value": description},
    }}


class GoogleWallet:
    def __init__(self, config, http):
        self.issuer_id = config["WALLET_GOOGLE_ISSUER_ID"]
        self.origin = public_origin(config)
        self.http = http
        self.access_token = None
        self.token_expires = 0
        try:
            credentials = json.loads(Path(config["WALLET_GOOGLE_SERVICE_ACCOUNT_FILE"]).expanduser().read_bytes())
            self.email = credentials["client_email"]
            self.key_id = credentials.get("private_key_id")
            self.private_key = serialization.load_pem_private_key(credentials["private_key"].encode(), password=None)
            if credentials["type"] != "service_account" or not isinstance(self.private_key, RSAPrivateKey):
                raise ValueError("Invalid key type")
            if not isinstance(self.email, str) or not self.email:
                raise ValueError("Invalid service account address")
            if self.key_id is not None and not isinstance(self.key_id, str):
                raise ValueError("Invalid service account key ID")
        except (OSError, ValueError, TypeError, KeyError, AttributeError, UnsupportedAlgorithm) as error:
            raise GoogleWalletError("The Google Wallet service account file is invalid.") from error

    def sign(self, claims):
        return jwt.encode({"iss": self.email, **claims}, self.private_key, algorithm="RS256",
                          headers={"kid": self.key_id} if self.key_id else None)

    def token(self):
        now = int(time.time())
        if self.access_token and now < self.token_expires:
            return self.access_token
        assertion = self.sign({"aud": TOKEN_URL, "scope": WALLET_SCOPE, "iat": now, "exp": now + 3600})
        try:
            response = self.http.post(TOKEN_URL, data={
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion,
            })
            response.raise_for_status()
            data = response.json()
            access_token = data["access_token"]
            expires_in = int(data["expires_in"])
            if not isinstance(access_token, str) or not access_token or expires_in <= 0:
                raise ValueError("Invalid access token")
        except (httpx.HTTPError, KeyError, ValueError, TypeError) as error:
            raise GoogleWalletError("Google Wallet authentication failed.") from error
        self.access_token = access_token
        self.token_expires = now + expires_in - 60
        return self.access_token

    def request(self, method, resource, *, fields=None, allow=()):
        try:
            response = self.http.request(method, f"{API_URL}/{resource}", json=fields,
                                         headers={"Authorization": f"Bearer {self.token()}"})
            if response.status_code not in allow:
                response.raise_for_status()
            return response
        except httpx.HTTPStatusError as error:
            raise GoogleWalletError(f"Google Wallet returned HTTP {error.response.status_code}.") from error
        except httpx.RequestError as error:
            raise GoogleWalletError("Google Wallet could not be reached.") from error

    def ids(self, card, *, test):
        code = card["program_code"]
        class_id = f"{self.issuer_id}.sogra-{code}"
        suffix = "test-" + code if test else hashlib.sha256(f"{code}:{card['user_id']}".encode()).hexdigest()
        return class_id, f"{self.issuer_id}.sogra-{suffix}"

    def sync_card(self, card, images, *, test=False):
        class_id, object_id = self.ids(card, test=test)
        resource = f"loyaltyObject/{object_id}"
        if card.get("archived_at"):
            self.request("PATCH", resource, fields={"state": "EXPIRED", "barcode": None}, allow=(404,))
            return class_id, object_id
        self.sync_class(class_id, card, images)
        points = f"{card.get('stamps', 0)} / {card['stamp_goal']}"
        reward_code = card.get("reward_code")
        reward = card.get("reward") or ("Loyalty reward" if reward_code else "")
        barcode = REWARD_QR_PREFIX + reward_code if reward_code else MEMBER_QR_PREFIX + card["id"]
        alternate = REWARD_ACTION if reward_code else STAMP_ACTION
        if test:
            barcode, alternate = TEST_BARCODE, "Test card"
        deadlines = [
            {"id": field, "header": label, "body": date.fromisoformat(card[field]).strftime("%d %b %Y")}
            for field, label in (("stamp_ends_on", "Last day to collect stamps"), ("reward_ends_on", "Last day to claim reward"))
            if card.get(field)
        ]
        fields = {
            "id": object_id, "classId": class_id, "state": "ACTIVE",
            "barcode": {"type": "QR_CODE", "value": barcode, "alternateText": alternate},
            "loyaltyPoints": {"label": STAMP_LABEL, "balance": {"string": points}},
            "textModulesData": deadlines,
            "secondaryLoyaltyPoints": {"label": "Reward ready" if reward_code else "Reward",
                                       "balance": {"string": reward}} if reward else None,
        }
        if self.request("PATCH", resource, fields=fields, allow=(404,)).status_code == 404:
            initial = {key: value for key, value in fields.items() if value is not None}
            if self.request("POST", "loyaltyObject", fields=initial, allow=(409,)).status_code == 409:
                self.request("PATCH", resource, fields=fields)
        return class_id, object_id

    def sync_class(self, class_id, card, images):
        fields = {
            "issuerName": "SOGRA", "programName": card["program_name"],
            "programLogo": wallet_image(images["logo"], "Loyalty program logo"),
            "heroImage": wallet_image(images["banner"], "Loyalty program banner") if images["banner"] else None,
            "hexBackgroundColor": card.get("background") or DEFAULT_BACKGROUND,
            "homepageUri": {"uri": self.origin + "/home", "description": "Open in SOGRA"},
            "multipleDevicesAndHoldersAllowedStatus": "ONE_USER_ALL_DEVICES",
        }
        resource = f"loyaltyClass/{class_id}"
        existing = self.request("GET", resource, allow=(404,))
        if existing.status_code == 404:
            initial = {key: value for key, value in fields.items() if value is not None}
            if self.request("POST", "loyaltyClass", fields={"id": class_id, "reviewStatus": "UNDER_REVIEW", **initial},
                            allow=(409,)).status_code != 409:
                return
            existing = self.request("GET", resource)
        try:
            current = existing.json()
            changes = {key: value for key, value in fields.items() if current.get(key) != value}
        except (ValueError, AttributeError) as error:
            raise GoogleWalletError("Google Wallet returned invalid class data.") from error
        if changes or str(current.get("reviewStatus", "")).lower() == "draft":
            self.request("PATCH", resource, fields={"reviewStatus": "UNDER_REVIEW", **changes})

    def save_link(self, class_id, object_id):
        now = int(time.time())
        token = self.sign({
            "aud": "google", "typ": "savetowallet", "iat": now, "exp": now + 600,
            "origins": [urlsplit(self.origin).netloc],
            "payload": {"loyaltyObjects": [{"id": object_id, "classId": class_id}]},
        })
        return SAVE_URL + token
