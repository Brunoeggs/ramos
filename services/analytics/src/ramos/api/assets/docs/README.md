# Documentation assets

Served by `api/documentation.py` and shipped inside the application artifact.
`git archive` already includes `services/analytics/src`, so nothing in the
packaging needs changing and the production host needs no Word, no LibreOffice
and no PDF conversion software — the bytes are already PDFs.

Deliberately **not** under `api/static/`, which is mounted without
authentication for CSS, JavaScript and the logo. A document placed there would
be readable by anyone who guessed the URL. These are protected application
assets reached only through authenticated, authorized routes.

| Entry | Asset | Who may read it |
|---|---|---|
| User Manual | `ramos-dashboard-user-manual.pdf` | any authenticated role |
| Important Disclosures | none — rendered from code | any authenticated role |
| Compliance Review Memorandum | `ramos-compliance-review-memorandum.pdf` | `audit.read` → ADMIN, OWNER |

## Important Disclosures is not a file

It renders `advisor/disclosure.py::ADVISER_PRESENTATION_DISCLOSURE`, the firm's
own workbook text, which is the same string the advisor model sheet and the
client Excel workbook carry. One copy, so it cannot be updated in one place and
not the other. Do not add a PDF for it without first deciding what becomes of
that constant.

## The user manual

Included at the document owner's authorization, who has confirmed that the
identities and credentials in its screenshots are **fictional demonstration
material**, not records of operational accounts. That clarification is recorded
here because an earlier review, which did not have it, read those screenshots
as live credentials and held the document back.

The PDF is byte-identical to the file supplied — nothing in it was edited,
re-exported or regenerated, and its Document Control wording is untouched. It
is marked a draft for internal operational and compliance review, which is what
it remains: inclusion in this internal release is not Centaurus or legal
approval, and none is claimed.

## The memorandum is a confidential draft

It arrived as `ramos-important-disclosures.pdf`. That filename reads like an
approved client-facing disclosure and the document is not one — its own embedded
title is *Ramos Platform Compliance Review Memorandum*. It is stored under its
real name because the filename travels in `Content-Disposition` and is what a
reviewer sees when they save it. **Do not rename it back.**

It is labelled "Confidential draft" in the rail, restricted to `audit.read`, and
is never presented as, or beside, the Important Disclosures text.

### The access limitation, stated rather than buried

Ramos cannot distinguish an external legal or compliance reviewer from an
internal administrator. There is no reviewer role and this release adds none.
`audit.read` is the nearest existing permission whose meaning is "may read the
platform's oversight material rather than operate it", and only ADMIN and OWNER
hold it.

So the rail link is for **existing authorized internal users**. External
reviewers receive the memorandum through a separate approved secure sharing
process — not by being given an Admin account, which would also carry
`user.manage`, `apikey.manage` and `portfolio.write`.

## Keep the root-level source PDFs out of the release

The originals at the repository root are gitignored with root-anchored patterns
(`/ramos-dashboard-user-manual.pdf`, `/ramos-important-disclosures.pdf`,
`/Ramos_Dashboard_User_Manual.pdf`). The anchor is what makes this work: the
copies in *this* directory are unaffected and are committed normally, so no
`.gitignore` exception is needed and none should be added. Loosening those
patterns would let the misleadingly named source file back into a release.
