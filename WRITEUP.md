# NCD Public Issue Order Book — Write-up

Rishabh Chamoli · Deploy & Observe round · FastAPI + Postgres

## The atomic decision

Every application is decided in **one Postgres transaction** (READ COMMITTED) that takes row locks in one fixed global order:

**idempotency row → category row → series rows (sorted by code) → PAN row → issue row**

- **Category quota:** `UPDATE issue_categories SET accepted = accepted + n WHERE … AND quota - accepted >= n`. Check and change are one statement on a locked row; a waiting request re-evaluates the `WHERE` against the committed value, so two requests can never spend the same units.
- **Series caps:** `SELECT … WHERE code = ANY(…) ORDER BY code FOR UPDATE` locks the requested series in code order. All are checked before any are changed, so there is no half-apply when S1 sells out mid-burst while the category still has room.
- **PAN limit:** `INSERT … ON CONFLICT (issue_id, pan) DO UPDATE SET open = open + amount WHERE open + amount <= limit`. Keyed on the **PAN**, not the client code, so two demat accounts of one person race on the same row.
- **Issue row, last:** `UPDATE issues SET next_seq = next_seq + 1 WHERE id = … AND status = 'open'` proves the issue is open and hands out the sequence number in commit order.

Any "no" raises a decline and rolls the whole transaction back. `CHECK (0 <= accepted <= quota)` is a final net.

**Partial-fill rule: all-or-nothing** across every line of an application.

**No deadlocks.** The lock order never depends on the order of lines in the request, and every apply and withdraw follows it; close locks only the issue row. So the reversed-order storm (S3+S2+S1 against S1+S2+S3) takes the same path as the forward one. Deadlock errors would be retried up to 5 times; the burst saw none.

**Fast decline path.** A lock-free read first declines requests that clearly cannot fit. This is safe because available units only ever rise through a withdraw. After sell-out most of the remaining requests never touch the hot row.

## Idempotency

Table `idempotency_keys`, primary key `(client_code, key)`, storing a SHA-256 of the canonical request (issue id plus lines sorted by series) and the resulting application id. The key row is inserted **first, inside the same transaction** as the application, so both commit or neither does — a crash between the two cannot double-apply on retry.

A parallel same-key request blocks on that row, hits a unique violation when the first commits, and is answered as a replay: **200** with the original body and `Idempotent-Replay: true`. A different hash for the same key is **409 `idempotency_conflict`**. Declines store nothing, since they moved nothing, so a later retry is decided fresh. Keys live for the life of the issue; a cleanup job is next.

## Close and withdraw races

Close updates the same issue row that every apply locks **last**. An apply already holding it commits before close proceeds; any later one re-reads it, sees `closed`, and rolls back. So nothing commits and no sequence number is issued after close returns — the burst checks both.

Withdraw takes the issue row `FOR SHARE` last, so it also lands wholly before or after close. It locks the **application row first**: a parallel second withdraw waits, sees `withdrawn`, and gets 409. Units come back only from an `accepted` application and only the amount it took, so available can never exceed quota; the CHECK constraint would refuse it anyway.

## Hot-row throughput

Accepts within a category serialise on its counter row, so throughput is roughly 1 / lock-hold time — about eight round trips plus the commit flush. Measured locally: **~620 accepts/s on the hot row, p50 174 ms**, all 14 correctness checks passing. The same burst against the deployed free-tier instance runs about seven times slower per request (p50 1.16 s, below) — a smaller box, not a different mechanism. To raise the ceiling without losing correctness:

1. **Shorter hold:** move the whole decision into one stored procedure, one round trip.
2. **Sharded quota:** N sub-counter rows summing to the quota, each taken with the same conditional update; if no shard fits, lock all shards in index order and consolidate. Never over-allots. FCFS across shards becomes approximate, which the business must accept.
3. **Faster commit:** better disk or group commit — not `synchronous_commit = off`, which can lose an acknowledged accept.

**Live run (Render free tier).** The full burst — 20,000 investors, 25,530 requests — passed all 14 checks against the deployed service: 19,999 of 20,000 units allotted with 1 left over (smaller than the smallest declined request), S1 sold out exactly at its 4,000 cap, **zero 5xx and zero timeouts**, p50 1.16 s / p99 4.72 s across 6 minutes. One honest caveat, measured rather than assumed: the load generator has to be held to ~100 concurrent connections. Above that the platform edge stops completing TLS handshakes — `/healthz`, which touches no database and runs no application code, times out at 200 concurrent while staying clean and sub-second at 100 — so what fails there is connection acceptance in front of the app, not the order book. The same burst at full 500-way concurrency passes locally, where no edge sits in the path.

## Downstream failure: exchange upload

A **transactional outbox**. The apply transaction also inserts an `exchange_outbox` row, so "accepted" and "must upload" become one fact that commits together. A worker claims rows with `FOR UPDATE SKIP LOCKED`, uploads using the application id as the exchange reference (so retries are idempotent), backs off on failure, and marks the row done only on confirmation. A withdrawal adds a cancel row processed after the upload; if the upload never went out, both are dropped. Pending uploads near the bidding cut-off page someone, and a day-end reconciliation against the exchange file decides anything left over.

## Consistency vs availability

A system of record for money chooses consistency. One primary decides. During failover or a partition, writes fail fast with 503 and `/readyz` goes red rather than accepting on a possibly stale node. Replication to the standby should be synchronous, so an acknowledged accept is never lost. Clients retry with the same idempotency key afterwards, which is safe by construction.

## Observability: what pages me at 10:02

- Any 5xx on the apply route, or `ncd_db_up == 0` / `/readyz` failing.
- **Reconciliation failing.** A synthetic monitor polls `GET /issues/{id}` and pages on `reconciliation.ok == false`, or available + accepted ≠ quota. This should be impossible, so it is critical.
- p99 apply latency above ~2 s for a minute — hot-row saturation or too small a DB pool.
- Units available flat while requests keep arriving: something is stuck.

Logs are JSON, one object per line, each carrying the request id; `GET /logs` (admin) replays the last 2,000 lines from the instance that answers, for when platform access is not to hand.

## AI usage

I built this with Claude (Anthropic). The decisions were mine; most of the typing was Claude's.

**What I directed and decided.** I worked through the brief first — where the contention really sits, which rules were hard requirements — before any code. I chose FastAPI + Postgres over Spring Boot on three grounds: the code could be run and load-tested while it was being written, free-tier cold-start behaviour, and being able to extend it confidently in a live session. I set the scope: core complete and verified, stretch goals skipped. I agreed the mechanism before implementation — one transaction, a fixed lock order, conditional updates, CHECK constraints as a net — and chose all-or-nothing partial fills.

**What Claude did.** Wrote the code, schema, burst script and first document drafts across 19 small commits, running each step against a real local Postgres. Two things came out of that loop: the load tool was switched from httpx to aiohttp after measuring that the tool, not the server, was the bottleneck; and two checks in the burst script itself were wrong and were fixed.

**What I did after.** Pushed, deployed on Render, and ran the burst against the live URL. It failed, and the useful part was deciding whose fault that was: I probed `/healthz`, which touches no database and runs no application code, and found it clean at 100 concurrent connections but timing out at 200 — the platform edge refusing handshakes, not the order book. Within that limit the full burst passed all 14 checks. I then read the code file by file, concentrating on `app/orders.py`.

## What I'd do next

Exchange outbox · UPI mandate hold with idempotent webhooks · sharded quota for the hot row · idempotency-key cleanup job · pytest + Testcontainers in CI running a smaller burst per commit · per-client rate limiting · a deadlock-retry metric.
