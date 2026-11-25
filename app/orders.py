"""THE CORE FILE: applying for (and later withdrawing) NCD units.

How one application is decided
-------------------------------
1. Idempotency check: has this client already used this key?
   Same body -> return the original application (replay).
   Different body -> 409 idempotency_conflict.
2. Quick pre-check from a plain read (no locks): issue closed, category or
   series already sold out, amount over the PAN limit. These can only get
   *worse* during a burst (units only come back through a withdraw), so
   declining early is safe and keeps the hot rows free for real work.
3. One database transaction that takes every lock in a FIXED ORDER and makes
   the whole decision at once:

       idempotency row -> category row -> series rows (sorted by code)
                       -> PAN row -> issue row

   - category: "add N only if quota - accepted >= N" in one UPDATE
   - series:   lock all requested series rows sorted by code, check, update
   - PAN:      "add amount only if total stays <= limit" in one upsert
   - issue:    "take the next sequence number only if still open"
   If any step says no, we raise Decline, the transaction rolls back and
   nothing has moved. If all say yes, we insert the application and commit.

Why this is race-free: every check is done on a row we hold locked, at the
moment we change it. Two requests can never both see "20 left" and both
take 15, because the second one waits for the first one's lock and then
re-reads the new value. The database CHECK constraints are a final net.

Why no deadlocks: every transaction locks rows in the same global order,
whatever order the lines came in. A deadlock needs two transactions
waiting on each other in opposite orders, which cannot happen here.

Why sequence numbers follow commit order: the number is taken from the
issue row, which we hold locked until commit. The next transaction can
only take its number after we have committed.
"""
import hashlib
import json
import logging
import uuid
from dataclasses import dataclass

import asyncpg

from app import db
from app.auth import Client
from app.errors import ApiError, Decline
from app.pan import mask_pan

log = logging.getLogger("ncd.orders")


@dataclass(frozen=True)
class Line:
    series: str
    units: int


