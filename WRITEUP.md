# Write-up

## The atomic decision

Every application is decided in one Postgres transaction (READ COMMITTED) that
takes row locks in one fixed global order:

**idempotency row → category row → series rows (sorted by code) → PAN row → issue row**

- **Category quota:** `UPDATE issue_categories SET accepted = accepted + n WHERE … AND quota - accepted >= n`.
  Check and change are one statement on a locked row; a waiting request re-evaluates
  the `WHERE` against the committed value, so two requests can never spend the same units.
- **Series caps:** `SELECT … WHERE code = ANY(…) ORDER BY code FOR UPDATE` locks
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
which is about eight round trips plus the commit flush. Locally (Postgres, API and
load generator sharing one CPU core) I measured ~114 accepts/s; 20,000 units sold
out in ~4 s. To raise it without losing correctness:

1. **Shorter hold:** one stored procedure, one round trip.
2. **Sharded quota:** N sub-counter rows summing to the quota, each taken with the same conditional update; if no shard fits, lock all shards in index order and consolidate. Never over-allots; FCFS across shards becomes approximate, which the business must accept.
3. **Faster commit:** better disk, group commit (not `synchronous_commit = off`, which can lose acknowledged accepts).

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

I used Claude (Anthropic) heavily, and want to be clear about the split.

**What I directed and decided:**
- The stack. I chose Python/FastAPI over Spring Boot because the code could be run and load-tested during development, and because I can extend it confidently in a live session.
- The scope: core first, stretch goals skipped.

**What Claude did:**
- Wrote the code, schema, burst script and first drafts of these documents, in small commits.
- Ran everything against a real local Postgres. For example, it switched the load tool from httpx to aiohttp after measuring that the tool, not the server, was the bottleneck. It also found and fixed two wrong checks in its own burst script.

**What I did after:** I reviewed every file, deployed it, and ran the burst
against the live URL. *(Rishabh: replace this paragraph with what you actually
checked, changed or questioned.)*

## What I'd do next

- The exchange outbox.
- The UPI mandate hold with idempotent webhooks.
- The sharded quota for the hot row.
- An idempotency-key cleanup job.
- A pytest + Testcontainers suite in CI running a smaller burst on every commit.
- Per-client rate limiting.
- A metric for deadlock retries.
