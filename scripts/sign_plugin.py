#!/usr/bin/env python3
"""Create a plugin signing key and sign plugin ZIP files with it.

    python scripts/sign_plugin.py new-key plugin-signing.key
    python scripts/sign_plugin.py sign plugin-signing.key my-plugin.zip

``new-key`` writes the private key and prints the public key to add to
``PLUGIN_TRUSTED_KEYS``. ``sign`` writes ``my-plugin.zip.sig``, whose contents go
in the "Signature" box when the plugin is installed. Keep the private key off
the portal server.
"""

from __future__ import annotations

import argparse
import base64
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

from app.core.plugin_signing import SIGNING_CONTEXT  # noqa: E402


def new_key(path: Path) -> None:
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    # O_EXCL: never overwrite a key that is already in use.
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(pem)
    public = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    print(f"Private key written to {path}. Add this public key to PLUGIN_TRUSTED_KEYS:")
    print(base64.b64encode(public).decode("ascii"))


def sign(key_path: Path, package: Path) -> None:
    key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise SystemExit(f"{key_path} is not a key made by this script")
    signature = key.sign(SIGNING_CONTEXT + package.read_bytes())
    output = package.with_name(package.name + ".sig")
    output.write_text(base64.b64encode(signature).decode("ascii") + "\n", encoding="ascii")
    print(f"Signature written to {output}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Create a plugin signing key and sign plugins.")
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("new-key", help="create a private key and print its public key")
    make.add_argument("key", type=Path)
    signer = commands.add_parser("sign", help="sign a plugin ZIP file")
    signer.add_argument("key", type=Path)
    signer.add_argument("package", type=Path)
    arguments = parser.parse_args()
    if arguments.command == "new-key":
        try:
            new_key(arguments.key)
        except FileExistsError:
            raise SystemExit(f"{arguments.key} already exists") from None
    else:
        sign(arguments.key, arguments.package)


if __name__ == "__main__":
    main()
