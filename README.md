# NCD Public Issue Order Book

A JSON API that takes investor applications for a public NCD issue, first come
first served against fixed category quotas, and stays correct when tens of
thousands of investors apply in the same second.

Stack: Python 3.12, FastAPI, asyncpg, PostgreSQL 16. One database; all
correctness lives in it. Start reading at **`app/orders.py`**: the whole
atomic decision, lock order and close/withdraw logic is in that one file.

## Run it

```bash
docker compose up --build        # API on http://localhost:8000, Postgres alongside
# or: make up                    # same, and waits until /readyz is green
```

No manual steps: the API waits for Postgres and runs migrations itself.
Default local admin key is `dev-admin-key` (override with `ADMIN_KEY=... docker compose up`).

| Env var | Meaning |
|---|---|
| `DATABASE_URL` | Postgres URL |
| `ADMIN_KEY` | static key for admin endpoints, sent as `X-Admin-Key` |
| `JWT_SECRET` | signs investor bearer tokens (HS256) |
| `DB_POOL_MAX` | max DB connections per instance (default 20) |

## One-command burst

```bash
ADMIN_KEY=<key> ./burst.sh <BASE_URL>          # e.g. https://ncd-order-book.onrender.com
make burst BASE_URL=<url> ADMIN_KEY=<key>      # same thing
make burst-small                               # quick local sanity run
```

It needs only `python3`; it creates its own virtualenv. It waits for `/readyz`
(cold start), seeds 20,000 Category IV clients plus 40 PANs with two client
codes each, then:

- **withdraw drill:** a foreign withdraw must get 404; 10 parallel withdraws must give exactly one success.
- **PAN drill:** each shared PAN fires 40 parallel ₹1 lakh applications on a roomy issue; exactly ₹10 lakh may get in.
- **stampede:** one application per client (70% S1+S2+S3, half of them in reverse order, 30% S2+S3), 10% duplicate retries, a 50-way same-key storm, shared-PAN requests and a body-spoof attempt. The issue is closed after 70% of requests finish, while a poller reads `GET /issues/{id}` the whole time.

It prints the outcome distribution, hot-row accept rate, p50/p99 latency,
final reconciliation, and PASS/FAIL for every point of the correctness bar
(including that `/metrics` matches the API and what the tool saw). Exit code 1 if anything fails.

Local result (everything, including the load generator, on one shared CPU core):

```
409 category_exhausted 16802 | 409 issue_closed 7530 | 201 accepted 492
409 series_exhausted 369     | 200 idempotent_replay 337 | 5xx: 0
category IV quota 20000 accepted 20000 available 0 lines 20000 OK
series S1 cap 4000 accepted 4000 (sold out mid-burst, category still open)
p50 953 ms  p99 2892 ms   — all 14 checks PASS
```

## API

Admin endpoints need `X-Admin-Key`. Investor endpoints need `Authorization: Bearer <token>`.
Money is integer paise, coupons are basis points.

| Method & path | Who | Notes |
|---|---|---|
| `POST /clients` | admin | `{client_code, pan, category}` → 201. Same client again → 200; different details → 409 `client_exists` |
| `POST /auth/token` | admin | `{client_code}` → `{access_token}` (JWT, subject = client code) |
| `POST /issues` | admin | creates an open issue. Category IV gets a ₹10 lakh per-PAN limit unless set explicitly |
| `GET /issues/{id}` | anyone | per category and series: quota/cap, accepted, available, plus a `reconciliation` block that sums accepted lines in the same snapshot |
| `POST /issues/{id}/close` | admin | hard line; closing twice is fine |
| `POST /issues/{id}/applications` | investor | needs `Idempotency-Key`. 201 accepted; 200 + `Idempotent-Replay: true` for a replay |
| `POST /applications/{id}/withdraw` | owner | 200; 404 if not yours; 409 `already_withdrawn` / `issue_closed` |
| `GET /applications/{id}` | owner | 404 if not yours |
| `GET /healthz` | anyone | liveness, never touches the DB |
| `GET /readyz` | anyone | runs `SELECT 1`; 503 if the DB is unreachable (fails closed) |
| `GET /metrics` | anyone | Prometheus text |
| `GET /logs` | admin | `?limit=N` (1-2000, default 200) → the recent JSON log lines of that one instance |

