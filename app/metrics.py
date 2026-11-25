"""Prometheus metrics at GET /metrics.

Two sources, on purpose:
- Read from the DATABASE at scrape time (exact, survive restarts, identical
  whichever instance answers): accepted_total, withdrawals_total and the
  available/accepted unit gauges. These always reconcile with GET /issues/{id}.
- Counted IN THIS PROCESS: declines (by reason, incl. idempotent_replay) and
  request latency. Declines are not stored in the database, so with several
  instances you sum these across instances (normal Prometheus practice).
  We run one process per instance, so there is no per-worker split.
"""
import logging

from prometheus_client import REGISTRY, Counter, Histogram, generate_latest

from app import db

log = logging.getLogger("ncd.metrics")

DECLINED = Counter(
    "ncd_applications_declined_total",
    "Applications not accepted, by reason (409 reasons plus idempotent_replay)",
    ["issue", "reason"],
)
LATENCY = Histogram(
    "ncd_http_request_duration_seconds",
    "HTTP request latency by route and status",
    ["method", "route", "status"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30),
)


def observe_request(method: str, route: str, status: int, seconds: float) -> None:
    if route == "/metrics":
        return
    LATENCY.labels(method, route, str(status)).observe(seconds)


def _line(name: str, labels: dict, value) -> str:
    lbl = ",".join(f'{k}="{v}"' for k, v in labels.items())
    return f"{name}{{{lbl}}} {value}"


async def _db_metrics() -> list[str]:
    async with db.pool().acquire() as conn:
        accepted = await conn.fetch(
            "SELECT issue_id, category, count(*) AS n, count(*) FILTER (WHERE status = 'withdrawn') AS w "
            "FROM applications GROUP BY issue_id, category")
        cats = await conn.fetch("SELECT issue_id, code, quota_units, accepted_units FROM issue_categories")
        series = await conn.fetch("SELECT issue_id, code, cap_units, accepted_units FROM issue_series")

    out = [
        "# HELP ncd_applications_accepted_total Applications ever accepted (read from the database)",
        "# TYPE ncd_applications_accepted_total counter",
    ]
    withdrawn: dict[str, int] = {}
    for r in accepted:
        out.append(_line("ncd_applications_accepted_total", {"issue": r["issue_id"], "category": r["category"]}, r["n"]))
        withdrawn[str(r["issue_id"])] = withdrawn.get(str(r["issue_id"]), 0) + r["w"]
    out += ["# HELP ncd_withdrawals_total Applications withdrawn (read from the database)",
            "# TYPE ncd_withdrawals_total counter"]
    for issue, n in withdrawn.items():
        out.append(_line("ncd_withdrawals_total", {"issue": issue}, n))
    out += ["# HELP ncd_units_available Units still available per category",
            "# TYPE ncd_units_available gauge"]
    out += [_line("ncd_units_available", {"issue": r["issue_id"], "category": r["code"]},
                  r["quota_units"] - r["accepted_units"]) for r in cats]
    out += ["# HELP ncd_units_accepted Units accepted per category", "# TYPE ncd_units_accepted gauge"]
    out += [_line("ncd_units_accepted", {"issue": r["issue_id"], "category": r["code"]}, r["accepted_units"]) for r in cats]
    out += ["# HELP ncd_series_units_available Units still available per series",
            "# TYPE ncd_series_units_available gauge"]
    out += [_line("ncd_series_units_available", {"issue": r["issue_id"], "series": r["code"]},
                  r["cap_units"] - r["accepted_units"]) for r in series]
    return out


async def render() -> str:
    lines: list[str] = []
    try:
        lines = await _db_metrics()
        up = 1
    except Exception:  # noqa: BLE001 - metrics must still answer when the DB is down
        log.warning("database metrics unavailable")
        up = 0
    lines += ["# HELP ncd_db_up 1 if the database answered the last metrics query",
              "# TYPE ncd_db_up gauge", f"ncd_db_up {up}"]
    return generate_latest(REGISTRY).decode() + "\n".join(lines) + "\n"
