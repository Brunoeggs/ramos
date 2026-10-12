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

## The user manual is still blocked — the redaction did not remove anything

A black-square redaction was applied and **the secret survived it**. Verified by
extracting the embedded image stream from the redacted file: image 2 of 15 still
contains the full MFA enrolment screenshot — a scannable TOTP QR code, the setup
key in plaintext beneath it, and the account address.

This is the expected failure mode and the reason this section exists. A shape
drawn over a picture in Word is a *separate drawing operator*. It changes what
the page looks like and does not touch the bitmap underneath, so anything that
reads the image rather than rendering the page — `pdfimages`, any PDF library,
a browser's own extraction, this repository's twenty-line extractor — recovers
the original untouched.

Before a manual is placed here:

1. **Reset the affected account's MFA.** That secret has been in two circulated
   drafts; treat it as compromised regardless of what ships.
2. **Replace the screenshot at the source** — retake it on a throwaway
   enrolment, or delete the picture in Word and insert a clean one. Do not
   cover, box, highlight or crop the existing one: Word's crop is also
   non-destructive and leaves the full bitmap embedded.
3. **Re-verify after export**, by extracting the images from the finished PDF
   rather than by looking at the page.
4. **Review the other screenshots.** Only 4 of the 15 images have been
   machine-read here (the JPEG-encoded ones); the other 11 are Flate-encoded
   bitmaps that were not inspected. The review is incomplete, not clean.
5. Clear the draft marking on its Document Control page, or keep it knowingly.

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
