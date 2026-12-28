# Security Policy

## Reporting a Vulnerability

If you discover a security vulnerability in **APISync**, please do **not** open a public GitHub issue with sensitive details. Instead, report it privately via GitHub Security Advisories or contact the maintainer directly.

## Built-in Security Controls

- **Zero plaintext credential storage**: Upstream tokens and group API keys are encrypted at rest with AES-256-GCM using a 32-byte host-mounted master key (`/run/secrets/vault.key`) and AAD bound to `(upstream_code, host, user_id, group, purpose)`.
- **Strict SSRF & redirect protection**: All outbound HTTP requests enforce HTTPS, reject private/loopback/link-local IP addresses, and disable redirects.
- **Strict Web Console CSP**: Zero inline scripts or styles (`script-src 'self'; style-src 'self'`), `HttpOnly` + `SameSite=Strict` cookies, CSRF header validation, and per-IP login rate limiting.
- **Read-only container runtime**: The provided `docker-compose.yml` runs as non-root UID `10001`, drops all Linux capabilities, mounts the root filesystem read-only, and binds Web UI to `127.0.0.1` by default.
