"""OCC option symbols: parse and format. Pure.

`SPY260819P00769000` is the industry standard identifier — root, then `YYMMDD`,
then `C` or `P`, then the strike in thousandths on eight digits. The vendor returns
it as `option_symbol` on every contract, and it is the only stable identity an
option has: strike and expiry alone do not distinguish a contract from an adjusted
one, and the root is not always the underlying's ticker.

Parsing is strict. A symbol that does not match returns `None` rather than a
best guess, because the failure mode of a lenient parser here is a position
attributed to the wrong contract — same expiry, different strike by a factor of a
thousand — which prices without complaining.
"""

from __future__ import annotations

import re
from datetime import date

from ramos.options.types import STANDARD_MULTIPLIER, OptionContract, OptionRight

#: Root (1-6 letters, and a digit is legal in some adjusted roots), six-digit date,
#: right, eight-digit strike in thousandths.
_OCC = re.compile(r"^([A-Z][A-Z0-9]{0,5})(\d{6})([CP])(\d{8})$")

#: Strikes are quoted in thousandths of a currency unit.
STRIKE_SCALE = 1000.0

#: OCC dates are two-digit years. The listed-option universe runs a few years
#: forward at most, so the whole two-digit space maps to 2000-2099 without
#: ambiguity — there are no twentieth-century contracts to confuse it with.
_CENTURY = 2000


def parse(symbol: str, *, multiplier: float = STANDARD_MULTIPLIER) -> OptionContract | None:
    """An `OptionContract` from an OCC symbol, or `None` if it is not one."""
    if not symbol:
        return None
    match = _OCC.match(symbol.strip().upper())
    if match is None:
        return None
    root, ymd, right, strike = match.groups()
    try:
        expiry = date(
            _CENTURY + int(ymd[0:2]), int(ymd[2:4]), int(ymd[4:6])
        )
    except ValueError:
        # A well-formed symbol carrying an impossible date — month 13, or the
        # thirty-first of February. Refused rather than clamped.
        return None
    return OptionContract(
        symbol=symbol.strip().upper(),
        underlying=root,
        expiry=expiry,
        strike=int(strike) / STRIKE_SCALE,
        right=OptionRight.CALL if right == "C" else OptionRight.PUT,
        multiplier=multiplier,
    )


def format_symbol(
    underlying: str, expiry: date, strike: float, right: OptionRight
) -> str:
    """The OCC symbol for a contract. The inverse of `parse`."""
    thousandths = round(strike * STRIKE_SCALE)
    return (
        f"{underlying.strip().upper()}"
        f"{expiry.strftime('%y%m%d')}"
        f"{right.letter}"
        f"{thousandths:08d}"
    )


def looks_like_option(symbol: str) -> bool:
    """Is this an option symbol? Used to choose a valuation path.

    **Delegates to `parse` rather than to the pattern.** The first version matched
    the regex alone, which meant `SPY261332C00610000` — the thirteenth month —
    looked like an option and then failed to parse as one. Two functions
    disagreeing about what an option is sends a holding down the option path and
    leaves it with no contract at the end of it; the valuation difference between
    the two paths is a factor of the multiplier, so this is the last place to
    tolerate an approximate answer.
    """
    return parse(symbol) is not None
