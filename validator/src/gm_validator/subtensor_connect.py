"""Resilient subtensor connection at startup.

``bittensor.Subtensor()`` opens a websocket synchronously and raises on
the first failure. Public testnet endpoints rate-limit aggressively
(HTTP 429), and the validator runs under a kubelet that restarts the
container on exit. A naked construction therefore turns a brief 429
window into a tight crash-loop: the pod is recreated in seconds, dials
the same endpoint, gets rejected again, exits, repeat. In practice this
has produced 139 restarts inside 10 hours before the endpoint cleared.

This module retries the construction with exponential backoff so a
transient outage at startup costs minutes, not container restarts. The
loop only retries — the kubelet still restarts the container if every
attempt fails, so a misconfigured endpoint still surfaces as a crash.

Backoff alone only covers a connect that *raises*. The SDK construction
takes no connect timeout, so a connect that *hangs* — a half-open socket,
or the public endpoint stalling a second rapid websocket behind its
rate-limiter — would freeze startup forever, below the retry loop. The
construction therefore runs in a worker thread bounded by a wall-clock
``connect_timeout``; a thread that does not finish in time becomes a
``TimeoutError`` the retry loop catches like any other transient failure.

The same hang affects post-startup RPCs over the already-open socket:
after a successful ``set_weights`` the next ``get_current_block`` can
block indefinitely on a wedged websocket. ``run_with_timeout`` is the
shared primitive that bounds any such call; ``RealSubmitter`` wraps its
chain RPCs with it so a hung socket raises instead of freezing the loop.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit, urlunsplit

LOGGER = logging.getLogger(__name__)

_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s<>'\"`]+")
_TRAILING_URL_PUNCTUATION = frozenset(".,;:!?)]}")


def redact_endpoint(endpoint: str | None) -> str:
    """Return *endpoint* without userinfo, query or fragment.

    An RPC endpoint can carry its API key as ``?apikey=``, so only scheme,
    host, port and path may reach a log line or an exception message. A
    bittensor network name (``finney``) passes through unchanged.
    """
    if not endpoint:
        return "<default>"
    if "://" not in endpoint:
        return endpoint
    try:
        parsed = urlsplit(endpoint)
        _ = parsed.port
    except ValueError:
        return "<invalid-url>"
    if not parsed.hostname:
        return "<invalid-url>"
    netloc = parsed.netloc.rsplit("@", 1)[-1]
    return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))


def redact_urls(text: str) -> str:
    """Apply :func:`redact_endpoint` to every URL embedded in *text*."""

    def replace(match: re.Match[str]) -> str:
        candidate = match.group(0)
        suffix = ""
        while candidate and candidate[-1] in _TRAILING_URL_PUNCTUATION:
            suffix = candidate[-1] + suffix
            candidate = candidate[:-1]
        return redact_endpoint(candidate) + suffix

    return _URL_RE.sub(replace, text)


class RedactingFormatter(logging.Formatter):
    """A formatter whose output, tracebacks included, carries no URL secrets."""

    def format(self, record: logging.LogRecord) -> str:
        return redact_urls(super().format(record))


# Default wall-clock budget for one connect attempt when no explicit
# timeout is passed; production callers thread ValidatorConfig's value
# through, this only backstops tests and direct calls.
DEFAULT_CONNECT_TIMEOUT_SECS = 30.0

# Default wall-clock budget for one chain RPC over the long-lived socket
# (get_current_block, set_weights) when no explicit timeout is passed.
# Bounds a wedged-socket call so it raises instead of freezing the loop.
DEFAULT_RPC_TIMEOUT_SECS = 30.0

# Bounded exponential backoff: 8 attempts, doubling from 1s, capped at
# 60s. Total budget is ~4 minutes — long enough to ride out a brief
# rate-limit window, short enough that a real misconfig still fails the
# pod before the kubelet's CrashLoopBackOff cap kicks in.
_MAX_ATTEMPTS = 8
_INITIAL_BACKOFF_SECS = 1.0
_MAX_BACKOFF_SECS = 60.0


def run_with_timeout(label: str, fn: Callable[[], Any], timeout: float) -> Any:
    """Run zero-arg ``fn`` in a daemon worker thread, bounded by ``timeout``.

    The bittensor SDK's websocket calls are synchronous with no per-call
    timeout, so a wedged socket can only be unblocked from outside. The
    worker is a daemon thread: a call that never finishes is abandoned
    rather than joined forever, and its result is never returned into the
    success path. A call that finishes after the timeout (a late result)
    is likewise discarded — the result is only read once ``join`` proves
    the thread finished in time.

    This backs both the startup connect and the per-tick chain RPCs
    (``get_current_block``, ``set_weights``). A timeout becomes a raised
    ``TimeoutError`` the caller counts toward reconnect, so a hung socket
    self-heals on a later tick instead of freezing the validator loop.

    Args:
        label: Short description of the call for the timeout message.
        fn: The zero-arg callable to run under the timeout.
        timeout: Wall-clock budget in seconds.

    Raises:
        TimeoutError: ``fn`` did not finish within ``timeout``.
        Exception: Whatever ``fn`` raised, re-raised in this thread.
    """
    result: list[Any] = []
    error: list[BaseException] = []

    def _target() -> None:
        try:
            result.append(fn())
        except BaseException as exc:  # noqa: BLE001 — re-raised below in the caller's thread; the worker must not let any failure escape unobserved.
            error.append(exc)

    worker = threading.Thread(target=_target, daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise TimeoutError(f"{label} did not complete within {timeout:.1f}s")
    if error:
        raise error[0]
    return result[0]


def connect_subtensor(
    endpoint: str | None,
    *,
    factory: Callable[[str | None], Any] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    connect_timeout: float = DEFAULT_CONNECT_TIMEOUT_SECS,
) -> Any:
    """Construct a ``bittensor.Subtensor`` with retry on transient failure.

    Args:
        endpoint: Subtensor websocket URL; ``None`` selects the SDK
            default network.
        factory: Constructor invoked with ``endpoint``; defaults to
            ``bittensor.Subtensor``. Tests inject a fake to avoid
            importing the SDK.
        sleep: Sleep function; tests inject a no-op to keep the suite
            fast.
        connect_timeout: Per-attempt wall-clock budget. A connect that
            hangs past this becomes a retryable ``TimeoutError`` instead
            of freezing startup.

    Returns:
        The constructed ``Subtensor`` instance.

    Raises:
        The last exception from the factory after ``_MAX_ATTEMPTS``
        failed attempts.
    """
    if factory is None:
        import bittensor

        def factory(ep: str | None) -> Any:
            return bittensor.Subtensor(network=ep) if ep else bittensor.Subtensor()

    backoff = _INITIAL_BACKOFF_SECS
    last_exc: Exception | None = None
    label = f"subtensor connect (endpoint={redact_endpoint(endpoint)})"
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        try:
            return run_with_timeout(label, lambda: factory(endpoint), connect_timeout)
        except Exception as exc:  # noqa: BLE001 — bittensor surfaces transient failures (HTTP 429, websocket close, DNS, hung-connect TimeoutError) as a varied bag of exception types; the retry loop is endpoint-construction-only so a blind catch is the correct surface here.
            last_exc = exc
            if attempt == _MAX_ATTEMPTS:
                break
            LOGGER.warning(
                "subtensor connect attempt %d/%d failed (endpoint=%s): %s; retrying in %.1fs",
                attempt,
                _MAX_ATTEMPTS,
                redact_endpoint(endpoint),
                exc,
                backoff,
            )
            sleep(backoff)
            backoff = min(backoff * 2, _MAX_BACKOFF_SECS)
    assert last_exc is not None
    raise last_exc
