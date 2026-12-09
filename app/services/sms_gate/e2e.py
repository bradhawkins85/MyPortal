"""SMS Gate end-to-end encryption codec (``$aes-256-cbc/pbkdf2-sha1`` format)."""

from __future__ import annotations

import base64
import os

from cryptography.hazmat.primitives import hashes, padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

_ALGORITHM = "aes-256-cbc/pbkdf2-sha1"


def _derive_key(passphrase: str, salt: bytes, iterations: int) -> bytes:
    # SHA-1 is mandated by the SMS Gate wire format (HMAC-SHA1 inside PBKDF2);
    # changing it would make payloads undecryptable by the gateway.
    kdf = PBKDF2HMAC(  # nosec B303 - interoperability with SMS Gate protocol
        algorithm=hashes.SHA1(),  # nosec B303
        length=32,
        salt=salt,
        iterations=iterations,
    )
    return kdf.derive(passphrase.encode("utf-8"))


def encrypt(plaintext: str, passphrase: str, *, iterations: int = 75000) -> str:
    salt = os.urandom(16)
    key = _derive_key(passphrase, salt, iterations)
    padder = padding.PKCS7(128).padder()
    padded = padder.update(plaintext.encode("utf-8")) + padder.finalize()
    encryptor = Cipher(algorithms.AES(key), modes.CBC(salt)).encryptor()
    ciphertext = encryptor.update(padded) + encryptor.finalize()
    return "${}$i={}${}${}".format(
        _ALGORITHM,
        iterations,
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(ciphertext).decode("ascii"),
    )


def decrypt(token: str, passphrase: str) -> str:
    chunks = token.split("$")
    if len(chunks) < 5 or chunks[1] != _ALGORITHM:
        raise ValueError("Unsupported or malformed SMS Gate encryption format")
    try:
        params = dict(part.split("=", 1) for part in chunks[2].split(","))
        iterations = int(params["i"])
        salt = base64.b64decode(chunks[-2], validate=True)
        ciphertext = base64.b64decode(chunks[-1], validate=True)
    except (KeyError, ValueError) as exc:
        raise ValueError("Malformed SMS Gate encryption parameters") from exc
    if len(salt) != 16 or iterations < 1:
        raise ValueError("Malformed SMS Gate encryption parameters")
    try:
        key = _derive_key(passphrase, salt, iterations)
        decryptor = Cipher(algorithms.AES(key), modes.CBC(salt)).decryptor()
        padded = decryptor.update(ciphertext) + decryptor.finalize()
        unpadder = padding.PKCS7(128).unpadder()
        return (unpadder.update(padded) + unpadder.finalize()).decode("utf-8")
    except ValueError as exc:
        raise ValueError("Unable to decrypt SMS Gate payload") from exc
