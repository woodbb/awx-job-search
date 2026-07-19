"""
Helper for encrypting/decrypting the AWX auth token we store in the
server-side session, so the plaintext token isn't sitting directly in
the session file on disk.

The Fernet key is derived deterministically from the app's SECRET_KEY, so
no extra key material needs to be managed/rotated separately — rotating
SECRET_KEY invalidates existing sessions (forcing re-login), which is
the desired behavior.
"""
import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken


def _fernet_for(secret_key: str) -> Fernet:
    digest = hashlib.sha256(secret_key.encode("utf-8")).digest()
    key = base64.urlsafe_b64encode(digest)
    return Fernet(key)


def encrypt(secret_key: str, plaintext: str) -> str:
    return _fernet_for(secret_key).encrypt(plaintext.encode("utf-8")).decode("utf-8")


def decrypt(secret_key: str, token: str):
    try:
        return _fernet_for(secret_key).decrypt(token.encode("utf-8")).decode("utf-8")
    except (InvalidToken, ValueError):
        return None
