# Security policy

## Reporting a vulnerability

Please do not open a public issue. Use GitHub's private vulnerability reporting (the repository's **Security** tab ▸
**Report a vulnerability**) and include the version, how to reproduce, and what an attacker gains.

## What is in scope

* **The browser view** (`--web`): login, session cookies, lock-out, the input endpoint, TLS handling. Its design and limits are
  described in the README (*Browser view*) and `docs/ARCHITECTURE.md`.
* **Automation buttons**: they run shell commands the user configured. The application does not sandbox them; a way to run a
  command that the user did not configure is a vulnerability.
* **Supply control**: a way to make the PPK2, an Otii Arc or a power supply drive a voltage, current or output state the user did not start.
  An oscilloscope (OWON VDS1022) powers nothing; the one output it has is the MULTI port's TTL level (*out high* / *out low*), switched only by the user, and its flash memory is never written.
* **Recording files**: opening a crafted recording must not execute code or write outside the recording folder.

## Known properties (not vulnerabilities)

* Without `--web-cert` / `--web-key` the browser view is plain HTTP, the password included. Use TLS or an SSH tunnel on
  networks you do not control.
* Whoever signs in to an interactive browser view can operate the instrument and run automation buttons; use
  `--web-view-only` to restrict a viewer to watching.
* `Ampersift.exe` is not code-signed.
