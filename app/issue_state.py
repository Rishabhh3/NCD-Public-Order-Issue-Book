"""Builds the GET /issues/{id} view. All reads happen in one REPEATABLE READ
snapshot, so counters and the sum of application lines are seen at the
same instant and can be compared to the unit."""
import uuid

import asyncpg


def parse_uuid(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(value)
    except (ValueError, TypeError):
        return None


async def load_issue_state(conn: asyncpg.Connection, issue_id: uuid.UUID) -> dict | None:
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        issue = await conn.fetchrow("SELECT * FROM issues WHERE id = $1", issue_id)
        if issue is None:
            return None
        cats = await conn.fetch(
            "SELECT code, quota_units, accepted_units, per_pan_limit_paise "
            "FROM issue_categories WHERE issue_id = $1 ORDER BY code", issue_id)
        series = await conn.fetch(
            "SELECT code, tenor_months, coupon_bps, frequency, cap_units, accepted_units "
            "FROM issue_series WHERE issue_id = $1 ORDER BY code", issue_id)
        cat_lines = await conn.fetch(
            "SELECT a.category, SUM(l.units) AS units FROM applications a "
            "JOIN application_lines l ON l.application_id = a.id "
            "WHERE a.issue_id = $1 AND a.status = 'accepted' GROUP BY a.category", issue_id)
        series_lines = await conn.fetch(
            "SELECT l.series_code, SUM(l.units) AS units FROM applications a "
            "JOIN application_lines l ON l.application_id = a.id "
            "WHERE a.issue_id = $1 AND a.status = 'accepted' GROUP BY l.series_code", issue_id)

    cat_sum = {r["category"]: int(r["units"]) for r in cat_lines}
    ser_sum = {r["series_code"]: int(r["units"]) for r in series_lines}
    ok = all(cat_sum.get(c["code"], 0) == c["accepted_units"] for c in cats) and all(
        ser_sum.get(s["code"], 0) == s["accepted_units"] for s in series)

    return {
        "id": str(issue["id"]),
        "name": issue["name"],
        "status": issue["status"],
        "face_value_paise": issue["face_value_paise"],
        "min_units": issue["min_units"],
        "last_sequence_no": issue["next_seq"],
        "created_at": issue["created_at"].isoformat(),
        "closed_at": issue["closed_at"].isoformat() if issue["closed_at"] else None,
        "categories": [
            {
                "code": c["code"],
                "quota_units": c["quota_units"],
                "accepted_units": c["accepted_units"],
                "available_units": c["quota_units"] - c["accepted_units"],
                "per_pan_limit_paise": c["per_pan_limit_paise"],
            }
            for c in cats
        ],
        "series": [
            {
                "code": s["code"],
                "tenor_months": s["tenor_months"],
                "coupon_bps": s["coupon_bps"],
                "frequency": s["frequency"],
                "cap_units": s["cap_units"],
                "accepted_units": s["accepted_units"],
                "available_units": s["cap_units"] - s["accepted_units"],
            }
            for s in series
        ],
        # Sum of accepted application lines, counted independently of the counters.
        "reconciliation": {
            "ok": ok,
            "category_line_units": {c["code"]: cat_sum.get(c["code"], 0) for c in cats},
            "series_line_units": {s["code"]: ser_sum.get(s["code"], 0) for s in series},
        },
    }
