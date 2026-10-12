# Documentation assets

Served by `api/documentation.py` and shipped inside the application artifact —
`git archive` already includes `services/analytics/src`, so nothing in the
packaging needs changing and the EC2 host needs no document tooling of any
kind. The bytes are already PDFs.

Deliberately **not** under `api/static/`, which is mounted without
authentication for CSS, JavaScript and the logo. A document placed there would
be readable by anyone who guessed the URL.

| Entry | Asset | Who may read it |
|---|---|---|
| User Manual | `ramos-dashboard-user-manual.pdf` — **NOT PRESENT, blocked** | any authenticated role |
| Important Disclosures | none — rendered from code | any authenticated role |
| Compliance Review Memorandum | `ramos-compliance-review-memorandum.pdf` | `audit.read` → ADMIN, OWNER |

Important Disclosures is **not** a file. It renders
`advisor/disclosure.py::ADVISER_PRESENTATION_DISCLOSURE`, the firm's own
workbook text, which is the same string the advisor model sheet and the client
Excel workbook carry. One copy, so it cannot be updated in one place and not
the other.

## The user manual is still blocked. Two reasons, and all 15 images are now read

**Every embedded image has been inspected** — the eleven Flate-encoded bitmaps
were decoded by inflating them, undoing the PNG row predictors and wrapping the
samples in a PNG header, using the standard library alone. No Pillow, no
PyMuPDF, no poppler, and nothing added to the application's dependencies. The
review is complete; there is no longer an "uninspected" set.

| Image | Content | Verdict |
|---|---|---|
| 1 | Sign-in page, empty fields | clean |
| **2** | **MFA enrolment: QR code, setup key, account address** | **BLOCKER** |
| 3, 9 | Models list | clean |
| 4, 5, 6 | Model sheet, summary, holdings table | clean |
| 7 | Fund drill-down | clean |
| 8 | Risk questionnaire, nothing answered | clean |
| 10 | Empty portfolio builder | clean |
| 11 | Analytics screen | clean |
| 12 | Scenarios screen | clean |
| 13 | Strategies optimiser | clean |
| **14** | **People admin: staff directory** | **see below** |
| 15 | Master enrichment admin | minor — a server file path |

Nothing resembling a client's personal information, an API key, an access token
or a recovery code appears in any of the fifteen. The portfolio figures are the
firm's own models.

### Blocker 1 — the MFA screenshot, and what is actually unresolved

The black-square redaction did **not** remove anything. Verified by extracting
the image stream from the redacted file: image 2 still contains the complete
enrolment screenshot. A shape drawn over a picture in Word is a separate
drawing operator — it changes what the page looks like and never touches the
bitmap, so anything reading the image rather than rendering the page recovers
the original.

The account is said to be a temporary test account. **That has not been
verified and cannot be verified from here.** The screenshot is of
`rcgplatform.com`, the production instance; this workstation reaches only the
local development database, where the address does not appear — which proves
nothing about production. Image 14 shows a People screen that does not list it
either, but that list is scrollable and only about nine of roughly fifteen
accounts are visible, so it is not evidence of absence.

Someone with production access must answer one question: **can that account
still authenticate?** If it is disabled or deleted, the exposed secret is inert
and this stops being a credential blocker — the screenshot is useful
instructional material and need not be replaced. If it can still authenticate,
an administrator must disable it or re-enrol its MFA first.

Until that is answered, the blocker stands.

### Blocker 2 — the staff directory

Image 14 is the People administration screen: real names, email addresses,
roles, two-factor status and last-sign-in times for the workspace's members,
including several accounts whose MFA reads `Setup required`.

This is a judgement call rather than an absolute, and it belongs to whoever
owns the document. The manual's audience is internal staff, who could open that
screen themselves — but a directory of who has not yet enrolled MFA is a
targeting aid, it travels wherever the PDF travels, and the intended audience
includes "approved internal reviewers" who may be external to the firm.

### Approval status

Separately from both: the manual is marked `Draft` on its own Document Control
page. Technical clearance and business or compliance approval are different
things, and this file records only the first. Nothing here changes the
document's status.

`user_manual_published()` is a fact about the build: the route answers 404 with
an explanatory page until a file with the exact name above is present.

## The memorandum is a confidential draft, and the route says so

It arrived as `ramos-important-disclosures.pdf`. That filename reads like an
approved client-facing disclosure and the document is not one — its own embedded
title is *Ramos Platform Compliance Review Memorandum*. It is stored here under
its real name because the filename travels in `Content-Disposition` and is what
a reviewer sees when they save it.

It carries **no embedded images**, so the failure mode above cannot apply to it.
Its text was *not* machine-scanned for credentials: it is a Chromium/Skia PDF
whose text is hex-encoded CID strings needing the font's ToUnicode CMap to
decode, and that was out of scope. What bounds the risk is the access rule, not
a scan.

### The limitation, stated rather than buried

**Ramos cannot distinguish an external legal or compliance reviewer from an
internal administrator.** There is no reviewer role and this release adds none.
`audit.read` is the nearest existing permission whose meaning is "may read the
platform's oversight material rather than operate it", and it is held by ADMIN
and OWNER only.

So granting a reviewer access means **giving them an Admin account**, which also
carries `user.manage`, `apikey.manage`, `portfolio.write` and every analytical
screen — far more than reading one PDF. If that is too wide a grant for the
people doing this review, the alternatives are to send them the file out of band
or to add a role, which is a separate, deliberate change.
