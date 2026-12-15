import hashlib
import json
from datetime import date, datetime, timezone
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.serialization import pkcs12, pkcs7
from cryptography.x509.oid import NameOID
from PIL import Image, ImageColor, ImageDraw, ImageOps

from card_design import DEFAULT_BACKGROUND, DEFAULT_STAMP_COLOR, foreground
from loyalty import MEMBER_QR_PREFIX, REWARD_QR_PREFIX


ICONS = Path(__file__).with_name("static") / "wallet"
STAMP_ICON = ICONS.parent / "brand" / "sogra-s-tampon.png"
PASS_BACKGROUND = (44, 27, 47)


@lru_cache(maxsize=60)
def stamp_strip(goal, scale):
    return draw_stamp_strip(goal, scale)


def draw_stamp_strip(goal, scale, *, stamps=0, background=PASS_BACKGROUND, ink=DEFAULT_STAMP_COLOR, banner=None):
    width, height = 375, 144
    image = Image.new("RGB", (width * scale, height * scale), background)
    if banner:
        with Image.open(BytesIO(banner)) as graphic:
            overlay = ImageOps.fit(graphic, image.size, Image.Resampling.LANCZOS).convert("RGBA")
            overlay.putalpha(overlay.getchannel("A").point(lambda value: value * 0.54))
            image.paste(overlay, (0, 0), overlay)
    size = 27 if goal > 15 else 37
    mark_size = round(size * scale * 0.82)
    if stamps:
        stamp_background = foreground(ink)
        with Image.open(STAMP_ICON) as logo:
            mark = logo.getchannel("A").resize((mark_size, mark_size), Image.Resampling.LANCZOS)
    drawing = ImageDraw.Draw(image)
    columns = 5
    rows = (goal + columns - 1) // columns
    horizontal_gap = 57
    vertical_gap = size + 7
    for row in range(rows):
        count = min(columns, goal - row * columns)
        top = (height - size - (rows - 1) * vertical_gap) / 2 + row * vertical_gap
        for column in range(count):
            left = (width - size - (count - 1) * horizontal_gap) / 2 + column * horizontal_gap
            is_last = row * columns + column == goal - 1
            bounds = tuple(round(value * scale) for value in (left, top, left + size, top + size))
            if row * columns + column < stamps:
                drawing.rounded_rectangle(bounds, radius=8 * scale, fill=stamp_background)
                x, y = (round(value * scale + (size * scale - mark_size) / 2) for value in (left, top))
                image.paste(ink, (x, y, x + mark_size, y + mark_size), mark)
                continue
            drawing.rounded_rectangle(
                bounds, radius=8 * scale,
                fill="#49334d" if background == PASS_BACKGROUND else background,
                outline=("#f3bdac" if is_last else "#997882") if background == PASS_BACKGROUND else "#888888",
                width=(2 if is_last else 1) * scale,
            )
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def logo_for_scale(data, scale):
    with Image.open(BytesIO(data)) as logo:
        logo.thumbnail((160 * scale, 50 * scale), Image.Resampling.LANCZOS)
        output = BytesIO()
        logo.save(output, format="PNG")
        return output.getvalue()


def configured(config):
    return all(config[name] and Path(config[name]).expanduser().is_file()
               for name in ("WALLET_PASS_CERTIFICATE", "WALLET_WWDR_CERTIFICATE"))


