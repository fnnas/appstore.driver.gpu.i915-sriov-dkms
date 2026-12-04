"""Build and verify a signed fnOS FPK from a staged package directory."""

import argparse
import base64
from datetime import datetime, timezone
import gzip
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import re
import tarfile
import tempfile
import unicodedata

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


# Signing format adapted from fnnas/appstore.live2d.player/scripts/sign_fpk.py.
CHECKSUMS_PATH = "META-INF/checksums.json"
CERTIFICATE_PATH = "META-INF/developer.crt"
SIGNATURE_PATH = "META-INF/signature.json"
METADATA_PATHS = {CHECKSUMS_PATH, CERTIFICATE_PATH, SIGNATURE_PATH}
METADATA_LIMIT = 10 * 1024 * 1024
logger = logging.getLogger(__name__)
CERTIFICATE_CHAIN = re.compile(
    rb"(?:\s*-----BEGIN CERTIFICATE-----\r?\n[A-Za-z0-9+/=\r\n]+-----END CERTIFICATE-----)+\s*"
)


def compact_json(data):
    # Match Go encoding/json's escaping and compact layout.
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    for char in "<>&\u2028\u2029":
        text = text.replace(char, f"\\u{ord(char):04x}")
    return text.encode("utf-8")


def validate_payload_path(name):
    parts = name.split("/")
    if (any(part in ("", ".", "..") for part in parts) or parts[0] == "META-INF"
            or "\\" in name or "\0" in name or re.match(r"^[A-Za-z]:", name)
            or not unicodedata.is_normalized("NFC", name)):
        raise ValueError(f"Invalid signed payload path: {name!r}")


def manifest_json(digests):
    entries = [{"path": name, "sha256": digests[name]}
               for name in sorted(digests, key=lambda name: name.encode("utf-8"))]
    return compact_json({"version": 1, "hash": "sha256", "files": entries})


def read_signing_certificate(certificate_pem):
    if len(certificate_pem) > METADATA_LIMIT or not CERTIFICATE_CHAIN.fullmatch(certificate_pem):
        raise ValueError("Expected a PEM file containing only developer and CA certificates")
    return x509.load_pem_x509_certificates(certificate_pem)[0]


def load_signing_key(key_pem, certificate):
    key = serialization.load_pem_private_key(key_pem, password=None)
    public_key = certificate.public_key()
    if (not isinstance(key, rsa.RSAPrivateKey) or key.key_size < 2048
            or not isinstance(public_key, rsa.RSAPublicKey)
            or key.public_key().public_numbers() != public_key.public_numbers()):
        raise ValueError("Developer certificate must match an RSA private key of at least 2048 bits")
    if not certificate.not_valid_before_utc <= datetime.now(timezone.utc) <= certificate.not_valid_after_utc:
        raise ValueError("Developer certificate is outside its validity period")
    organizations = certificate.subject.get_attributes_for_oid(NameOID.ORGANIZATION_NAME)
    if [item.value for item in organizations] != ["fnOS"]:
        logger.warning("Developer certificate subject organization differs from fnOS")
    try:
        usage = certificate.extensions.get_extension_for_class(x509.KeyUsage).value
        extended_usage = certificate.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
        allows_code_signing = usage.digital_signature and ExtendedKeyUsageOID.CODE_SIGNING in extended_usage
    except x509.ExtensionNotFound:
        allows_code_signing = False
    if not allows_code_signing:
        logger.warning("Developer certificate lacks digital signature or code signing usage")
    return key


def signing_input(fingerprint, checksums):
    return f"FNPACK-SIGNATURE-V1\n{fingerprint}\n".encode("ascii") + checksums


def signing_metadata(digests, key, certificate_pem, fingerprint):
    checksums = manifest_json(digests)
    if len(checksums) > METADATA_LIMIT:
        raise ValueError("FPK checksum metadata exceeds its size limit")
    signature = key.sign(signing_input(fingerprint, checksums), padding.PKCS1v15(), hashes.SHA256())
    return {
        CHECKSUMS_PATH: checksums,
        CERTIFICATE_PATH: certificate_pem,
        SIGNATURE_PATH: compact_json({
            "version": 1,
            "algorithm": "RSA-SHA256",
            "certificate_sha256": fingerprint,
            "signature": base64.b64encode(signature).decode("ascii"),
        }),
    }


