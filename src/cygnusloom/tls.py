"""TLS setup that runs once, before anything needs a secure connection."""

from __future__ import annotations

import logging
import ssl

logger = logging.getLogger(__name__)

_warmed = False


def warm_tls_context() -> None:
    """Create the process's first TLS context, absorbing a one-time OpenSSL failure.

    The first `SSL_CTX_new` in a process can fail with "unknown error (_ssl.c:3036)": a
    uv-managed Python (python-build-standalone) links its own OpenSSL but can read the host's
    OpenSSL configuration, and a distribution configuration it does not understand (Fedora's
    `rh-allow-sha1-signatures`, for example) fails the load. The next context works, so warm
    one at startup and keep the failure out of the first turn.
    """
    global _warmed
    if _warmed:
        return
    _warmed = True
    try:
        ssl.create_default_context()
    except ssl.SSLError as exc:
        logger.warning(
            "could not create the first TLS context (%s); secure connections can still work", exc
        )
