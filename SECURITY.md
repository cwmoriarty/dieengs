# Security Policy

## Supported Versions

Security fixes are released on the latest `v0.1.x` tag (and future `v1.x` releases) across GitHub Releases, `ghcr.io/cwmoriarty/dieengs`, and the signed OPNsense `os-dieengs` package repository.

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities.

1. Use GitHub's **Security > Advisories > Report a vulnerability** form on `https://github.com/cwmoriarty/dieengs`, or
2. Email `cwm@cwmoriarty.com` with the subject `[DieEngs Security]` and reproduction details.

We aim to acknowledge reports within 48 hours and release a fix promptly once reproduced.

## Security Model & Operator Responsibilities

- **LAN-only by design:** DieEngs binds to your LAN interface on OPNsense and serves plain HTTP for local speed and Apple Shortcuts compatibility. Do not port-forward port `8000` directly to the internet. For remote access, use WireGuard, Tailscale, or a TLS reverse proxy.
- **Authentication:** Always run with `DIEENGS_API_KEY` set (generated automatically by the OPNsense plugin, Proxmox LXC installer, and Docker Compose `DIEENGS_AUTO_AUTH=1`). The Web UI exchanges your key for an `HttpOnly; SameSite=Strict` HMAC-signed cookie (`dieengs_session`). Rotating `DIEENGS_API_KEY` immediately invalidates all browser sessions.
- **Brute-force protection:** Failed Bearer, login, cookie, and `/hooks/{token}` attempts are rate-limited per client IP (`429 Too Many Requests`).
- **Least privilege:** On OPNsense and Proxmox LXC, DieEngs runs as an unprivileged `dieengs` user. USB access on OPNsense is scoped strictly to Bluetooth HCI class (`0xe0/0x01/0x01`) nodes via `devd` and `devfs`.
- **Physical actuators & smart locks:** DieEngs is unofficial community software. Do not rely on it as the sole control for life-safety systems, unattended hazardous machinery, or high-security physical access control. Always maintain a mechanical key or physical override on smart locks.

## OPNsense Repository Signing Key Rotation & Revocation

The `os-dieengs` FreeBSD/OPNsense package repository is cryptographically signed using `pkg` `FINGERPRINTS` (`opnsense/pkg/repo.pub` and `opnsense/pkg/fingerprint`).

If `OPNSENSE_REPO_PRIVATE_KEY` is ever rotated or compromised:

1. Generate a new RSA-4096 keypair (`openssl genrsa -out repo.key 4096 && openssl rsa -in repo.key -pubout -out opnsense/pkg/repo.pub`).
2. Compute the new SHA-256 fingerprint (`sha256 -q opnsense/pkg/repo.pub`) and update `opnsense/pkg/fingerprint` and `opnsense/pkg/add-repo.sh`.
3. Publish the revoked fingerprint file to `/usr/local/etc/pkg/fingerprints/dieengs/revoked/` via a security advisory and update `OPNSENSE_REPO_PRIVATE_KEY` in GitHub Actions Secrets.
4. Trigger `.github/workflows/opnsense-repo.yml` to re-sign and publish all ABI catalogs.
