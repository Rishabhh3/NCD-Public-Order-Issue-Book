import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Header
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.auth import Client, current_client
from app.errors import ApiError, Decline
from app.issue_state import parse_uuid
from app import db
from app.metrics import DECLINED
from app.orders import Line, apply, load_application, withdraw

router = APIRouter()
log = logging.getLogger("ncd.applications")


class LineIn(BaseModel):
    series: str = Field(min_length=1, max_length=16)
    units: Annotated[int, Field(strict=True, gt=0, le=10_000_000)]


class ApplyIn(BaseModel):
    # Any client_code / pan / category in the body is simply ignored:
    # identity comes only from the token.
    model_config = ConfigDict(extra="ignore")
    lines: list[LineIn] = Field(min_length=1, max_length=20)


@router.post("/issues/{issue_id}/applications", status_code=201)
async def create_application(
    issue_id: str,
    body: ApplyIn,
    client: Client = Depends(current_client),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    if not idempotency_key or len(idempotency_key) > 128:
        raise ApiError(422, "missing_idempotency_key", "Idempotency-Key header (1-128 chars) is required")
    iid = parse_uuid(issue_id)
    if iid is None:
        raise ApiError(404, "issue_not_found")
    if len({l.series for l in body.lines}) != len(body.lines):
        raise ApiError(422, "duplicate_series", "each series may appear only once")
    lines = [Line(l.series, l.units) for l in body.lines]

    try:
        result, replay = await apply(client, iid, lines, idempotency_key)
    except Decline as d:
        DECLINED.labels(str(iid), d.reason).inc()
        log.info("application declined", extra={
            "client_code": client.client_code, "issue_id": str(iid), "outcome": "declined", "reason": d.reason,
            "total_units": sum(l.units for l in lines)})
        raise

    log.info("application " + ("replayed" if replay else "accepted"), extra={
        "client_code": client.client_code, "issue_id": str(iid),
        "outcome": "idempotent_replay" if replay else "accepted",
        "application_id": result["application_id"], "sequence_no": result["sequence_no"],
        "total_units": result["total_units"]})
    if replay:
        DECLINED.labels(str(iid), "idempotent_replay").inc()
        return JSONResponse(result, status_code=200, headers={"Idempotent-Replay": "true"})
    return result


@router.post("/applications/{application_id}/withdraw")
async def withdraw_application(application_id: str, client: Client = Depends(current_client)):
    aid = parse_uuid(application_id)
    if aid is None:
        raise ApiError(404, "application_not_found")
    try:
        result = await withdraw(client, aid)
    except ApiError as e:
        log.info("withdraw refused", extra={"client_code": client.client_code, "outcome": "declined",
                                            "reason": e.reason, "application_id": str(aid)})
        raise
    log.info("application withdrawn", extra={"client_code": client.client_code, "outcome": "withdrawn",
                                              "application_id": str(aid), "issue_id": result["issue_id"],
                                              "total_units": result["total_units"]})
    return result


@router.get("/applications/{application_id}")
async def get_application(application_id: str, client: Client = Depends(current_client)):
    aid = parse_uuid(application_id)
    if aid is not None:
        async with db.pool().acquire() as conn:
            result = await load_application(conn, aid)
        if result is not None and result["client_code"] == client.client_code:
            return result
    raise ApiError(404, "application_not_found")
