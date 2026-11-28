<<<<<<< HEAD
# Write-up

## The atomic decision

Every application is decided in one Postgres transaction (READ COMMITTED) that
takes row locks in one fixed global order:

**idempotency row → category row → series rows (sorted by code) → PAN row → issue row**

- **Category quota:** `UPDATE issue_categories SET accepted = accepted + n WHERE … AND quota - accepted >= n`.
  Check and change are one statement on a locked row; a waiting request re-evaluates
  the `WHERE` against the committed value, so two requests can never spend the same units.
- **Series caps:** `SELECT … WHERE code = ANY(…) ORDER BY code FOR UPDATE` locks the
  requested series in code order; all are checked before any changes (no half-applies).
- **PAN limit:** `INSERT … ON CONFLICT (issue_id, pan) DO UPDATE SET open = open + amount WHERE open + amount <= limit`.
  Keyed by PAN, so two accounts of one person race on the same row.
- **Issue row, last:** `UPDATE issues SET next_seq = next_seq + 1 WHERE id = … AND status = 'open'`
  proves the issue is open and hands out the sequence number in commit order.

Any "no" raises `Decline` and rolls everything back. `CHECK (0 <= accepted <= quota)` is a final net.

**No deadlocks:** the lock order never depends on the order of lines in the
request, and every apply/withdraw follows it; close locks only the issue row.
Deadlock errors would be retried (5×), but the burst saw none.

**Fast decline path:** a lock-free read first declines requests that clearly
cannot fit. Safe, because available units only rise through a withdraw. After
sell-out, the remaining ~17,000 requests never touch the hot row.

## Idempotency

Table `idempotency_keys`, primary key `(client_code, key)`, storing a SHA-256 of
the canonical request (issue id + lines sorted by series) and the application id.
The key row is inserted **first, in the same transaction** as the application, so
both commit or neither does. A parallel same-key request blocks on that row, gets a
unique violation when the first commits, and is answered as a replay (200 +
`Idempotent-Replay: true`); a different hash is 409 `idempotency_conflict`.
Declines store nothing (they moved nothing), so a retry is decided fresh. Keys
live for the life of the issue; a cleanup job is next.

## Close and withdraw races

Close updates the same issue row every apply locks last. An apply holding it
commits before close proceeds; any later one re-reads it, sees `closed` and rolls
back. So nothing commits and no sequence number is issued after close returns
(the burst checks both). Withdraw takes the issue row `FOR SHARE` last, so it
also lands wholly before or after close. Withdraw locks the application row
first: a parallel second withdraw waits, sees `withdrawn`, gets 409. Units come
back only from an `accepted` application, and only what it took, so available
can never exceed quota (the CHECK would refuse it anyway).

## Hot-row throughput

Accepts in a category serialise on its row; throughput ≈ 1 / lock-hold time,
which is about eight round trips plus the commit flush. Running locally I
measured about 240 accepts/s on the hot row, with p50 latency of 71 ms, and all
14 correctness checks passing. To raise the ceiling without losing correctness:

1. **Shorter hold:** one stored procedure, one round trip.
2. **Sharded quota:** N sub-counter rows summing to the quota, each taken with the same conditional update; if no shard fits, lock all shards in index order and consolidate. Never over-allots; FCFS across shards becomes approximate, which the business must accept.
3. **Faster commit:** better disk, group commit (not `synchronous_commit = off`, which can lose acknowledged accepts).

**Live run (Render free tier):** at high client concurrency the full burst hit
502s from the platform's proxy in front of the app. The app itself stayed
correct throughout: no over-allotment, reconciliation ok. The same run at lower
concurrency passed all 14 checks with zero 5xx. The ceiling was the small
instance's CPU, not the design.

## Downstream failure (exchange upload)

A transactional outbox: the apply transaction also inserts an `exchange_outbox`
row, so "accepted" and "must upload" are one fact. A worker claims rows with
`FOR UPDATE SKIP LOCKED`, uploads with the application id as the exchange
reference (idempotent retries), backs off on failure, and marks done only on
confirmation. Withdraw adds a cancel row, processed after the upload (both dropped
if the upload never went out). Pending uploads near the bidding cut-off page
someone; a day-end reconciliation against the exchange file decides anything left.

