"""Error shapes. Every non-2xx answer is JSON with a machine-readable "reason"."""
import logging

import asyncpg

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.db import DatabaseUnavailable

log = logging.getLogger("ncd.errors")


class ApiError(Exception):
    def __init__(self, status: int, reason: str, message: str = "", **extra):
        self.status = status
        self.reason = reason
        self.message = message or reason
        self.extra = extra


class Decline(ApiError):
    """A business 'no' (409). Raised inside a transaction, it also rolls it back."""

    def __init__(self, reason: str, message: str = "", **extra):
        super().__init__(409, reason, message, **extra)


def install(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError):
        return JSONResponse({"reason": exc.reason, "message": exc.message, **exc.extra}, status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError):
        # Never echo the input back: it could contain a PAN.
        errors = [{"loc": list(e.get("loc", [])), "msg": e.get("msg", "")} for e in exc.errors()]
        return JSONResponse({"reason": "invalid_request", "errors": errors}, status_code=422)

    @app.exception_handler(StarletteHTTPException)
    async def _http(_: Request, exc: StarletteHTTPException):
        reason = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "error")
        return JSONResponse({"reason": reason}, status_code=exc.status_code)

    async def _db_down(_: Request, exc: Exception):
        log.error("database unavailable", extra={"error": type(exc).__name__})
        return JSONResponse({"reason": "database_unavailable"}, status_code=503, headers={"Retry-After": "1"})

    # Database unreachable (cold start, failover, killed): a clear 503, never a crash.
    for exc_type in (DatabaseUnavailable, OSError, asyncpg.PostgresConnectionError,
                     asyncpg.InterfaceError, asyncpg.CannotConnectNowError):
        app.add_exception_handler(exc_type, _db_down)
