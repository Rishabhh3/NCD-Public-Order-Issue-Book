"""Plain ASGI middleware (cheaper than BaseHTTPMiddleware under load):
gives every request an id, returns it as X-Request-Id, and writes one
JSON access-log line per request."""
import logging
import re
import time
import uuid

from app.logging_setup import request_id_var

access_log = logging.getLogger("ncd.access")
_SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def route_template(scope) -> str:
    route = scope.get("route")
    return getattr(route, "path", None) or "unmatched"


class RequestContextMiddleware:
    def __init__(self, app, on_finish=None):
        self.app = app
        self.on_finish = on_finish  # hook for metrics

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        incoming = dict(scope.get("headers") or []).get(b"x-request-id", b"").decode("latin-1")
        rid = incoming if _SAFE_ID.match(incoming) else uuid.uuid4().hex
        token = request_id_var.set(rid)
        scope.setdefault("state", {})
        start = time.perf_counter()
        status_holder = {"status": 500}

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                status_holder["status"] = message["status"]
                message.setdefault("headers", [])
                message["headers"] = list(message["headers"]) + [(b"x-request-id", rid.encode())]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            elapsed = time.perf_counter() - start
            route = route_template(scope)
            status = status_holder["status"]
            access_log.info(
                "request",
                extra={
                    "method": scope["method"],
                    "route": route,
                    "status": status,
                    "duration_ms": round(elapsed * 1000, 2),
                    "client_code": scope["state"].get("client_code"),
                },
            )
            if self.on_finish:
                self.on_finish(scope["method"], route, status, elapsed)
            request_id_var.reset(token)
