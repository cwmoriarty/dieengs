from __future__ import annotations

import io
from urllib.parse import quote

import segno


def build_onboarding_url(base_url: str, *, api_key: str | None = None) -> str:
    """Build the browser dashboard URL, optionally carrying a fragment token for QR login."""
    clean = base_url.strip().rstrip("/")
    if api_key:
        return f"{clean}/#token={quote(api_key, safe='')}"
    return clean


def render_terminal_qr(payload: str) -> str:
    """Render a compact UTF-8 terminal QR code suitable for SSH and Proxmox consoles."""
    qr = segno.make(payload, error="m")
    buf = io.StringIO()
    qr.terminal(out=buf, compact=True)
    return buf.getvalue()
