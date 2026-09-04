# Deployment scripts

`deploy-elevated.ps1` — every step needing Administrator, in one reviewed pass.
`set-hostname.ps1` — writes the production hostname everywhere. No elevation.
`backup.ps1` — the database backup, and the restore drill that verifies it.
`start.ps1` — the development launcher. Not for production; see docs/deployment.md.

## These files are deliberately pure ASCII

Windows PowerShell 5.1 decodes a script **without a byte-order mark as ANSI**,
not UTF-8. An em dash written as UTF-8 then arrives as three mojibake
characters, and if it happens to sit inside a string the parser loses the
terminator and the script fails with a dozen confusing errors pointing at the
wrong lines.

Adding a BOM would also fix it, and is worse: the same PowerShell that needs a
BOM in a `.ps1` writes one into every file it produces, and `.env` must NOT have
one — Python's loader reads it with `encoding="utf-8"`, which does not strip a
BOM, so the first key silently never loads. Keeping the scripts ASCII avoids
having to hold two opposite rules in mind.
