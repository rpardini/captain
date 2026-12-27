"""HTTP fetching with retries on transient failures (urllib only).

Kept out of the modules hashed into the build-cache keys (see ``cache/_keys.py``), so
retry tuning doesn't rebuild anything.
"""

from __future__ import annotations

import http.client
import logging
import random
import ssl
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import BinaryIO, TypeVar

from captain import progress

log = logging.getLogger(__name__)

ATTEMPTS = 5
_BACKOFF_BASE = 2.0  # seconds; doubles after every failed attempt
_RETRY_AFTER_MAX = 60.0  # seconds
_CHUNK_SIZE = 1 << 16

T = TypeVar("T")


def _is_transient(exc: Exception) -> bool:
    # HTTPError is a URLError, which is an OSError: most specific first.
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in (408, 429) or exc.code >= 500
    if isinstance(exc, urllib.error.URLError):
        return not isinstance(exc.reason, ssl.SSLCertVerificationError)
    if isinstance(exc, ssl.SSLCertVerificationError):
        return False
    # Not any OSError: eg. a full disk won't get better.
    return isinstance(exc, (ConnectionError, TimeoutError, ssl.SSLError, http.client.HTTPException))


def _delay(exc: Exception, attempt: int) -> float:
    """Seconds to wait after failed *attempt* (from 1), at least the server's Retry-After."""
    delay = _BACKOFF_BASE * 2 ** (attempt - 1) + random.uniform(0, 1)
    if isinstance(exc, urllib.error.HTTPError):
        retry_after = (exc.headers.get("Retry-After") or "").strip()
        if retry_after.isdecimal():  # the HTTP-date form is not worth parsing
            delay = max(delay, min(float(retry_after), _RETRY_AFTER_MAX))
    return delay


def retrying(what: str, fn: Callable[[], T], attempts: int = ATTEMPTS) -> T:
    """Call *fn* up to *attempts* times, backing off after transient network errors.

    Other errors, and the last transient one, are raised as they are.
    """
    attempt = 1
    while True:
        try:
            return fn()
        except Exception as exc:
            if attempt >= attempts or not _is_transient(exc):
                raise
            delay = _delay(exc, attempt)
            log.warning(
                "%s failed (%s); retrying in %.0fs (attempt %d/%d)",
                what,
                exc,
                delay,
                attempt + 1,
                attempts,
            )
        time.sleep(delay)
        attempt += 1


def download(
    url: str, out: BinaryIO, *, description: str, timeout: float, attempts: int = ATTEMPTS
) -> None:
    """Stream *url* into the seekable *out*, with a progress bar on a terminal.

    Every attempt starts over, replacing whatever *out* had.
    """

    def attempt() -> None:
        out.seek(0)
        out.truncate()
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            total = int(resp.headers.get("Content-Length", 0)) or None
            done = 0
            with progress.transfer(description, total) as advance:
                while chunk := resp.read(_CHUNK_SIZE):
                    out.write(chunk)
                    done += len(chunk)
                    advance(len(chunk))
        # Sized reads return short, without an error, when the connection drops.
        if total is not None and done != total:
            raise urllib.error.URLError(f"got {done} of {total} bytes")

    retrying(f"Download of {url}", attempt, attempts)
