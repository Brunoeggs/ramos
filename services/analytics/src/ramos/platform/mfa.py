"""TOTP and recovery codes: the arithmetic, with no I/O and no database.

Pure, like `platform/policy.py` and `platform/credentials.py` next to it. Nothing
here reads a connection, a request or a clock it was not given -- which is what
makes the replay rule and the skew window testable at the second rather than by
waiting for one to pass.

**The cryptography is `pyotp`'s, deliberately.** Writing RFC 6238 by hand is six
lines of `hmac` and a truncation, and that is exactly why people do it; the parts
that go wrong are the base32 handling, the byte order, the digit modulus and the
comparison, none of which announce themselves when they are subtly wrong. A code
that verifies against Google Authenticator is the only test that matters, and an
interoperable library is how that is arrived at rather than hoped for.

WHAT THIS MODULE REFUSES TO DO:

* It never logs, prints, or formats a secret into an exception. The one function
  that returns an `otpauth://` URI returns it to a caller that renders it once,
  on the enrolment page, and nowhere else.
* It never decides whether a factor is enrolled. That is a database fact and
  lives in `db/platform.py`; this module is handed a secret and a code.
* It never stores a recovery code in a form it could read back.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
from dataclasses import dataclass
from enum import Enum
from urllib.parse import quote

import pyotp

#: Standard interoperable parameters. Every mainstream authenticator assumes
#: these and several will silently ignore the URI's own parameters, so changing
#: any of them here is a decision about which apps stop working.
DIGITS = 6
PERIOD_SECONDS = 30
ALGORITHM = "SHA1"

#: What the advisor sees as the account's issuer in their authenticator list.
ISSUER = "Ramos"

#: ONE STEP EITHER SIDE, which is a window of about 90 seconds in total.
#:
#: The tension is real and worth naming: too tight and an advisor whose phone
#: clock drifts by a minute can never sign in, which is a support call and a
#: locked-out user; too loose and a code observed over somebody's shoulder stays
#: usable for minutes. RFC 6238 §5.2 recommends at most one step, and one step
#: is what mainstream servers use.
SKEW_STEPS = 1

#: Recovery codes. Ten is the conventional number -- enough that losing a phone
#: is survivable without printing a page nobody stores safely.
RECOVERY_CODE_COUNT = 10
#: 10 groups of 5 base32 characters => 25 chars => ~116 bits. Far beyond guessing,
#: and the grouping is for a human copying it off a screen.
RECOVERY_GROUPS = 5
RECOVERY_GROUP_LEN = 5
#: Crockford-ish: no I, L, O, U -- the characters people mistype from paper.
_RECOVERY_ALPHABET = "ABCDEFGHJKMNPQRSTVWXYZ23456789"


class MfaStatus(str, Enum):
    """The three states an account can be in, and only three.

    `NOT_ENROLLED` is the ABSENCE of a row rather than a value in one, which is
    what makes the migration a no-op for every existing account: they are all
    already in it.
    """

    NOT_ENROLLED = "not_enrolled"
    #: A secret exists and has been shown. It authenticates NOTHING.
    PENDING = "pending"
    #: Proved by a submitted code. This is an enrolled factor.
    ACTIVE = "active"


@dataclass(frozen=True, slots=True)
class MfaFactor:
    """One account's factor as stored. The secret is still SEALED here.

    The envelope is carried rather than the plaintext so that a caller which
    only needs the status -- the admin screen, for instance -- never causes a
    decryption and never holds a secret it has no use for.
    """

    user_id: str
    status: MfaStatus
    sealed_secret: str
    last_step: int | None = None

    @property
    def is_active(self) -> bool:
        return self.status is MfaStatus.ACTIVE


@dataclass(frozen=True, slots=True)
class Challenge:
    """A live password-verified-but-incomplete challenge."""

    id: str
    user_id: str
    tenant_id: str | None
    purpose: str

    @property
    def is_enrolment(self) -> bool:
        return self.purpose == "enroll"


@dataclass(frozen=True, slots=True)
class Verification:
    """The outcome of checking one code.

    `step` is carried because the caller must persist it: rejecting a replay
    needs to know WHICH step was accepted, and recomputing it outside this
    module would be a second implementation of the same arithmetic.
    """

    ok: bool
    step: int | None = None
    reason: str = ""


def new_secret() -> str:
    """A fresh base32 TOTP secret.

    `pyotp.random_base32()` draws from `secrets` and returns the 32-character
    (160-bit) form every authenticator accepts.
    """
    return pyotp.random_base32()


def current_step(at: float | None = None) -> int:
    """The RFC 6238 time step for an instant. Injectable, so tests need no sleep."""
    now = time.time() if at is None else at
    return int(now // PERIOD_SECONDS)


def provisioning_uri(secret: str, *, account: str, issuer: str = ISSUER) -> str:
    """The `otpauth://` URI an authenticator scans.

    BUILT BY `pyotp`, then checked rather than trusted: the account label is
    user-controlled (it is an email address) and a stray `?` or `#` in it would
    otherwise move everything after it into a different URI component. pyotp
    percent-encodes, and the assertion below is what makes that a guarantee this
    module states rather than a behaviour it inherits.

    THE RETURNED VALUE IS A SECRET. It contains the shared key in full. It is
    rendered once, on the enrolment page, and must never reach a log, an audit
    row, a query string, or a third-party QR service.
    """
    uri = pyotp.TOTP(
        secret, digits=DIGITS, interval=PERIOD_SECONDS
    ).provisioning_uri(name=account, issuer_name=issuer)
    # The label and issuer must be inside their own components. If either
    # contains an un-encoded delimiter the URI is not the one we think it is.
    assert uri.startswith("otpauth://totp/"), uri[:24]
    assert quote(account, safe="") in uri or quote(account, safe="@") in uri, (
        "the account label was not encoded into the provisioning URI"
    )
    return uri


def verify(
    secret: str,
    code: str,
    *,
    last_step: int | None = None,
    at: float | None = None,
) -> Verification:
    """Check one submitted code against one secret.

    THREE RULES, IN ORDER, and the order is what makes the third meaningful:

    1. The code must be six digits. Anything else is refused before any
       comparison happens, so a caller cannot spend the cryptographic path on
       obvious rubbish.
    2. It must match within +/- `SKEW_STEPS`. `pyotp.verify(valid_window=)` does
       the comparison with `hmac.compare_digest`, so a timing signal cannot leak
       which digits were right.
    3. **Its step must be strictly newer than the last accepted one.** This is
       the replay guard, and it is checked LAST on purpose: checking it first
       would refuse a replayed code with a different message than a wrong one,
       and the difference is observable.

    RAMOS'S CONTRACT, stated without appeal to anybody else's implementation:

        Once a time step has been successfully accepted for an account, that
        step and every older one must never authenticate that account again.

    A note on what that costs, because it is not free: an advisor who signs in,
    signs out, and signs straight back in within the same 30-second step must
    wait for the next code. That is the price of a code not being usable twice,
    and it is a deliberate trade rather than an oversight.
    """
    code = (code or "").strip().replace(" ", "")
    if len(code) != DIGITS or not code.isdigit():
        return Verification(False, reason="malformed")

    totp = pyotp.TOTP(secret, digits=DIGITS, interval=PERIOD_SECONDS)
    now = time.time() if at is None else at
    if not totp.verify(code, for_time=now, valid_window=SKEW_STEPS):
        return Verification(False, reason="mismatch")

    # Which step actually matched. Searched over the same window pyotp accepted,
    # so the recorded step is the one that was used rather than merely the
    # current one -- a code accepted from the previous step must not let the
    # step counter jump forward and invalidate the codes between.
    here = current_step(now)
    matched: int | None = None
    for offset in range(-SKEW_STEPS, SKEW_STEPS + 1):
        step = here + offset
        if hmac.compare_digest(totp.at(step * PERIOD_SECONDS), code):
            matched = step
            break
    if matched is None:  # pragma: no cover - pyotp said yes; belt and braces
        return Verification(False, reason="mismatch")

    if last_step is not None and matched <= last_step:
        return Verification(False, step=matched, reason="replay")

    return Verification(True, step=matched)


# ------------------------------------------------------------- recovery codes


def new_recovery_codes(count: int = RECOVERY_CODE_COUNT) -> list[str]:
    """Fresh single-use codes, in the form the advisor is shown once.

    `secrets.choice` rather than `random`: these are credentials, and the
    difference between the two modules is the difference between unguessable
    and reproducible.
    """
    codes = []
    for _ in range(count):
        groups = [
            "".join(
                secrets.choice(_RECOVERY_ALPHABET) for _ in range(RECOVERY_GROUP_LEN)
            )
            for _ in range(RECOVERY_GROUPS)
        ]
        codes.append("-".join(groups))
    return codes


def normalize_recovery_code(code: str) -> str:
    """What the user typed, reduced to what was generated.

    Hyphens, spaces and case are presentation. Normalising before hashing is why
    a code copied out of a password manager with different spacing still works,
    and why the hash of a code is stable across the ways people paste it.
    """
    return "".join((code or "").split()).replace("-", "").upper()


def hash_recovery_code(code: str, *, salt: str) -> str:
    """A slow-ish, salted hash of one recovery code.

    NOT Argon2, and the reason is a property of the input rather than laziness.
    These codes carry ~116 bits of uniform entropy, so the offline attack a
    password KDF exists to slow down is already computationally impossible; what
    matters here is that the stored value is not reversible and not comparable
    across accounts. The salt is the account's own id, so the same code
    generated for two users hashes differently and a stolen hash cannot be
    matched against another account's.

    SHA-256 over a per-account salt is the same choice made for session tokens
    a few modules over, and for the same reason.
    """
    normalized = normalize_recovery_code(code)
    if not normalized:
        return ""
    digest = hashlib.sha256()
    digest.update(salt.encode("utf-8"))
    digest.update(b"\x00")
    digest.update(normalized.encode("utf-8"))
    return base64.b64encode(digest.digest()).decode("ascii")
