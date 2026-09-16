"""Authenticated encryption for the one secret this system cannot hash.

**Why this module exists at all, stated plainly, because "we encrypt it" is the
kind of sentence that hides a design.** Every other credential Ramos holds is
one-way hashed: `password_hash` and `api_key.key_hash` are compared, never read
back, and `db/platform.py` says so in its own header. A TOTP secret cannot be
one of those. The server must recompute `HMAC(secret, time_step)` on every
challenge, so it needs the secret itself, which means the only honest question
is what protects it in a database file, a snapshot, or a logical backup.

The answer is AES-256-GCM under a key that is not in the database.

WHAT THIS IS AND IS NOT WORTH. Encryption at rest defends the backup, the
snapshot, the replica and the stolen dump -- everything that separates the
ciphertext from the key. It does NOT defend a compromised application process,
which by construction holds both. That is the same bargain the session secret
already makes, it is the bargain every server-side TOTP implementation makes,
and it is worth stating so nobody later reads this module as more than it is.

FOUR RULES, each of which the surrounding spec calls out by name:

* **The key is never in this repository, this artifact, or this database.** It
  arrives as `RAMOS_MFA_KEY`, through the same SSM Parameter Store path that
  already carries `RAMOS_SESSION_SECRET` -- see `deploy/aws/fetch-secrets.sh`.
* **It is never derived from a password**, and never from the session secret.
  Key separation is not a nicety here: rotating `RAMOS_SESSION_SECRET` is an
  ordinary operational act, and if MFA hung off it every advisor's authenticator
  would silently stop working at the moment somebody did the responsible thing.
* **The envelope is versioned**, so rotation is a migration rather than a guess.
  A stored value says which key and which scheme produced it.
* **It fails closed.** A missing key, a truncated ciphertext, a wrong key, a
  flipped bit: every one raises, and the caller denies authentication. There is
  no branch anywhere below that returns plaintext when something is wrong.

WHY GCM RATHER THAN CBC-PLUS-HMAC. Integrity is not optional for this value. An
attacker with write access to `user_mfa.secret` but no key could, under an
unauthenticated mode, flip bits and turn an enrolled factor into a secret they
chose. GCM refuses: the tag is checked before any plaintext is returned, and
`InvalidTag` is indistinguishable from any other failure to the caller.
"""

from __future__ import annotations

import base64
import os
import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

#: The envelope version. It is the FIRST field of every stored value, so a
#: reader knows what it is holding before it tries to interpret the rest. A
#: future rotation ships v2 and keeps the v1 branch until the last row is
#: migrated; nothing has to guess, and a half-migrated table stays readable.
VERSION = "v1"

#: AES-256. The key is 32 bytes and the module refuses anything else rather than
#: silently accepting a shorter, weaker one -- a 16-byte value would still be a
#: valid AES key and would quietly halve the strength nobody asked to reduce.
KEY_BYTES = 32

#: 96 bits, the size GCM is specified and optimised for. Random per message:
#: at this volume (one write per enrolment) the collision probability is
#: negligible, and a counter would need state this module deliberately has none
#: of -- production runs two uvicorn workers and a per-process counter would
#: repeat across them, which is the one failure GCM does not survive.
NONCE_BYTES = 12

#: Binds the ciphertext to its purpose. A value encrypted as a TOTP secret
#: cannot be moved to some future field that also uses this module and be
#: decrypted there: the tag covers this string, so a mismatched context fails
#: exactly as a corrupted ciphertext does.
AAD_TOTP = b"ramos.mfa.totp.v1"


class SecretBoxError(Exception):
    """Something about the key or the ciphertext was wrong.

    Deliberately ONE exception for every failure. The caller's only correct
    response is to deny, so distinguishing "wrong key" from "corrupt payload"
    in the type would offer a choice that does not exist -- and any message that
    reached a user would tell them which of the two it was.
    """


def _b64d(raw: str) -> bytes:
    """Decode a key or field, refusing anything that is not clean base64."""
    try:
        return base64.b64decode(raw, validate=True)
    except Exception as exc:
        raise SecretBoxError("value is not valid base64") from exc


def load_key(raw: str | None) -> bytes:
    """Turn the configured `RAMOS_MFA_KEY` into a usable key, or refuse.

    NO FALLBACK, NO DEFAULT, NO GENERATED-ON-FIRST-USE. A key this module
    invents would be different in each worker and lost on restart, which would
    present as "everybody's authenticator broke" rather than as a configuration
    error. An absent key is a deployment that is not ready to hold second
    factors, and it says so.
    """
    if not raw or not raw.strip():
        raise SecretBoxError(
            "RAMOS_MFA_KEY is not set. Multi-factor authentication cannot store "
            "secrets without it. Generate one with: "
            "python -c \"import base64,os;print(base64.b64encode(os.urandom(32)).decode())\""
        )
    key = _b64d(raw.strip())
    if len(key) != KEY_BYTES:
        raise SecretBoxError(
            f"RAMOS_MFA_KEY decodes to {len(key)} bytes; AES-256 needs {KEY_BYTES}."
        )
    return key


def generate_key() -> str:
    """A fresh key, for an operator to place in SSM. Never called by the app."""
    return base64.b64encode(os.urandom(KEY_BYTES)).decode("ascii")


def seal(plaintext: bytes, key: bytes, *, aad: bytes = AAD_TOTP) -> str:
    """Encrypt, and return the versioned envelope as text.

        v1.<base64 nonce>.<base64 ciphertext+tag>

    Text rather than bytea because every other credential column in this schema
    is `text`, and a `bytea` here would be the one column whose handling differs
    in psycopg, in a dump, and in every ad-hoc query an operator ever writes.
    """
    if len(key) != KEY_BYTES:
        raise SecretBoxError("key is not 32 bytes")
    nonce = secrets.token_bytes(NONCE_BYTES)
    sealed = AESGCM(key).encrypt(nonce, plaintext, aad)
    return ".".join(
        (
            VERSION,
            base64.b64encode(nonce).decode("ascii"),
            base64.b64encode(sealed).decode("ascii"),
        )
    )


def open_(envelope: str | None, key: bytes, *, aad: bytes = AAD_TOTP) -> bytes:
    """Decrypt, or raise. There is no third outcome.

    Every malformed shape below reaches the same `SecretBoxError`, so a caller
    cannot accidentally treat "no row" and "wrong key" differently, and a user
    never learns which one happened.
    """
    if not envelope:
        raise SecretBoxError("no ciphertext")
    parts = envelope.split(".")
    if len(parts) != 3:
        raise SecretBoxError("malformed envelope")
    version, nonce_b64, sealed_b64 = parts
    if version != VERSION:
        # An unknown version is refused rather than attempted. When v2 exists
        # this becomes a branch; until then, a value claiming to be v2 is either
        # corruption or something nobody in this codebase wrote.
        raise SecretBoxError(f"unsupported envelope version {version!r}")
    nonce = _b64d(nonce_b64)
    sealed = _b64d(sealed_b64)
    if len(nonce) != NONCE_BYTES:
        raise SecretBoxError("wrong nonce length")
    if len(key) != KEY_BYTES:
        raise SecretBoxError("key is not 32 bytes")
    try:
        return AESGCM(key).decrypt(nonce, sealed, aad)
    except InvalidTag as exc:
        # The tag failed: wrong key, wrong AAD, or a modified ciphertext. GCM
        # returns no plaintext in any of those cases, which is the property this
        # mode was chosen for.
        raise SecretBoxError("ciphertext failed authentication") from exc
    except Exception as exc:
        raise SecretBoxError("ciphertext could not be opened") from exc
