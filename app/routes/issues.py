import uuid
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, field_validator

from app import db
from app.auth import require_admin
from app.errors import ApiError
from app.issue_state import load_issue_state, parse_uuid
from app.orders import close_issue

router = APIRouter()

RETAIL_PAN_LIMIT_PAISE = 100_000_000  # Rs 10 lakh, the default Category IV limit


class SeriesIn(BaseModel):
    code: str = Field(pattern=r"^[A-Za-z0-9]{1,16}$")
    tenor_months: int = Field(gt=0)
    coupon_bps: int = Field(ge=0)
    frequency: str = Field(min_length=1, max_length=20)
    cap_units: int = Field(ge=0)


class CategoryIn(BaseModel):
    code: Literal["I", "II", "III", "IV"]
    quota_units: int = Field(ge=0)
    per_pan_limit_paise: int | None = Field(default=None, gt=0)


class NewIssue(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    face_value_paise: int = Field(gt=0)
    min_units: int = Field(ge=1)
    series: list[SeriesIn] = Field(min_length=1, max_length=20)
    categories: list[CategoryIn] = Field(min_length=1, max_length=4)

    @field_validator("series")
    @classmethod
    def _unique_series(cls, v):
        if len({s.code for s in v}) != len(v):
            raise ValueError("series codes must be unique")
        return v

    @field_validator("categories")
    @classmethod
    def _unique_categories(cls, v):
        if len({c.code for c in v}) != len(v):
            raise ValueError("category codes must be unique")
        return v


@router.post("/issues", status_code=201, dependencies=[Depends(require_admin)])
async def create_issue(body: NewIssue):
    issue_id = uuid.uuid4()
    async with db.pool().acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "INSERT INTO issues (id, name, face_value_paise, min_units, status) VALUES ($1, $2, $3, $4, 'open')",
                issue_id, body.name, body.face_value_paise, body.min_units)
            for c in body.categories:
                limit = c.per_pan_limit_paise
                if c.code == "IV" and "per_pan_limit_paise" not in c.model_fields_set:
                    limit = RETAIL_PAN_LIMIT_PAISE  # retail limit applies unless set explicitly
                await conn.execute(
                    "INSERT INTO issue_categories (issue_id, code, quota_units, per_pan_limit_paise) VALUES ($1, $2, $3, $4)",
                    issue_id, c.code, c.quota_units, limit)
            for s in body.series:
                await conn.execute(
                    "INSERT INTO issue_series (issue_id, code, tenor_months, coupon_bps, frequency, cap_units) "
                    "VALUES ($1, $2, $3, $4, $5, $6)",
                    issue_id, s.code, s.tenor_months, s.coupon_bps, s.frequency, s.cap_units)
        return await load_issue_state(conn, issue_id)


@router.get("/issues/{issue_id}")
async def get_issue(issue_id: str):
    iid = parse_uuid(issue_id)
    if iid is None:
        raise ApiError(404, "issue_not_found")
    async with db.pool().acquire() as conn:
        state = await load_issue_state(conn, iid)
    if state is None:
        raise ApiError(404, "issue_not_found")
    return state


@router.post("/issues/{issue_id}/close", dependencies=[Depends(require_admin)])
async def close(issue_id: str):
    iid = parse_uuid(issue_id)
    if iid is None or not await close_issue(iid):
        raise ApiError(404, "issue_not_found")
    async with db.pool().acquire() as conn:
        return await load_issue_state(conn, iid)
