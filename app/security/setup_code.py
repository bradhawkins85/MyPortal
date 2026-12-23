"""The code that proves whoever creates the first account runs the server.

Until an account exists, anyone who can open the portal could otherwise become
its super administrator. The code is worked out from ``SESSION_SECRET``, so
every process agrees on it and nothing has to be stored; read it on the server
with ``python manage.py setup-code``.
"""

from __future__ import annotations

import base64
import hashlib
import hmac

from app.core.config import get_settings

_PURPOSE = b"myportal-first-administrator-v1"
_CODE_BYTES = 10


def get_setup_code() -> str:
    digest = hmac.new(get_settings().secret_key.encode("utf-8"), _PURPOSE, hashlib.sha256).digest()
    code = base64.b32encode(digest[:_CODE_BYTES]).decode("ascii")
    return "-".join(code[start : start + 4] for start in range(0, len(code), 4))


def is_setup_code(value: str) -> bool:
    typed = "".join(value.split()).replace("-", "").upper()
    expected = get_setup_code().replace("-", "")
    return hmac.compare_digest(typed.encode("utf-8"), expected.encode("utf-8"))