def request_hash(issue_id: uuid.UUID, lines: list[Line]) -> str:
    """Fingerprint of what was asked for. Lines are sorted, so the same
    request with lines in a different order counts as the same body."""
    canonical = json.dumps(
        {"issue_id": str(issue_id), "lines": sorted([l.series, l.units] for l in lines)},
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def application_body(app: asyncpg.Record, lines: list[asyncpg.Record] | list[Line]) -> dict:
    line_list = [
        {"series": l.series, "units": l.units} if isinstance(l, Line) else {"series": l["series_code"], "units": l["units"]}
        for l in lines
    ]
    line_list.sort(key=lambda x: x["series"])
    return {
        "application_id": str(app["id"]),
        "issue_id": str(app["issue_id"]),
        "client_code": app["client_code"],
        "pan_masked": mask_pan(app["pan"]),
        "category": app["category"],
        "lines": line_list,
        "total_units": app["total_units"],
        "amount_paise": app["amount_paise"],
        "sequence_no": app["sequence_no"],
        "status": app["status"],
    }


async def load_application(conn: asyncpg.Connection, app_id: uuid.UUID) -> dict | None:
    app = await conn.fetchrow("SELECT * FROM applications WHERE id = $1", app_id)
    if app is None:
        return None
    lines = await conn.fetch(
        "SELECT series_code, units FROM application_lines WHERE application_id = $1 ORDER BY series_code", app_id)
    return application_body(app, lines)


async def _find_replay(client_code: str, idem_key: str, req_hash: str) -> dict | None:
    async with db.pool().acquire() as conn:
        row = await conn.fetchrow(
            "SELECT request_hash, application_id FROM idempotency_keys WHERE client_code = $1 AND idem_key = $2",
            client_code, idem_key)
        if row is None:
            return None
        if row["request_hash"] != req_hash:
            raise Decline("idempotency_conflict", "this Idempotency-Key was already used with a different request")
        return await load_application(conn, row["application_id"])


async def _snapshot(issue_id: uuid.UUID, category: str) -> asyncpg.Record | None:
    """One cheap read, no locks: issue basics plus what is left right now."""
    async with db.pool().acquire() as conn:
        return await conn.fetchrow(
            """
            SELECT i.status, i.face_value_paise, i.min_units,
                   c.quota_units - c.accepted_units AS cat_available,
                   c.per_pan_limit_paise,
                   (SELECT jsonb_object_agg(s.code, s.cap_units - s.accepted_units)
                      FROM issue_series s WHERE s.issue_id = i.id) AS series_available
              FROM issues i
              LEFT JOIN issue_categories c ON c.issue_id = i.id AND c.code = $2
             WHERE i.id = $1
            """,
            issue_id, category)


async def apply(client: Client, issue_id: uuid.UUID, lines: list[Line], idem_key: str) -> tuple[dict, bool]:
    """Returns (application body, was_replay). Raises Decline (409) or ApiError."""
    lines = sorted(lines, key=lambda l: l.series)  # canonical order everywhere from here on
    req_hash = request_hash(issue_id, lines)

    # 1. Idempotent replay?
    original = await _find_replay(client.client_code, idem_key, req_hash)
    if original is not None:
        return original, True

    # 2. Validate against the issue and pre-check (no locks).
    snap = await _snapshot(issue_id, client.category)
    if snap is None:
        raise ApiError(404, "issue_not_found")
    series_available = json.loads(snap["series_available"] or "{}")
    unknown = [l.series for l in lines if l.series not in series_available]
    if unknown:
        raise ApiError(422, "unknown_series", "series not offered in this issue", series=unknown)
    total_units = sum(l.units for l in lines)
    if total_units < snap["min_units"]:
        raise ApiError(422, "below_min_units", f"minimum is {snap['min_units']} units in total", min_units=snap["min_units"])
    amount_paise = total_units * snap["face_value_paise"]

    if snap["status"] != "open":
        raise Decline("issue_closed", "the issue is not open")
    if snap["cat_available"] is None or snap["cat_available"] < total_units:
        raise Decline("category_exhausted", "not enough units left in your category")
    short = [l.series for l in lines if series_available[l.series] < l.units]
    if short:
        raise Decline("series_exhausted", "not enough units left in a series", series=short)
    limit = snap["per_pan_limit_paise"]
    if limit is not None and amount_paise > limit:
        raise Decline("pan_limit_exceeded", "application is above the per-PAN limit")

    # 3. The atomic decision.
    app_id = uuid.uuid4()

    async def tx(conn: asyncpg.Connection) -> dict:
        # (a) Claim the idempotency key first. A parallel request with the same
        #     key waits here on our uncommitted row, then hits a unique error
        #     once we commit, and turns into a replay. If we decline and roll
        #     back, the key is released and the waiting request is decided fresh.
        await conn.execute(
            "INSERT INTO idempotency_keys (client_code, idem_key, request_hash, issue_id, application_id) "
            "VALUES ($1, $2, $3, $4, $5)",
            client.client_code, idem_key, req_hash, issue_id, app_id)

        # (b) Category quota: check and take in one statement, on the locked row.
        cat = await conn.fetchrow(
            "UPDATE issue_categories SET accepted_units = accepted_units + $3 "
            "WHERE issue_id = $1 AND code = $2 AND quota_units - accepted_units >= $3 "
            "RETURNING per_pan_limit_paise",
            issue_id, client.category, total_units)
        if cat is None:
            raise Decline("category_exhausted", "not enough units left in your category")

        # (c) Series caps: lock every requested series row, sorted by code
        #     (ORDER BY ... FOR UPDATE locks rows in that order), then check all
        #     of them before changing any. All lines pass or the whole thing fails.
        codes = [l.series for l in lines]
        units = [l.units for l in lines]
        rows = await conn.fetch(
            "SELECT code, cap_units - accepted_units AS available FROM issue_series "
            "WHERE issue_id = $1 AND code = ANY($2::text[]) ORDER BY code FOR UPDATE",
            issue_id, codes)
        available = {r["code"]: r["available"] for r in rows}
        short = [l.series for l in lines if available.get(l.series, 0) < l.units]
        if short:
            raise Decline("series_exhausted", "not enough units left in a series", series=short)
        await conn.execute(
            "UPDATE issue_series AS s SET accepted_units = s.accepted_units + v.units "
            "FROM unnest($2::text[], $3::bigint[]) AS v(code, units) "
            "WHERE s.issue_id = $1 AND s.code = v.code",
            issue_id, codes, units)

        # (d) Per-PAN limit, keyed by PAN (shared by all client codes of one person).
        pan_counted = 0
        limit = cat["per_pan_limit_paise"]
        if limit is not None:
            if amount_paise > limit:
                raise Decline("pan_limit_exceeded", "application is above the per-PAN limit")
            row = await conn.fetchrow(
                "INSERT INTO pan_exposure (issue_id, pan, open_amount_paise) VALUES ($1, $2, $3) "
                "ON CONFLICT (issue_id, pan) DO UPDATE "
                "SET open_amount_paise = pan_exposure.open_amount_paise + EXCLUDED.open_amount_paise "
                "WHERE pan_exposure.open_amount_paise + EXCLUDED.open_amount_paise <= $4 "
                "RETURNING open_amount_paise",
                issue_id, client.pan, amount_paise, limit)
            if row is None:
                raise Decline("pan_limit_exceeded", "this would take your PAN over its limit")
            pan_counted = amount_paise

        # (e) Issue row last: still open? take the next sequence number.
        #     close() updates this same row, so it waits for us (and we for it).
        seq = await conn.fetchval(
            "UPDATE issues SET next_seq = next_seq + 1 WHERE id = $1 AND status = 'open' RETURNING next_seq",
            issue_id)
        if seq is None:
            raise Decline("issue_closed", "the issue is not open")

        # (f) Everything said yes: record the application.
        app = await conn.fetchrow(
            "INSERT INTO applications (id, issue_id, client_code, pan, category, total_units, amount_paise, "
            "pan_counted_paise, sequence_no, status, idempotency_key) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, 'accepted', $10) RETURNING *",
            app_id, issue_id, client.client_code, client.pan, client.category, total_units, amount_paise,
            pan_counted, seq, idem_key)
        await conn.execute(
            "INSERT INTO application_lines (application_id, series_code, units) "
            "SELECT $1, v.code, v.units FROM unnest($2::text[], $3::bigint[]) AS v(code, units)",
            app_id, codes, units)
        return application_body(app, lines)

    try:
        return await db.run_in_transaction(tx), False
    except asyncpg.UniqueViolationError as exc:
        if exc.constraint_name != "idempotency_keys_pkey":
            raise
        # A parallel request with the same key committed first.
        original = await _find_replay(client.client_code, idem_key, req_hash)
        if original is None:  # cannot really happen: the row we collided with is committed
            raise
        return original, True


async def withdraw(client: Client, app_id: uuid.UUID) -> dict:
    """Give units back. Same lock order as apply (after the application row
    itself): category -> series (sorted) -> PAN -> issue. The application
    row lock makes it exactly-once: a second withdraw waits, then sees
    status 'withdrawn'. Units are only returned for an application that is
    'accepted', so available can never go above quota (the CHECK
    accepted_units >= 0 would also stop it)."""
    async with db.pool().acquire() as conn:
        pre = await conn.fetchrow(
            "SELECT a.client_code, i.status FROM applications a JOIN issues i ON i.id = a.issue_id WHERE a.id = $1",
            app_id)
    # Someone else's application looks exactly like a missing one.
    if pre is None or pre["client_code"] != client.client_code:
        raise ApiError(404, "application_not_found")
    if pre["status"] != "open":
        raise Decline("issue_closed", "the issue is closed; withdrawals are not allowed")

    async def tx(conn: asyncpg.Connection) -> dict:
        app = await conn.fetchrow("SELECT * FROM applications WHERE id = $1 FOR UPDATE", app_id)
        if app is None or app["client_code"] != client.client_code:
            raise ApiError(404, "application_not_found")
        if app["status"] != "accepted":
            raise Decline("already_withdrawn", "this application was already withdrawn")
        lines = await conn.fetch(
            "SELECT series_code, units FROM application_lines WHERE application_id = $1 ORDER BY series_code", app_id)
        codes = [l["series_code"] for l in lines]
        units = [l["units"] for l in lines]

        await conn.execute(
            "UPDATE issue_categories SET accepted_units = accepted_units - $3 WHERE issue_id = $1 AND code = $2",
            app["issue_id"], app["category"], app["total_units"])
        await conn.execute(
            "SELECT 1 FROM issue_series WHERE issue_id = $1 AND code = ANY($2::text[]) ORDER BY code FOR UPDATE",
            app["issue_id"], codes)
        await conn.execute(
            "UPDATE issue_series AS s SET accepted_units = s.accepted_units - v.units "
            "FROM unnest($2::text[], $3::bigint[]) AS v(code, units) WHERE s.issue_id = $1 AND s.code = v.code",
            app["issue_id"], codes, units)
        if app["pan_counted_paise"] > 0:
            await conn.execute(
                "UPDATE pan_exposure SET open_amount_paise = open_amount_paise - $3 WHERE issue_id = $1 AND pan = $2",
                app["issue_id"], app["pan"], app["pan_counted_paise"])
        # Issue row last. FOR SHARE conflicts with close()'s UPDATE, so a
        # withdraw either commits before close or sees the issue closed.
        status = await conn.fetchval("SELECT status FROM issues WHERE id = $1 FOR SHARE", app["issue_id"])
        if status != "open":
            raise Decline("issue_closed", "the issue is closed; withdrawals are not allowed")
        updated = await conn.fetchrow(
            "UPDATE applications SET status = 'withdrawn', withdrawn_at = clock_timestamp() WHERE id = $1 RETURNING *",
            app_id)
        return application_body(updated, lines)

    return await db.run_in_transaction(tx)


async def close_issue(issue_id: uuid.UUID) -> bool:
    """Close is a hard line. It updates the issue row, so it must wait for
    every apply/withdraw that currently holds that row, and every apply or
    withdraw that comes after it re-checks the status on that same row and
    sees 'closed'. Once this returns, nothing more can commit.
    Returns False if the issue does not exist. Closing twice is fine."""
    async def tx(conn: asyncpg.Connection) -> bool:
        await conn.execute(
            "UPDATE issues SET status = 'closed', closed_at = clock_timestamp() WHERE id = $1 AND status = 'open'",
            issue_id)
        return await conn.fetchval("SELECT EXISTS (SELECT 1 FROM issues WHERE id = $1)", issue_id)

    return await db.run_in_transaction(tx)