def write_fpk(stream, staged, key, certificate_pem, fingerprint):
    with gzip.GzipFile(filename="", fileobj=stream, mode="wb", mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode="w", format=tarfile.USTAR_FORMAT) as package:
            digests = {}
            for path in sorted(staged.rglob("*")):
                name = path.relative_to(staged).as_posix()
                validate_payload_path(name)
                member = tarfile.TarInfo(name)
                if path.is_symlink():
                    raise ValueError(f"Unsupported FPK entry: {name!r}")
                if path.is_dir():
                    member.type, member.mode = tarfile.DIRTYPE, 0o755
                    package.addfile(member)
                    continue
                if not path.is_file():
                    raise ValueError(f"Unsupported FPK entry: {name!r}")
                member.size = path.stat().st_size
                member.mode = 0o755 if name.startswith("cmd/") else 0o644
                with path.open("rb") as contents:
                    digests[name] = hashlib.file_digest(contents, "sha256").hexdigest()
                    contents.seek(0)
                    package.addfile(member, contents)

            metadata_dir = tarfile.TarInfo("META-INF")
            metadata_dir.type, metadata_dir.mode = tarfile.DIRTYPE, 0o755
            package.addfile(metadata_dir)
            for name, data in signing_metadata(digests, key, certificate_pem, fingerprint).items():
                member = tarfile.TarInfo(name)
                member.size = len(data)
                package.addfile(member, io.BytesIO(data))


def verify_fpk(stream, certificate_pem, certificate, fingerprint):
    metadata = {}
    digests = {}
    seen = set()
    with gzip.GzipFile(fileobj=stream, mode="rb") as compressed:
        with tarfile.open(fileobj=compressed, mode="r:") as package:
            for member in package:
                name = member.name
                if name in seen:
                    raise ValueError(f"Duplicate FPK entry: {name!r}")
                seen.add(name)
                if name == "META-INF" and member.isdir():
                    continue
                if name not in METADATA_PATHS:
                    validate_payload_path(name)
                    if member.isdir():
                        continue
                if member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE):
                    raise ValueError(f"Unsupported FPK entry: {name!r}")
                with package.extractfile(member) as contents:
                    if name in METADATA_PATHS:
                        if member.size > METADATA_LIMIT:
                            raise ValueError("FPK signing metadata exceeds its size limit")
                        metadata[name] = contents.read()
                    else:
                        digest = hashlib.sha256()
                        for chunk in iter(lambda: contents.read(65536), b""):
                            digest.update(chunk)
                        digests[name] = digest.hexdigest()
        # Read through the gzip footer so checksum or truncation errors fail verification.
        for chunk in iter(lambda: compressed.read(65536), b""):
            if chunk.strip(b"\0"):
                raise ValueError("Unexpected data after the FPK archive")

    if metadata.keys() != METADATA_PATHS:
        raise ValueError("FPK is missing signing metadata")
    if metadata[CERTIFICATE_PATH] != certificate_pem:
        raise ValueError("FPK developer certificate differs from the configured certificate")
    checksums = metadata[CHECKSUMS_PATH]
    if checksums != manifest_json(digests):
        raise ValueError("FPK payload does not match the signed checksums")
    signature = json.loads(metadata[SIGNATURE_PATH])
    if (not isinstance(signature, dict) or signature.get("version") != 1
            or signature.get("algorithm") != "RSA-SHA256"
            or signature.get("certificate_sha256") != fingerprint
            or not isinstance(signature.get("signature"), str)):
        raise ValueError("Invalid FPK signature metadata")
    try:
        raw_signature = base64.b64decode(signature["signature"], validate=True)
        certificate.public_key().verify(
            raw_signature, signing_input(fingerprint, checksums), padding.PKCS1v15(), hashes.SHA256()
        )
    except (ValueError, InvalidSignature):
        raise ValueError("Invalid FPK signature") from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("staged", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--key", type=Path, required=True)
    parser.add_argument("--cert", type=Path, required=True)
    args = parser.parse_args()

    staged = args.staged.resolve()
    if not all((staged / name).is_file() for name in ("manifest", "app.tgz")):
        parser.error("Staged package must contain manifest and app.tgz")
    if any(path.resolve().is_relative_to(staged) for path in (args.key, args.output)):
        parser.error("Keep the private key and output outside the staged package")
    temporary = None
    try:
        certificate_pem = args.cert.read_bytes()
        certificate = read_signing_certificate(certificate_pem)
        key = load_signing_key(args.key.read_bytes(), certificate)
        fingerprint = certificate.fingerprint(hashes.SHA256()).hex()
        with tempfile.NamedTemporaryFile(dir=args.output.parent, delete=False) as stream:
            temporary = Path(stream.name)
            write_fpk(stream, staged, key, certificate_pem, fingerprint)
        with temporary.open("rb") as stream:
            verify_fpk(stream, certificate_pem, certificate, fingerprint)
        temporary.chmod(0o644)
        os.replace(temporary, args.output)
    except (OSError, EOFError, tarfile.TarError, TypeError, ValueError) as error:
        parser.error(str(error))
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    print("Verified FPK signature, developer certificate and payload checksums.")


if __name__ == "__main__":
    logging.basicConfig(format="%(levelname)s: %(message)s")
    main()
