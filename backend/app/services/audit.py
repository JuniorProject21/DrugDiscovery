"""Request logging, which is the audit trail Table 6-5 asks for.

Every request is logged with its outcome and how long it took. Refusals are logged at WARNING
so that the interesting lines can be read out of a quiet log:

    grep WARNING inhibitai.log          # refusals only
    grep "auth.failed" inhibitai.log    # password guessing
    grep "rate.limited" inhibitai.log   # one account hammering the model

Nothing secret is written. Paths are logged, bodies are not, so a SMILES a user typed never
reaches the log, and neither does a password, a token or a verification code.
"""

import logging
import time
from collections.abc import Awaitable, Callable

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware

log = logging.getLogger("inhibitai.audit")

#: Requests slower than this are logged at WARNING: the sign of one account asking for too much,
#: or of a model that has started to struggle.
SLOW_REQUEST_SECONDS = 10.0


class AuditLogMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            # An unhandled error is the one thing that must never be swallowed silently.
            log.exception("request.failed %s %s from %s", request.method, request.url.path,
                          _client(request))
            raise
        elapsed = time.perf_counter() - started
        _log(request, response.status_code, elapsed)
        return response


def _client(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _log(request: Request, status: int, elapsed: float) -> None:
    where = f"{request.method} {request.url.path}"
    took = f"{elapsed * 1000:.0f}ms"
    client = _client(request)

    if status == 401:
        log.warning("auth.failed %s from %s (%s)", where, client, took)
    elif status == 403:
        log.warning("auth.forbidden %s from %s (%s)", where, client, took)
    elif status == 429:
        log.warning("rate.limited %s from %s (%s)", where, client, took)
    elif status == 422:
        log.info("input.rejected %s from %s (%s)", where, client, took)
    elif status >= 500:
        log.error("server.error %s -> %s from %s (%s)", where, status, client, took)
    elif elapsed > SLOW_REQUEST_SECONDS:
        log.warning("slow %s -> %s from %s (%s)", where, status, client, took)
    else:
        log.info("%s -> %s (%s)", where, status, took)
