# Service logs

Empty on purpose, and committed so it exists before it is needed.

`docs/deployment.md` §9 points NSSM's `AppStdout` and `AppStderr` at
`logs/app.log` and `logs/app.err.log`. **NSSM does not create a missing
directory for those** — following the deployment steps in order against a repo
without this folder either silently drops the redirection or fails the service
start, depending on the NSSM build. Neither failure names the cause.

The log files themselves are gitignored; this file is not, so the directory
survives a fresh clone.

The application configures no Python logging of its own, so uvicorn's own output
— redirected here — is the only application log. Security events go somewhere
else entirely: the append-only `audit_event` table, protected by a database
trigger, readable in the application by an administrator.

Restrict this directory the same way as `.env`:

```powershell
icacls "logs" /inheritance:r
icacls "logs" /grant "SYSTEM:(OI)(CI)F" "Administrators:(OI)(CI)F" "RamosService:(OI)(CI)M"
```