## Consistency vs availability

A system of record for money chooses consistency. One primary decides; during
failover or a partition, writes fail fast with 503 and `/readyz` goes red rather
than accepting on a possibly stale node. Replication to the standby should be
synchronous so an acknowledged accept is never lost. Clients retry with the same
idempotency key afterwards, which is safe by construction.

## Observability: what pages me at 10:02

- Any 5xx on the apply route, or `ncd_db_up == 0` / `/readyz` failing.
- The reconciliation check failing: a synthetic monitor polls `GET /issues/{id}` and pages on `reconciliation.ok == false` or available + accepted ≠ quota. That should never happen, so it is critical.
- p99 apply latency above ~2 s for a minute (hot-row saturation or a too-small DB pool).
- Units available not falling and accepts flat while requests keep arriving, which means something is stuck.

## AI usage

I built this with Claude (Anthropic) as a pair, and I want to be clear about
who decided what. The decisions were mine; most of the typing was Claude's.

**1. Understanding the problem before writing anything.** I started by working
through the brief with Claude rather than asking for code: what an NCD public
issue is, where the contention really sits (one counter row per category), and
which requirements were hard rules versus preferences. The output of that step
was a shared understanding of the problem, not a line of code.

**2. Choosing the stack.** I weighed Spring Boot against FastAPI on three
points: whether the code could actually be run and load-tested while we built
it, how it would behave on a free-tier cold start, and how confidently I could
extend it live in front of an interviewer. The brief allows any language and
the scoring gives no points for one, so I chose FastAPI + Postgres. I also set
the scope: core requirements complete and verified, stretch goals skipped.

**3. Agreeing the design before the code.** We settled the mechanism first —
one transaction per application, a fixed global lock order, conditional updates
that check and change in a single statement, and database CHECK constraints as a
last net — along with the rules the brief left open, such as all-or-nothing
partial fills. Only then did implementation start.

**4. Building it in small pieces, each one verified.** Claude wrote the code in
19 small commits against a real local Postgres, running it at every step rather
than writing the whole thing and hoping. Two things that came out of that loop:
the load tool was switched from httpx to aiohttp after measuring that the tool,
not the server, was the bottleneck, and two checks in the burst script itself
turned out to be wrong and were fixed.

**5. Deploying and testing it myself.** I pushed to GitHub, deployed on Render,
and ran the burst against the live URL. At high concurrency it returned 502s. I
checked whether the fault was mine or the platform's: the app stayed correct
throughout — no over-allotment, reconciliation ok — and the same run at lower
concurrency passed all 14 checks with zero 5xx, which pointed at the free
instance's CPU rather than the design.

**6. Reading the result.** I went through the code file by file, concentrating
on `app/orders.py`: why the lock order rules out deadlocks, why the idempotency
key is inserted first inside the same transaction, and how close and withdraw
race safely against apply.

*(Rishabh: add here anything you changed, questioned or rejected yourself — one
concrete example is worth more than the whole section above.)*

## What I'd do next

- The exchange outbox.
- The UPI mandate hold with idempotent webhooks.
- The sharded quota for the hot row.
- An idempotency-key cleanup job.
- A pytest + Testcontainers suite in CI running a smaller burst on every commit.
- Per-client rate limiting.
- A metric for deadlock retries.
=======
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

**Fast decline path.** A lock-free read first declines requests that clearly cannot fit. This is safe because available units only ever rise through a withdraw. After sell-out the remaining ~17,000 requests never touch the hot row.

## Idempotency

Table `idempotency_keys`, primary key `(client_code, key)`, storing a SHA-256 of the canonical request (issue id plus lines sorted by series) and the resulting application id. The key row is inserted **first, inside the same transaction** as the application, so both commit or neither does — a crash between the two cannot double-apply on retry.

A parallel same-key request blocks on that row, hits a unique violation when the first commits, and is answered as a replay: **200** with the original body and `Idempotent-Replay: true`. A different hash for the same key is **409 `idempotency_conflict`**. Declines store nothing, since they moved nothing, so a later retry is decided fresh. Keys live for the life of the issue; a cleanup job is next.

## Close and withdraw races

