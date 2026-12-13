"""Request-level protections and error formatting for the API: stream limits, body cap, error shape."""

import threading
from collections import Counter
from collections.abc import Callable

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

MAX_BODY_BYTES = 64 * 1024

ERROR_CODES = {
    401: "unauthorized", 403: "forbidden", 404: "not_found", 405: "method_not_allowed",
    413: "payload_too_large", 422: "validation_error", 429: "too_many_jobs",
    503: "unavailable",
}

class StreamLimiter:
    """Counts open event streams so they cannot starve the connection pool.

    A stream's slot is freed by whichever comes first of the stream's own
    cleanup (on the event loop) and the response's background task (which
    Starlette runs in a worker thread), so the counts are guarded by a lock
    and each slot's release takes effect once.
    """

    def __init__(self, total_limit: int, per_job_limit: int):
        self.total_limit = total_limit
        self.per_job_limit = per_job_limit
        self.per_job: Counter[str] = Counter()
        self._lock = threading.Lock()

    def acquire(self, job_id: str) -> Callable[[], None] | None:
        """Take a slot for a stream of job_id: a function that frees it, or None at a limit."""
        with self._lock:
            if sum(self.per_job.values()) >= self.total_limit or self.per_job[job_id] >= self.per_job_limit:
                return None
            self.per_job[job_id] += 1
        released = False

        def release() -> None:
            nonlocal released
            with self._lock:
                if released:
                    return
                released = True
                self.per_job[job_id] -= 1
                if self.per_job[job_id] <= 0:
                    del self.per_job[job_id]

        return release


def _error_body(code: str, message: str, **extra) -> dict:
    return {"error": {"code": code, "message": message, **extra}}


async def http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    code = ERROR_CODES.get(exc.status_code, "error")
    return JSONResponse(
        _error_body(code, str(exc.detail)), status_code=exc.status_code, headers=exc.headers
    )


async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    details = [
        {"location": [str(part) for part in err["loc"]], "message": err["msg"], "type": err["type"]}
        for err in exc.errors()
    ]
    return JSONResponse(
        _error_body("validation_error", "the request is invalid", details=details), status_code=422
    )


def _body_too_large() -> StarletteHTTPException:
    return StarletteHTTPException(413, f"the request body may not exceed {MAX_BODY_BYTES} bytes")


class RequestGuardMiddleware:
    """Caps request bodies at MAX_BODY_BYTES and marks every response nosniff."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def guarded_send(message):
            if message["type"] == "http.response.start":
                message["headers"] = [*message.get("headers", []), (b"x-content-type-options", b"nosniff")]
            await send(message)

        declared = dict(scope["headers"]).get(b"content-length", b"0")
        if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
            await self._too_large(scope, receive, guarded_send)
            return

        received = 0

        async def counting_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > MAX_BODY_BYTES:
                    raise _body_too_large()
            return message

        await self.app(scope, counting_receive, guarded_send)

    @staticmethod
    async def _too_large(scope, receive, send) -> None:
        exc = _body_too_large()
        response = await http_error(None, exc)
        await response(scope, receive, send)
