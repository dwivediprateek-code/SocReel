"""Provider-token encryption at rest.

The server key lives outside the app folder:

    ~/.config/socreeel/token.key    (mode 0600)

The first line is the active Fernet key. Extra lines are old keys kept during a
rotation; MultiFernet tries the active key first and can still read old values.
An explicitly empty SOCREEL_TOKEN_KEY_FILE disables encryption, which the test
suite uses.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

PREFIX = "enc:v1:"
DEFAULT_KEY_PATH = Path.home() / ".config" / "socreeel" / "token.key"

LOGGER = logging.getLogger("personal-poster")
_KEY_PATH = DEFAULT_KEY_PATH
_FERNET = None
_FINGERPRINT = ""


def _read_keys(path):
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return []
    return [line.strip() for line in lines if line.strip() and not line.strip().startswith("#")]


def configure(values=None):
    global _KEY_PATH, _FERNET, _FINGERPRINT
    values = values or {}
    if "SOCREEL_TOKEN_KEY_FILE" in os.environ:
        raw = os.environ.get("SOCREEL_TOKEN_KEY_FILE") or ""
    else:
        raw = values.get("SOCREEL_TOKEN_KEY_FILE") or str(DEFAULT_KEY_PATH)
    _KEY_PATH = Path(raw).expanduser() if raw else None
    keys = _read_keys(_KEY_PATH) if _KEY_PATH else []
    if not keys:
        _FERNET = None
        _FINGERPRINT = ""
        if _KEY_PATH is not None:
            LOGGER.warning("token encryption is off: no key at %s", _KEY_PATH)
        return False
    try:
        _FERNET = MultiFernet([Fernet(key.encode()) for key in keys])
    except (ValueError, TypeError) as error:
        _FERNET = None
        _FINGERPRINT = ""
        raise RuntimeError(f"The token key file is not a valid Fernet key: {_KEY_PATH}") from error
    _FINGERPRINT = hashlib.sha256(keys[0].encode()).hexdigest()[:12]
    return True


def enabled():
    return _FERNET is not None


def key_path():
    return _KEY_PATH


def fingerprint():
    return _FINGERPRINT


def is_encrypted(value):
    return isinstance(value, str) and value.startswith(PREFIX)


def encrypt(value):
    if value is None or value == "":
        return value
    if not isinstance(value, str):
        value = str(value)
    if is_encrypted(value):
        return value
    if _FERNET is None:
        # No key configured: keep the legacy plaintext path for SQLite tests
        # and for a deliberate SQLite fallback.
        return value
    return PREFIX + _FERNET.encrypt(value.encode()).decode()


def decrypt(value):
    if value is None or value == "":
        return value
    if not is_encrypted(value):
        return value
    if _FERNET is None:
        raise RuntimeError("Token encryption is not configured; cannot read encrypted tokens.")
    try:
        return _FERNET.decrypt(value[len(PREFIX):].encode()).decode()
    except InvalidToken as error:
        raise RuntimeError(
            "The token key does not match the stored credentials. Restore the correct key file."
        ) from error


def rotate(value):
    """Re-encrypt with the active key, even when already encrypted."""
    plain = decrypt(value)
    if not plain or _FERNET is None:
        return plain
    return PREFIX + _FERNET.encrypt(plain.encode()).decode()


def _derive(passphrase, salt):
    return base64.urlsafe_b64encode(
        Scrypt(salt=salt, length=32, n=2 ** 15, r=8, p=1).derive(str(passphrase).encode())
    )


def export_key_blob(passphrase, key_file=None):
    """Return a passphrase-encrypted JSON document for the current key file."""
    path = Path(key_file or (_KEY_PATH or DEFAULT_KEY_PATH))
    raw = path.read_text().strip()
    if not raw:
        raise RuntimeError("The key file is empty.")
    salt = os.urandom(16)
    token = Fernet(_derive(passphrase, salt)).encrypt(raw.encode()).decode()
    return json.dumps({
        "version": 1,
        "kind": "socreeel-token-key",
        "salt": base64.urlsafe_b64encode(salt).decode(),
        "token": token,
        "fingerprint": hashlib.sha256(raw.splitlines()[0].strip().encode()).hexdigest()[:12],
    }, indent=2) + "\n"


def import_key_blob(blob, passphrase):
    """Decrypt an exported blob and return the key-file text."""
    payload = json.loads(blob)
    if payload.get("kind") != "socreeel-token-key" or int(payload.get("version") or 0) != 1:
        raise ValueError("That is not a SocReel token-key backup.")
    salt = base64.urlsafe_b64decode(payload["salt"])
    try:
        raw = Fernet(_derive(passphrase, salt)).decrypt(str(payload["token"]).encode()).decode()
    except InvalidToken as error:
        raise ValueError("The passphrase did not open this key backup.") from error
    if len(raw.splitlines()) < 1 or len(raw.splitlines()[0].strip()) < 40:
        raise ValueError("The decrypted key file is not valid.")
    return raw.rstrip() + "\n"
