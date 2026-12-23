"""A homemade https certificate, so phones let the page use their motion sensors.

Phones only share motion sensors (tilt steering) with secure pages. Nobody
vouches for this certificate, so each phone shows a warning the first time.
It's made with the `openssl` command and kept next to the track map.
"""

from __future__ import annotations

import logging
import os
import shutil
import ssl
import subprocess
from pathlib import Path

log = logging.getLogger(__name__)

DAYS = 397  # Apple refuses longer ones


def ssl_context(folder: Path, ip: str) -> ssl.SSLContext | None:
    """A server context for https://<ip>, or None if it can't be made."""
    cert, key = folder / f"https-{ip}.crt", folder / f"https-{ip}.key"
    if not _still_good(cert, key) and not _create(cert, key, ip):
        return None
    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        return ctx
    except (OSError, ssl.SSLError) as e:
        log.warning("No https: could not load %s: %s", cert, e)
        return None


def _still_good(cert: Path, key: Path) -> bool:
    if not (cert.exists() and key.exists()):
        return False
    check = subprocess.run(["openssl", "x509", "-checkend", "86400", "-noout", "-in", str(cert)], capture_output=True) \
        if shutil.which("openssl") else None
    return check is None or check.returncode == 0


def _create(cert: Path, key: Path, ip: str) -> bool:
    if not shutil.which("openssl"):
        log.info("No https page (for tilt steering): the openssl command isn't installed")
        return False
    try:
        cert.parent.mkdir(parents=True, exist_ok=True)
        os.close(os.open(key, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600))  # private before it has contents
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", str(DAYS), "-subj", "/CN=OpenDrive",
             "-addext", f"subjectAltName=IP:{ip},DNS:localhost", "-addext", "extendedKeyUsage=serverAuth",
             "-keyout", str(key), "-out", str(cert)],
            check=True, capture_output=True, timeout=30)
        return True
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("No https page (for tilt steering): %s", e)
        cert.unlink(missing_ok=True)
        key.unlink(missing_ok=True)
        return False
