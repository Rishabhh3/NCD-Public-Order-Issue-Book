# Write-up

## The atomic decision

Every application is decided in one Postgres transaction (READ COMMITTED) that
takes row locks in one fixed global order:

**idempotency row → category row → series rows (sorted by code) → PAN row → issue row**

- **Category quota:** `UPDATE issue_categories SET accepted = accepted + n WHERE … AND quota - accepted >= n`.
  The check and the change are one statement on a locked row. A concurrent
  request waits for the lock, and Postgres re-evaluates the `WHERE` against the
  committed value before deciding, so two requests can never both spend the
  same last units.
- **Series caps:** `SELECT … WHERE code = ANY(…) ORDER BY code FOR UPDATE` locks
  every requested series in code order. All of them are checked before any is
  changed, so an application never half-applies.
- **PAN limit:** `INSERT … ON CONFLICT (issue_id, pan) DO UPDATE SET open = open + amount WHERE open + amount <= limit`.
  It is keyed by PAN, not client code, so two accounts of one person race on the same row.
- **Issue row, last:** `UPDATE issues SET next_seq = next_seq + 1 WHERE id = … AND status = 'open'`
  both proves the issue is still open and hands out the sequence number.

If any step says no, a `Decline` is raised and the whole transaction rolls back.
Nothing moves. `CHECK (0 <= accepted <= quota)` constraints are a final net.

**Why it can't deadlock:** a deadlock needs two transactions locking the same
rows in opposite orders. Here the order never depends on the order of lines in
the request. Every apply and withdraw locks exactly one category, then series
in code order, then PAN, then the issue. Close locks only the issue row.
Deadlock errors would still be retried (up to 5 times), but the burst saw zero.

**Fast decline path:** before the transaction, one lock-free read declines
requests that clearly cannot fit (issue closed, category or series sold out).
That is safe because available units only go up through a withdraw. Once the
category sells out, the remaining ~17,000 requests never touch the hot row.

## Idempotency

Keys live in `idempotency_keys`, primary key `(client_code, key)`, with a
SHA-256 of the canonical request (issue id plus lines sorted by series) and the
application id. The key row is the **first** thing inserted in the same
transaction as the application, so the key and the application commit
together or not at all; there is no window where a crash leaves one without the
other. A parallel request with the same key blocks on that uncommitted row,
gets a unique violation once the first commits, and is answered as a replay
(200 + `Idempotent-Replay: true`). A different hash gives 409
`idempotency_conflict`. Declines store nothing, so a retried decline is decided
fresh. Keys are kept for the life of the issue; a cleanup job deleting keys of
issues closed more than a few days ago is next.

## Close and withdraw races

Close is `UPDATE issues SET status = 'closed'` on the same row every apply takes
last. An apply that holds the row commits before close can proceed. Any apply
that reaches the row afterwards re-reads it, sees `closed`, and rolls back. So
no application commits after close returns, and no sequence number is issued
after it (the burst checks both). Withdraw takes the issue row `FOR SHARE` as
its last lock, so it too lands entirely before or after close.

Withdraw locks the application row first. A second parallel withdraw waits,
then sees `withdrawn` and gets 409, so exactly one succeeds. Units are returned
only from an `accepted` application, and only the units that application took,
so available can never exceed quota. The CHECK constraint would reject it anyway.

## Hot-row throughput

Every accept in a category serialises on that category row. Throughput is
roughly 1 / (time the lock is held). Here that is the rest of the
transaction: about eight round trips plus the commit's disk flush. Locally,
with Postgres, the API and the load generator sharing one CPU core, I measured
about 114 accepts/s, so 20,000 units sold out in about 4 s. Ways to raise the
ceiling without giving up correctness:

1. **Shorter hold.** Move the transaction into one stored procedure (one round trip), so the lock is held only for in-database time.
2. **Sharded quota.** Split the quota into N sub-counter rows that sum to the quota. A request takes from one shard with the same conditional update. If no single shard can fit it, it locks all shards in index order and consolidates. The sum can never exceed the quota. The cost is a weaker "first come" guarantee across shards, which has to be agreed with the business.
3. **Faster commit.** Better disk and group commit. Not `synchronous_commit = off`, which could lose acknowledged accepts.

## Downstream failure (exchange upload)

Use a transactional outbox. The apply transaction also inserts an
`exchange_outbox` row, so "accepted" and "must be uploaded" are one fact. A
worker claims rows with `FOR UPDATE SKIP LOCKED` and uploads them using the
application id as the exchange-side reference (so retries are idempotent). It
retries with backoff, and marks rows done only on a confirmed response. A
withdraw adds a cancel row for the same application. The worker processes one
application's rows in order; if the upload never happened, both rows are
dropped. Uploads still pending as the bidding window nears close raise an
alert. At day end we reconcile against the exchange's file, and any application
that never reached the exchange is treated as not allotted and the investor is told.

## Consistency vs availability

This is a system of record for money, so I choose consistency. A single primary
decides everything. During a failover or partition, writes fail fast with 503
`database_unavailable` and `/readyz` goes red, rather than accepting on a node
that might be stale. Replication should be synchronous to a standby, so an
acknowledged accept is never lost on failover. Clients retry with the same
idempotency key once the new primary is up, which is safe by construction.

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
