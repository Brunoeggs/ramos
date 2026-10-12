# Approved documentation assets

Files here are served by `api/documentation.py` to **any authenticated Ramos
role** and are shipped inside the application artifact — `git archive` already
includes `services/analytics/src`, so nothing in the packaging needs changing
and the EC2 host needs no document tooling of any kind.

Deliberately **not** under `api/static/`, which is mounted without
authentication for CSS, JavaScript and the logo. A document placed there would
be readable by anyone who guessed the URL.

## What belongs here

| File | Status |
|---|---|
| `ramos-dashboard-user-manual.pdf` | **NOT PRESENT — blocked.** See below. |

The Important Disclosures link is **not** a file. It renders
`advisor/disclosure.py::ADVISER_PRESENTATION_DISCLOSURE`, the firm's own
workbook text, which is the same string the advisor model sheet and the client
Excel workbook carry. One copy, so it cannot be updated in one place and not
the other.

## Why the user manual is not here

The supplied draft (`Ramos_Dashboard_User_Manual.pdf`, 31 pages, 15 images)
contains an MFA enrolment screenshot that exposes a **live second factor** for a
named account: a scannable TOTP QR code, the setup key in plaintext beneath it,
and the account address. Anyone holding the manual could enrol that secret and
produce valid codes indefinitely.

The document is also marked `Draft; not yet …` on its own Document Control page.

Before a manual is placed here:

1. The affected account's MFA must be reset — treat that secret as compromised
   whether or not the manual was ever distributed.
2. The screenshot must be replaced or redacted at the **image** level. Covering
   it with a box in Word is not enough; the original bitmap can survive in the
   PDF.
3. Every remaining screenshot must be reviewed. Only 4 of the 15 images were
   machine-readable here (the JPEG-encoded ones); the other 11 are
   Flate-encoded bitmaps that were **not** inspected, so the review is
   incomplete rather than clean.
4. Publication must be cleared, and the draft marking removed or kept
   deliberately.

`user_manual_published()` is a fact about the build: the route answers 404 with
an explanatory page until a file with the exact name above is present.
