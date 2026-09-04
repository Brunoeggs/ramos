"""Passwords, session tokens, API keys and CSRF tokens.

Four kinds of secret, three different treatments, and the differences are the
point of the module.

**Passwords are hashed with Argon2id**, through `argon2-cffi`. The library
generates a unique salt per hash, encodes the parameters into the output string,
and verifies in constant time. Nothing here implements a hash, chooses a salt, or
compares two digests by hand — §5 forbids inventing cryptography and this module
takes that literally. Argon2id is the current OWASP first choice for password
storage, and its memory-hardness is what a GPU cannot buy its way past.

**Session tokens and API keys are random, not derived.** There is nothing to
guess and no key-stretching to do, so they are hashed with a plain SHA-256 before
storage. Argon2 on a 256-bit random token would cost 40 ms per request to defend
against a brute-force search of a space nobody can search; SHA-256 is the right
tool for a high-entropy secret and the wrong one for a password, which is why they
are not the same function.

**CSRF tokens are signed, not stored.** They carry the session they belong to and
an HMAC over it, so a token minted for one session cannot be replayed in another
and the server needs no per-form state to check one.

One thing that is *not* here: any function that logs, prints, formats or returns a
secret. `Issued` hands the plaintext back exactly once, at creation, and every
other type in this module holds only a hash.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass

from argon2 import PasswordHasher
from argon2 import exceptions as argon2_exceptions

#: Argon2id at the library's defaults: 64 MiB, three passes, four lanes, a 16-byte
#: random salt and a 32-byte tag. Measured on this machine at ~40 ms to hash and
#: ~37 ms to verify — slow enough to matter to an attacker with the file, fast
#: enough that a login does not feel broken. The parameters travel inside the
#: encoded hash, so raising them later re-verifies old hashes without a migration.
_hasher = PasswordHasher()

#: Below this a password is refused. A length floor is the only rule here: a
#: composition rule ("one capital, one digit") measurably pushes people toward
#: `Password1!` and buys nothing that length does not buy more of.
MINIMUM_PASSWORD_LENGTH = 12

#: Argon2 reads at most this much. Without a ceiling, a megabyte-long password is
#: a free way to make the server do a megabyte of hashing per request.
MAXIMUM_PASSWORD_LENGTH = 1024

#: 256 bits, url-safe. `token_urlsafe(32)` yields 43 characters.
_TOKEN_BYTES = 32

#: Prefix on every API key, so one found in a log or a config file is
#: recognisable as a Ramos credential and can be revoked without guessing.
API_KEY_PREFIX = "ramos_sk_"

#: How many characters of a key are stored in clear for display. Enough to tell
#: two keys apart in a list, far too few to reconstruct one.
API_KEY_LABEL_CHARS = 8


class WeakPassword(ValueError):
    """The password was refused before it was ever hashed."""


@dataclass(frozen=True, slots=True)
class Issued:
    """A newly minted secret: the plaintext, once, and what to store.

    The plaintext is on this object because the caller has to show it to somebody
    or set it in a cookie. It is never returned by any *read* path — there is no
    function in this codebase that turns a stored hash back into one of these.
    """

    secret: str
    hashed: str
    prefix: str = ""


# ------------------------------------------------------------------- passwords


def hash_password(password: str) -> str:
    """Refuse a weak password, then hash it. Never returns the input."""
    if not isinstance(password, str):
        raise WeakPassword("A password must be text.")
    if len(password) < MINIMUM_PASSWORD_LENGTH:
        raise WeakPassword(
            f"A password must be at least {MINIMUM_PASSWORD_LENGTH} characters. "
            "Length is what makes a password hard to guess; a short one with a "
            "symbol in it is not a long one."
        )
    if len(password) > MAXIMUM_PASSWORD_LENGTH:
        raise WeakPassword(
            f"A password may be at most {MAXIMUM_PASSWORD_LENGTH} characters."
        )
    return _hasher.hash(password)


def verify_password(stored: str | None, password: str) -> bool:
    """Check a password against a stored hash.

    Returns False for every kind of failure, including a user who has no password
    set — but only *after* doing the same work a real verification would do. An
    account with no credential that answers instantly is an account enumeration
    oracle: the attacker learns which addresses exist by timing alone, without ever
    seeing a different error message.
    """
    if not stored:
        _burn_time(password)
        return False
    try:
        _hasher.verify(stored, password)
        return True
    except argon2_exceptions.VerificationError:
        return False
    except argon2_exceptions.InvalidHashError:
        # A stored value that is not an Argon2 hash at all. Refusing is right;
        # so is not pretending this was an ordinary wrong password.
        return False


def needs_rehash(stored: str) -> bool:
    """True when the hash was made with weaker parameters than today's.

    Called after a successful login so that raising the cost later upgrades every
    account as its owner next signs in, rather than never.
    """
    try:
        return _hasher.check_needs_rehash(stored)
    except argon2_exceptions.InvalidHashError:
        return True


#: A throwaway hash of a fixed password, computed once. Verifying against it costs
#: the same as verifying against a real one, which is the whole purpose.
_DUMMY_HASH = _hasher.hash("ramos-timing-equalisation-placeholder")


def _burn_time(password: str) -> None:
    """Spend a verification's worth of time on a login that cannot succeed."""
    try:
        _hasher.verify(_DUMMY_HASH, password[:MAXIMUM_PASSWORD_LENGTH])
    except Exception:  # noqa: BLE001 - the result is discarded on purpose
        pass


# ------------------------------------------------------- session and API tokens


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def issue_session_token() -> Issued:
    """A new opaque session identifier.

    Opaque, and carrying nothing. A token that encodes a user id or a role is a
    token whose claims have to be validated on every request; one that encodes
    nothing is a lookup key, and the row it finds is the authority.
    """
    secret = secrets.token_urlsafe(_TOKEN_BYTES)
    return Issued(secret=secret, hashed=_sha256(secret))


def session_token_hash(secret: str) -> str:
    return _sha256(secret)


def issue_api_key() -> Issued:
    """A new API key: `ramos_sk_` + 256 random bits.

    The prefix is stored in clear so the key can be listed and identified. The
    rest exists in one place — the response that created it — and is not
    recoverable from anything this application stores.
    """
    body = secrets.token_urlsafe(_TOKEN_BYTES)
    secret = f"{API_KEY_PREFIX}{body}"
    return Issued(
        secret=secret,
        hashed=_sha256(secret),
        prefix=body[:API_KEY_LABEL_CHARS],
    )


def api_key_hash(secret: str) -> str:
    return _sha256(secret)


def looks_like_api_key(value: str) -> bool:
    """Cheap shape check, before spending a database round trip on a lookup."""
    return value.startswith(API_KEY_PREFIX) and len(value) > len(API_KEY_PREFIX) + 20


# -------------------------------------------------------------------- CSRF


def csrf_token(session_secret: str, signing_key: str) -> str:
    """A token bound to one session.

    Derived rather than stored: HMAC(signing_key, session_token). The binding is
    what stops a valid token from one session being posted into another — the
    "cross-session token" case §86 asks for — and deriving rather than storing
    means a form that sits open in a tab stays valid exactly as long as the session
    behind it does, with no separate expiry to get wrong.
    """
    return hmac.new(
        signing_key.encode("utf-8"),
        f"csrf:{session_secret}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def csrf_valid(token: str | None, session_secret: str, signing_key: str) -> bool:
    """Constant-time comparison. A short-circuiting `==` leaks the token bytewise."""
    if not token:
        return False
    return hmac.compare_digest(token, csrf_token(session_secret, signing_key))
