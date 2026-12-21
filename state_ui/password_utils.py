# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Хеширование паролей в формате, используемом авторизацией Panel."""

import hashlib
import hmac
import secrets


HASH_ITERATIONS = 310_000


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, HASH_ITERATIONS
    )
    return f"pbkdf2_sha256${HASH_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, iterations, salt, expected = encoded.split("$")
        if algorithm != "pbkdf2_sha256":
            return False
        actual = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt), int(iterations)
        )
        return hmac.compare_digest(actual, bytes.fromhex(expected))
    except (AttributeError, TypeError, ValueError):
        return False
