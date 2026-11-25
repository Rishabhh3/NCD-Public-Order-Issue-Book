from typing import Literal

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app import db
from app.auth import get_client, issue_token, require_admin
from app.errors import ApiError
from app.pan import PAN_PATTERN, mask_pan

router = APIRouter(dependencies=[Depends(require_admin)])


class NewClient(BaseModel):
    client_code: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9_-]+$")
    pan: str = Field(pattern=PAN_PATTERN)
    category: Literal["I", "II", "III", "IV"]


class TokenRequest(BaseModel):
    client_code: str = Field(min_length=1, max_length=32)


def _client_view(client_code: str, pan: str, category: str) -> dict:
    return {"client_code": client_code, "pan_masked": mask_pan(pan), "category": category}


@router.post("/clients", status_code=201)
async def create_client(body: NewClient):
    async with db.pool().acquire() as conn:
        row = await conn.fetchrow(
            "INSERT INTO clients (client_code, pan, category) VALUES ($1, $2, $3) "
            "ON CONFLICT (client_code) DO NOTHING RETURNING client_code",
            body.client_code, body.pan, body.category,
        )
        if row is not None:
            return _client_view(body.client_code, body.pan, body.category)
        existing = await conn.fetchrow("SELECT pan, category FROM clients WHERE client_code = $1", body.client_code)
    # Re-sending the exact same client is harmless; a different PAN/category is not.
    if existing and existing["pan"] == body.pan and existing["category"] == body.category:
        return JSONResponse(_client_view(body.client_code, body.pan, body.category), status_code=200)
    raise ApiError(409, "client_exists", "client code already exists with different details")


@router.post("/auth/token")
async def create_token(body: TokenRequest):
    if await get_client(body.client_code) is None:
        raise ApiError(404, "client_not_found")
    token, ttl = issue_token(body.client_code)
    return {"access_token": token, "token_type": "bearer", "expires_in": ttl}
