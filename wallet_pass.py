import hashlib
import json
from datetime import datetime, timezone
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.serialization import pkcs12, pkcs7
from cryptography.x509.oid import NameOID
from PIL import Image, ImageDraw


ICONS = Path(__file__).with_name("static") / "wallet"
PASS_BACKGROUND = (44, 27, 47)


@lru_cache(maxsize=60)
def stamp_strip(goal, scale):
    width, height = 375, 144
    image = Image.new("RGB", (width * scale, height * scale), PASS_BACKGROUND)
    drawing = ImageDraw.Draw(image)
    columns = 5
    rows = (goal + columns - 1) // columns
    size = 27 if rows > 3 else 37
    horizontal_gap = 57
    vertical_gap = size + 7
    for row in range(rows):
        count = min(columns, goal - row * columns)
        top = (height - size - (rows - 1) * vertical_gap) / 2 + row * vertical_gap
        for column in range(count):
            left = (width - size - (count - 1) * horizontal_gap) / 2 + column * horizontal_gap
            is_last = row * columns + column == goal - 1
            drawing.rounded_rectangle(
                tuple(round(value * scale) for value in (left, top, left + size, top + size)),
                radius=8 * scale, fill="#49334d", outline="#f3bdac" if is_last else "#997882",
                width=(2 if is_last else 1) * scale,
            )
    output = BytesIO()
    image.save(output, format="PNG")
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

    fields = {
        "formatVersion": 1,
        "passTypeIdentifier": pass_type[0].value,
        "teamIdentifier": team[0].value,
        "serialNumber": card["id"],
        "organizationName": "SOGRA",
        "description": card["name"] + " loyalty card",
        "logoText": card["name"],
        "backgroundColor": f"rgb{PASS_BACKGROUND}",
        "foregroundColor": "rgb(255, 255, 255)",
        "labelColor": "rgb(238, 201, 188)",
        "storeCard": {
            "headerFields": [{"key": "stamps", "label": "STAMPS", "value": f"0 / {card['stamp_goal']}"}],
        },
        "barcodes": [{"format": "PKBarcodeFormatQR", "message": card["id"], "messageEncoding": "iso-8859-1"}],
    }
    if card["reward"]:
        reward = {"key": "reward", "label": "REWARD", "value": card["reward"]}
        fields["storeCard"]["secondaryFields"] = [reward]
        fields["storeCard"]["backFields"] = [{**reward, "key": "reward-details"}]
    if test:
        fields["storeCard"].setdefault("backFields", []).append({
            "key": "test-pass", "label": "TEST PASS", "value": "Issued to check the card layout in Apple Wallet.",
        })
    files = {"pass.json": json.dumps(fields, ensure_ascii=False).encode()}
    for scale, suffix in enumerate(("", "@2x", "@3x"), start=1):
        icon = (ICONS / f"icon{suffix}.png").read_bytes()
        files.update({f"icon{suffix}.png": icon, f"logo{suffix}.png": icon,
                      f"strip{suffix}.png": stamp_strip(card["stamp_goal"], scale)})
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
