"""Admin key for admin endpoints; signed JWT bearer tokens for investors.
The investor's identity (client code -> PAN, category) always comes from
the token plus the client master, never from the request body."""
import hmac
import logging
import secrets
import time
from dataclasses import dataclass

import jwt
from fastapi import Header, Request

from app import config, db
from app.errors import ApiError

log = logging.getLogger("ncd.auth")

_JWT_SECRET = config.JWT_SECRET
if not _JWT_SECRET:
    _JWT_SECRET = secrets.token_urlsafe(32)
    log.warning("JWT_SECRET not set; using a random per-process secret (tokens won't survive restarts or work across instances)")


@dataclass(frozen=True)
class Client:
    client_code: str
    pan: str
    category: str


# Clients never change after creation, so caching them is safe even with
# several instances. Saves one query on every application.
_client_cache: dict[str, Client] = {}


async def get_client(client_code: str) -> Client | None:
    c = _client_cache.get(client_code)
    if c is not None:
        return c
    async with db.pool().acquire() as conn:
        row = await conn.fetchrow("SELECT client_code, pan, category FROM clients WHERE client_code = $1", client_code)
    if row is None:
        return None
    c = Client(row["client_code"], row["pan"], row["category"])
    if len(_client_cache) > 500_000:
        _client_cache.clear()
    _client_cache[client_code] = c
    return c


def require_admin(x_admin_key: str | None = Header(default=None)) -> None:
    if not config.ADMIN_KEY or not x_admin_key or not hmac.compare_digest(x_admin_key, config.ADMIN_KEY):
        raise ApiError(401, "unauthorized", "missing or bad admin key")


def issue_token(client_code: str) -> tuple[str, int]:
    now = int(time.time())
    payload = {"sub": client_code, "iat": now, "exp": now + config.TOKEN_TTL_SECONDS}
    return jwt.encode(payload, _JWT_SECRET, algorithm="HS256"), config.TOKEN_TTL_SECONDS


async def current_client(request: Request, authorization: str | None = Header(default=None)) -> Client:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise ApiError(401, "unauthorized", "missing bearer token")
    token = authorization[7:].strip()
    try:
        payload = jwt.decode(token, _JWT_SECRET, algorithms=["HS256"], options={"require": ["sub", "exp"]})
    except jwt.PyJWTError:
        raise ApiError(401, "unauthorized", "bad or expired token")
    client = await get_client(str(payload["sub"]))
    if client is None:
        raise ApiError(401, "unauthorized", "unknown client")
    request.scope["state"]["client_code"] = client.client_code  # for the access log
    return client