Close updates the same issue row that every apply locks **last**. An apply already holding it commits before close proceeds; any later one re-reads it, sees `closed`, and rolls back. So nothing commits and no sequence number is issued after close returns — the burst checks both.

Withdraw takes the issue row `FOR SHARE` last, so it also lands wholly before or after close. It locks the **application row first**: a parallel second withdraw waits, sees `withdrawn`, and gets 409. Units come back only from an `accepted` application and only the amount it took, so available can never exceed quota; the CHECK constraint would refuse it anyway.

## Hot-row throughput

Accepts within a category serialise on its counter row, so throughput is roughly 1 / lock-hold time — about eight round trips plus the commit flush. Measured locally: **~240 accepts/s on the hot row, p50 71 ms**, all 14 correctness checks passing. To raise the ceiling without losing correctness:

1. **Shorter hold:** move the whole decision into one stored procedure, one round trip.
2. **Sharded quota:** N sub-counter rows summing to the quota, each taken with the same conditional update; if no shard fits, lock all shards in index order and consolidate. Never over-allots. FCFS across shards becomes approximate, which the business must accept.
3. **Faster commit:** better disk or group commit — not `synchronous_commit = off`, which can lose an acknowledged accept.

**Live run (free tier):** at high client concurrency the platform proxy returned 502s before reaching the app. The app stayed correct throughout — no over-allotment, reconciliation ok — and the same run at lower concurrency passed all 14 checks with zero 5xx. The ceiling was instance CPU, not the design.

## Downstream failure: exchange upload

A **transactional outbox**. The apply transaction also inserts an `exchange_outbox` row, so "accepted" and "must upload" become one fact that commits together. A worker claims rows with `FOR UPDATE SKIP LOCKED`, uploads using the application id as the exchange reference (so retries are idempotent), backs off on failure, and marks the row done only on confirmation. A withdrawal adds a cancel row processed after the upload; if the upload never went out, both are dropped. Pending uploads near the bidding cut-off page someone, and a day-end reconciliation against the exchange file decides anything left over.

## Consistency vs availability

A system of record for money chooses consistency. One primary decides. During failover or a partition, writes fail fast with 503 and `/readyz` goes red rather than accepting on a possibly stale node. Replication to the standby should be synchronous, so an acknowledged accept is never lost. Clients retry with the same idempotency key afterwards, which is safe by construction.

## Observability: what pages me at 10:02

- Any 5xx on the apply route, or `ncd_db_up == 0` / `/readyz` failing.
- **Reconciliation failing.** A synthetic monitor polls `GET /issues/{id}` and pages on `reconciliation.ok == false`, or available + accepted ≠ quota. This should be impossible, so it is critical.
- p99 apply latency above ~2 s for a minute — hot-row saturation or too small a DB pool.
- Units available flat while requests keep arriving: something is stuck.

## AI usage

I built this with Claude (Anthropic). The decisions were mine; most of the typing was Claude's.

**What I directed and decided.** I worked through the brief first — where the contention really sits, which rules were hard requirements — before any code. I chose FastAPI + Postgres over Spring Boot on three grounds: the code could be run and load-tested while it was being written, free-tier cold-start behaviour, and being able to extend it confidently in a live session. I set the scope: core complete and verified, stretch goals skipped. I agreed the mechanism before implementation — one transaction, a fixed lock order, conditional updates, CHECK constraints as a net — and chose all-or-nothing partial fills.

**What Claude did.** Wrote the code, schema, burst script and first document drafts across 19 small commits, running each step against a real local Postgres. Two things came out of that loop: the load tool was switched from httpx to aiohttp after measuring that the tool, not the server, was the bottleneck; and two checks in the burst script itself were wrong and were fixed.

**What I did after.** Pushed, deployed on Render, and ran the burst against the live URL. When it returned 502s I checked whether the fault was mine: the app stayed correct, and a lower-concurrency run passed all 14 checks with zero 5xx, which pointed at instance CPU. I then read the code file by file, concentrating on `app/orders.py`.

## What I'd do next

Exchange outbox · UPI mandate hold with idempotent webhooks · sharded quota for the hot row · idempotency-key cleanup job · pytest + Testcontainers in CI running a smaller burst per commit · per-client rate limiting · a deadlock-retry metric.
>>>>>>> 807f893 (WRITEUP: trim to two pages)