def build_pass(card, config, *, test=False):
    password = config["WALLET_PASS_PASSWORD"]
    key, certificate, _ = pkcs12.load_key_and_certificates(
        Path(config["WALLET_PASS_CERTIFICATE"]).expanduser().read_bytes(),
        password.encode() if password else None,
    )
    if key is None or certificate is None:
        raise ValueError("The Pass Type ID certificate and its private key are required")
    wwdr_data = Path(config["WALLET_WWDR_CERTIFICATE"]).expanduser().read_bytes()
    load_wwdr = x509.load_pem_x509_certificate if wwdr_data.startswith(b"-----BEGIN") else x509.load_der_x509_certificate
    wwdr = load_wwdr(wwdr_data)
    certificate.verify_directly_issued_by(wwdr)
    now = datetime.now(timezone.utc)
    if not all(cert.not_valid_before_utc <= now <= cert.not_valid_after_utc for cert in (certificate, wwdr)):
        raise ValueError("The Wallet certificate chain is outside its validity period")
    pass_type = certificate.subject.get_attributes_for_oid(NameOID.USER_ID)
    team = certificate.subject.get_attributes_for_oid(NameOID.ORGANIZATIONAL_UNIT_NAME)
    if len(pass_type) != 1 or not pass_type[0].value.startswith("pass.") or len(team) != 1:
        raise ValueError("The certificate must identify an Apple Pass Type ID and team")

    appearance = card.get("appearance", {})
    artwork = card.get("artwork", {})
    background = appearance.get("background", DEFAULT_BACKGROUND)
    ink = appearance.get("stamp_color", DEFAULT_STAMP_COLOR)
    text = appearance.get("foreground", foreground(background))
    stamps = card.get("stamps", 0)
    qr = MEMBER_QR_PREFIX + card["id"]
    if card.get("reward_code"):
        qr = REWARD_QR_PREFIX + card["reward_code"]
    fields = {
        "formatVersion": 1,
        "passTypeIdentifier": pass_type[0].value,
        "teamIdentifier": team[0].value,
        "serialNumber": card["id"],
        "organizationName": "SOGRA",
        "description": card["name"] + " loyalty card",
        "logoText": card["name"],
        "backgroundColor": f"rgb{ImageColor.getrgb(background)}",
        "foregroundColor": f"rgb{ImageColor.getrgb(text)}",
        "labelColor": f"rgb{ImageColor.getrgb(text)}",
        "storeCard": {
            "headerFields": [{"key": "stamps", "label": "STAMPS", "value": f"{stamps} / {card['stamp_goal']}"}],
        },
        "barcodes": [{"format": "PKBarcodeFormatQR", "message": qr, "messageEncoding": "iso-8859-1"}],
    }
    if card["reward"]:
        reward = {"key": "reward", "label": "REWARD", "value": card["reward"]}
        fields["storeCard"]["secondaryFields"] = [reward]
        fields["storeCard"]["backFields"] = [{**reward, "key": "reward-details"}]
    for field, label in (("stamp_ends_on", "LAST DAY TO COLLECT STAMPS"), ("reward_ends_on", "LAST DAY TO CLAIM REWARD")):
        if deadline := card.get(field):
            fields["storeCard"].setdefault("backFields", []).append({
                "key": field, "label": label, "value": date.fromisoformat(deadline).strftime("%d %b %Y"),
            })
    if test:
        fields["storeCard"].setdefault("backFields", []).append({
            "key": "test-pass", "label": "TEST PASS", "value": "Issued to check the card layout in Apple Wallet.",
        })
    files = {"pass.json": json.dumps(fields, ensure_ascii=False).encode()}
    for scale, suffix in enumerate(("", "@2x", "@3x"), start=1):
        icon = (ICONS / f"icon{suffix}.png").read_bytes()
        logo = logo_for_scale(artwork["logo"], scale) if artwork.get("logo") else icon
        files.update({f"icon{suffix}.png": icon, f"logo{suffix}.png": logo,
                      f"strip{suffix}.png": draw_stamp_strip(card["stamp_goal"], scale, stamps=stamps,
                                                            background=background, ink=ink, banner=artwork.get("banner"))})
    manifest = json.dumps({name: hashlib.sha1(data).hexdigest() for name, data in files.items()}).encode()
    signature = (
        pkcs7.PKCS7SignatureBuilder()
        .set_data(manifest)
        .add_signer(certificate, key, hashes.SHA256())
        .add_certificate(wwdr)
        .sign(serialization.Encoding.DER, [pkcs7.PKCS7Options.Binary, pkcs7.PKCS7Options.DetachedSignature])
    )
    archive = BytesIO()
    with ZipFile(archive, "w", ZIP_DEFLATED) as bundle:
        for name, data in files.items():
            bundle.writestr(name, data)
        bundle.writestr("manifest.json", manifest)
        bundle.writestr("signature", signature)
    archive.seek(0)
    return archive