Identity, PAN and category always come from the token and the client master.
`client_code`, `pan` or `category` in an application body are ignored.

### Rules I chose

**Partial fill: all-or-nothing.** An application is accepted whole or declined
whole, across all its series. So when a category sells out, the units left over
are fewer than the smallest request that was declined for `category_exhausted`.

**Declines (409, with `reason`):** `issue_closed`, `category_exhausted`,
`series_exhausted` (body names the series), `pan_limit_exceeded`,
`idempotency_conflict`; for withdraw also `already_withdrawn`.
**Bad input (422):** `below_min_units`, `unknown_series`, `duplicate_series`,
`missing_idempotency_key`, `invalid_request` (shape/negative units; input is never echoed back).
**401** missing/bad token or admin key. **503** `database_unavailable` if Postgres is down (never an unhandled 500).

**Idempotency:** keys are scoped to the client code and stored in the same
transaction as the application. A replay returns the application as it is now
(so after a withdraw it shows `withdrawn`). A declined request stores nothing,
so retrying it is decided fresh, which is safe because a decline moved nothing.

## Metrics

| Metric | Source |
|---|---|
| `ncd_applications_accepted_total{issue,category}` | database, at scrape time |
| `ncd_withdrawals_total{issue}` | database |
| `ncd_units_available{issue,category}`, `ncd_units_accepted{issue,category}` | database |
| `ncd_series_units_available{issue,series}` | database |
| `ncd_applications_declined_total{issue,reason}` | this process (409 reasons + `idempotent_replay`) |
| `ncd_http_request_duration_seconds{method,route,status}` | this process (histogram) |
| `ncd_db_up` | 1 if the DB answered the metrics query |

**More than one instance:** database-backed series are identical whichever
instance you scrape (take any one, don't sum). Declines and latency are per
process; sum them across instances. Each container runs exactly one process
so there is no hidden per-worker split.

## Logs

One JSON object per line on stdout: `ts, level, logger, msg, request_id`, plus
`method, route, status, duration_ms, client_code` for every request and
`client_code, issue_id, outcome, reason, application_id, sequence_no, total_units`
for every application and withdraw. The request id is also returned as
`X-Request-Id` (a safe incoming one is reused). No full PAN and no token is ever logged;
responses show PANs masked as `ABCXXXX34F`.

`GET /logs?limit=N` (admin key, N between 1 and 2000, default 200) returns
`{"count", "lines"}`, the most recent lines oldest first, parsed back into
objects — handy for reading live logs without platform access. The same
formatter writes stdout and the buffer, so a line here is the line the platform
shows, masking included. **The buffer is in memory and per instance:** a ring
of the last 2000 lines inside one process. It starts empty on every restart or
redeploy, and with more than one instance you only ever see the lines of the
instance that happened to answer, never an aggregate. For anything beyond a
quick look, read the platform's own logs.

## Deploy (Render)

1. Push this repo to GitHub.
2. Render → **New → Blueprint** → pick the repo. `render.yaml` creates the web service (Docker) and a Postgres database.
3. Set `ADMIN_KEY` when asked; `JWT_SECRET` is generated.
4. When the deploy is live: `ADMIN_KEY=<key> ./burst.sh https://<your-service>.onrender.com`.

Free instances sleep when idle; the first request wakes them and `/readyz`
turns green once the DB answers (the burst script waits for that). Logs:
Render dashboard → service → Logs.

## Layout

```
app/orders.py         apply / withdraw / close: the atomic decision (read this first)
app/routes/           HTTP endpoints
app/issue_state.py    GET /issues/{id} snapshot and reconciliation
app/db.py             pool, migrations, transaction retry on deadlock
app/auth.py           admin key, JWT, client master cache
app/metrics.py        /metrics
app/middleware.py     request id + access log
migrations/           SQL schema (with CHECK constraints as a last safety net)
scripts/burst.py      the burst and correctness checker
```
# NCD-Public-Order-Issue-Book
