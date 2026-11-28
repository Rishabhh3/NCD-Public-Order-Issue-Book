#!/usr/bin/env python3
"""Opening-minute stampede against a running service, then a full check.

    python scripts/burst.py http://localhost:8000 --admin-key devkey
    ./burst.sh https://your-app.onrender.com          (reads ADMIN_KEY from env)

What it does
  1. Waits for /readyz (survives a cold start).
  2. Seeds clients (all Category IV) plus 40 PANs with two client codes each.
  3. Withdraw drill on a small side issue: foreign withdraw -> 404,
     10 parallel withdraws -> exactly one success.
  4. Creates the burst issue (Category IV quota far below demand, S1 cap
     small enough to sell out mid-burst) and fires everything at once:
       - one application per client; 70% ask for S1+S2+S3 (half in reverse
         order), 30% for S2+S3
       - 10% of clients send the same request 2-4 times in parallel (same key)
       - one client fires 50 parallel requests with the same key
       - each shared-PAN code fires 20 parallel Rs 1 lakh applications
       - one request tries to spoof another client in the body
       - the issue is closed once ~70% of requests have finished
     A poller reads GET /issues/{id} throughout and checks reconciliation.
  5. Prints the outcome distribution, p50/p99 latency, final reconciliation,
     and PASS/FAIL for every point of the correctness bar.
"""
import argparse
import asyncio
import json
import os
import random
import secrets
import statistics
import string
import sys
import time
from collections import Counter, defaultdict

import aiohttp


class Resp:
    def __init__(self, status, headers, body):
        self.status_code, self.headers, self._body = status, headers, body

    def json(self):
        try:
            return json.loads(self._body)
        except ValueError:
            return {}

    @property
    def text(self):
        return self._body.decode(errors="replace")


class Http:
    """Tiny wrapper over aiohttp (much lighter on CPU than httpx under load)."""

    def __init__(self, base, timeout, limit):
        self.base, self.timeout, self.limit = base, timeout, limit
        self.session = None  # created on first use, inside the event loop

    async def request(self, method, path, json=None, headers=None):
        if self.session is None:
            self.session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout),
                connector=aiohttp.TCPConnector(limit=self.limit, ttl_dns_cache=300),
            )
        async with self.session.request(method, self.base + path, json=json, headers=headers) as r:
            return Resp(r.status, r.headers, await r.read())

    async def get(self, path, headers=None):
        return await self.request("GET", path, headers=headers)

    async def post(self, path, json=None, headers=None):
        return await self.request("POST", path, json=json if json is not None else {}, headers=headers)

    async def aclose(self):
        if self.session is not None:
            await self.session.close()


NET_ERRORS = (aiohttp.ClientError, asyncio.TimeoutError)

FACE = 100_000  # paise per unit
LAKH_UNITS = 100  # Rs 1 lakh = 100 units
PAN_LIMIT_PAISE = 100_000_000  # Rs 10 lakh


def pan_for(run: str, n: int, last: str) -> str:
    a, rest = divmod(n, 10_000)
    letters = ""
    for _ in range(3):
        a, r = divmod(a, 26)
        letters = string.ascii_uppercase[r] + letters
    return f"{run}{letters}{rest:04d}{last}"


def pct(values, p):
    if not values:
        return 0.0
    values = sorted(values)
    k = min(len(values) - 1, max(0, int(round(p / 100 * len(values))) - 1))
    return values[k]


class Burst:
    def __init__(self, args):
        self.args = args
        self.base = args.base_url.rstrip("/")
        self.admin = {"X-Admin-Key": args.admin_key}
        self.run = "".join(random.choices(string.ascii_uppercase, k=2))
        self.tag = secrets.token_hex(3)
        self.http = Http(self.base, args.timeout, args.concurrency)
        self.checks: list[tuple[str, bool, str]] = []

    def check(self, name, ok, detail=""):
        self.checks.append((name, bool(ok), detail))

    async def admin_post(self, path, body):
        return await self.http.post(path, json=body, headers=self.admin)

    # ---------------------------------------------------------------- setup
    async def wait_ready(self):
        print(f"waiting for {self.base}/readyz ...", flush=True)
        deadline = time.time() + 180
        while time.time() < deadline:
            try:
                r = await self.http.get("/readyz")
                if r.status_code == 200:
                    print("service is ready", flush=True)
                    return
            except NET_ERRORS:
                pass
            await asyncio.sleep(2)
        sys.exit("service never became ready")

    async def gather_limited(self, coros, limit):
        sem = asyncio.Semaphore(limit)

        async def run(c):
            async with sem:
                return await c

        return await asyncio.gather(*(run(c) for c in coros))

    async def seed(self):
        a = self.args
        clients = []  # (code, pan)
        for i in range(a.clients):
            clients.append((f"B{self.tag}{i}", pan_for(self.run, i, "A")))
        shared = []  # list of (pan, [code_a, code_b])
        for j in range(a.shared_pans):
            pan = pan_for(self.run, j, "Z")
            shared.append((pan, [f"P{self.tag}{j}a", f"P{self.tag}{j}b"]))
        all_clients = clients + [(c, pan) for pan, codes in shared for c in codes]

        t0 = time.time()

        async def create(code, pan):
            for _ in range(5):
                try:
                    r = await self.admin_post("/clients", {"client_code": code, "pan": pan, "category": "IV"})
                    if r.status_code in (200, 201):
                        return
                except NET_ERRORS:
                    pass
                await asyncio.sleep(0.5)
            raise RuntimeError(f"could not create client {code}")

        await self.gather_limited([create(c, p) for c, p in all_clients], a.seed_concurrency)
        print(f"seeded {len(all_clients)} clients in {time.time() - t0:.1f}s", flush=True)

        t0 = time.time()
        tokens = {}

        async def token(code):
            for _ in range(5):
                try:
                    r = await self.admin_post("/auth/token", {"client_code": code})
                    if r.status_code == 200:
                        tokens[code] = r.json()["access_token"]
                        return
                except NET_ERRORS:
                    pass
                await asyncio.sleep(0.5)
            raise RuntimeError(f"could not get token for {code}")

        await self.gather_limited([token(c) for c, _ in all_clients], a.seed_concurrency)
        print(f"issued {len(tokens)} tokens in {time.time() - t0:.1f}s", flush=True)
        self.clients, self.shared, self.tokens = clients, shared, tokens
        self.pan_of = {c: p for c, p in all_clients}

    def auth(self, code, key=None):
        h = {"Authorization": f"Bearer {self.tokens[code]}"}
        if key:
            h["Idempotency-Key"] = key
        return h

    async def create_issue(self, name, quota_iv, s1_cap, s2_cap, s3_cap):
        body = {
            "name": name, "face_value_paise": FACE, "min_units": 10,
            "series": [
                {"code": "S1", "tenor_months": 24, "coupon_bps": 910, "frequency": "annual", "cap_units": s1_cap},
                {"code": "S2", "tenor_months": 36, "coupon_bps": 935, "frequency": "monthly", "cap_units": s2_cap},
                {"code": "S3", "tenor_months": 60, "coupon_bps": 975, "frequency": "annual", "cap_units": s3_cap},
            ],
            "categories": [
                {"code": "I", "quota_units": 5000}, {"code": "II", "quota_units": 5000},
                {"code": "III", "quota_units": 20000},
                {"code": "IV", "quota_units": quota_iv, "per_pan_limit_paise": PAN_LIMIT_PAISE},
            ],
        }
        r = await self.admin_post("/issues", body)
        if r.status_code != 201:
            sys.exit(f"create issue failed: {r.status_code} {r.text}")
        return r.json()["id"]

    # --------------------------------------------------------- withdraw drill
    async def withdraw_drill(self):
        issue = await self.create_issue(f"W-{self.tag}", 1000, 1000, 1000, 1000)
        owner, other = self.clients[0][0], self.clients[1][0]
        r = await self.http.post(f"/issues/{issue}/applications", headers=self.auth(owner, f"w-{self.tag}"),
                                 json={"lines": [{"series": "S2", "units": 30}, {"series": "S1", "units": 20}]})
        if r.status_code != 201:
            self.check("7. withdraw drill setup", False, f"apply got {r.status_code} {r.text}")
            return
        app_id = r.json()["application_id"]
        before = (await self.http.get(f"/issues/{issue}")).json()
        rf = await self.http.post(f"/applications/{app_id}/withdraw", headers=self.auth(other))
        after = (await self.http.get(f"/issues/{issue}")).json()
        self.check("6. foreign withdraw is 404 and changes nothing",
                   rf.status_code == 404 and before["categories"] == after["categories"], f"got {rf.status_code}")
        results = await asyncio.gather(*[
            self.http.post(f"/applications/{app_id}/withdraw", headers=self.auth(owner)) for _ in range(10)])
        codes = Counter(x.status_code for x in results)
        state = (await self.http.get(f"/issues/{issue}")).json()
        iv = next(c for c in state["categories"] if c["code"] == "IV")
        self.check("7. 10 parallel withdraws -> exactly one success",
                   codes.get(200, 0) == 1 and iv["available_units"] == iv["quota_units"] and not any(
                       s >= 500 for s in codes), f"statuses {dict(codes)}, IV available {iv['available_units']}/{iv['quota_units']}")
        await self.admin_post(f"/issues/{issue}/close", {})
        rc = await self.http.post(f"/applications/{app_id}/withdraw", headers=self.auth(owner))
        self.check("7b. withdraw after close is 409 issue_closed",
                   rc.status_code == 409 and rc.json().get("reason") == "issue_closed", f"got {rc.status_code}")

    # -------------------------------------------------------------- PAN drill
    async def pan_drill(self):
        """Side issue with plenty of room, so only the PAN limit can stop them:
        each shared PAN fires 20 parallel Rs 1 lakh applications from each of
        its two client codes (40 per PAN). Exactly Rs 10 lakh must get in."""
        issue = await self.create_issue(f"P-{self.tag}", 10_000_000, 10_000_000, 10_000_000, 10_000_000)
        reqs = [(pan, code, n) for pan, codes in self.shared for code in codes for n in range(20)]
        random.shuffle(reqs)

        async def one(pan, code, n):
            # A transport failure is the network, not an answer: retry it. The
            # idempotency key is fixed, so the request is still decided once --
            # either the lost attempt landed (we get the replay) or it never did.
            key = f"pd-{code}-{n}"
            last = None
            for attempt in range(4):
                try:
                    r = await self.http.post(f"/issues/{issue}/applications", headers=self.auth(code, key),
                                             json={"lines": [{"series": "S3", "units": LAKH_UNITS}]})
                    return pan, r.status_code, r.json(), r.headers.get("idempotent-replay") == "true"
                except NET_ERRORS as e:
                    last = e
                    await asyncio.sleep(0.5 * (attempt + 1))
            return pan, 0, {"reason": f"transport:{type(last).__name__}"}, False

        res = await self.gather_limited([one(*x) for x in reqs], self.args.concurrency)
        per_pan = defaultdict(int)
        for pan, status, data, replay in res:
            # A replay here is our own retry: the first attempt was accepted.
            if status == 201 or (status == 200 and replay):
                per_pan[pan] += data["amount_paise"]
        statuses = Counter(f"{st} {d.get('reason', '')}".strip() for _, st, d, _ in res)
        lost = sum(1 for _, st, _, _ in res if st == 0)
        exact = all(per_pan[p] == PAN_LIMIT_PAISE for p, _ in self.shared)
        self.check("5a. PAN limit across two client codes (side issue)",
                   exact and not any(st >= 500 for _, st, _, _ in res),
                   f"{len(self.shared)} PANs x 40 parallel Rs 1 lakh -> every PAN at exactly Rs 10 lakh: {exact}; "
                   f"{dict(statuses)}" + (f"; {lost} request(s) lost to the network after 4 tries" if lost else ""))
        await self.admin_post(f"/issues/{issue}/close", {})

    # ----------------------------------------------------------------- burst
    def build_requests(self):
        """Each item: dict(code, key, lines, group, kind)."""
        reqs = []
        rnd = random.Random(42)
        for i, (code, _) in enumerate(self.clients[2:], start=2):
            total = rnd.randint(10, 60)
            if rnd.random() < 0.7:
                a = rnd.randint(1, total - 2)
                b = rnd.randint(1, total - a - 1)
                parts = {"S1": a, "S2": b, "S3": total - a - b}
                order = ["S1", "S2", "S3"] if i % 2 == 0 else ["S3", "S2", "S1"]
            else:
                a = rnd.randint(1, total - 1)
                parts = {"S2": a, "S3": total - a}
                order = ["S2", "S3"] if i % 2 == 0 else ["S3", "S2"]
            lines = [{"series": s, "units": parts[s]} for s in order]
            key = f"k-{code}"
            copies = rnd.randint(2, 4) if rnd.random() < self.args.retry_pct / 100 else 1
            for _ in range(copies):
                reqs.append({"code": code, "key": key, "lines": lines, "group": key, "kind": "normal"})
        # 50 parallel requests with one key
        storm = self.clients[2][0]
        reqs = [r for r in reqs if r["code"] != storm]
        storm_reqs = [{"code": storm, "key": f"storm-{self.tag}", "lines": [{"series": "S2", "units": 10}],
                       "group": "storm", "kind": "storm"} for _ in range(50)]
        # shared PANs: 20 parallel Rs 1 lakh applications from each code
        for pan, codes in self.shared:
            for code in codes:
                for n in range(20):
                    reqs.append({"code": code, "key": f"pan-{code}-{n}", "lines": [{"series": "S3", "units": LAKH_UNITS}],
                                 "group": f"pan-{code}-{n}", "kind": "pan"})
        # identity spoof: body names another client and PAN
        spoofer, victim = self.clients[3][0], self.clients[4][0]
        reqs = [r for r in reqs if r["code"] != spoofer]
        reqs.append({"code": spoofer, "key": f"spoof-{self.tag}", "lines": [{"series": "S2", "units": 10}],
                     "group": "spoof", "kind": "spoof",
                     "extra": {"client_code": victim, "pan": self.pan_of[victim], "category": "I"}})
        random.shuffle(reqs)
        return storm_reqs + reqs  # the 50-way same-key storm is sent first, while units remain

    async def run_burst(self):
        a = self.args
        issue = await self.create_issue(f"SHFL-NCD-{self.tag}", a.quota, a.s1_cap, 20000, 25000)
        self.issue = issue
        reqs = self.build_requests()
        n = len(reqs)
        print(f"burst issue {issue}: firing {n} application requests "
              f"(Category IV quota {a.quota} units, S1 cap {a.s1_cap}) ...", flush=True)

        results = []
        done = 0
        close_at = int(n * a.close_at)
        close_info = {}
        close_started = asyncio.Event()
        polls = {"n": 0, "violations": []}
        stop_poll = asyncio.Event()

        async def poller():
            while not stop_poll.is_set():
                try:
                    s = (await self.http.get(f"/issues/{issue}")).json()
                    polls["n"] += 1
                    for c in s["categories"]:
                        if c["available_units"] + c["accepted_units"] != c["quota_units"] or c["accepted_units"] > c["quota_units"] or c["available_units"] < 0:
                            polls["violations"].append(("category", c))
                    for x in s["series"]:
                        if x["available_units"] + x["accepted_units"] != x["cap_units"] or x["accepted_units"] > x["cap_units"]:
                            polls["violations"].append(("series", x))
                    if not s["reconciliation"]["ok"]:
                        polls["violations"].append(("lines", s["reconciliation"]))
                except Exception as e:  # noqa: BLE001
                    polls["violations"].append(("poll_error", repr(e)))
                await asyncio.sleep(a.poll_interval)

        async def do_close():
            close_info["sent"] = time.monotonic()
            r = await self.admin_post(f"/issues/{issue}/close", {})
            close_info["returned"] = time.monotonic()
            close_info["status"] = r.status_code
            close_info["last_seq_at_close"] = r.json().get("last_sequence_no")

        slots = asyncio.Semaphore(a.concurrency)

        async def one(req):
            nonlocal done
            body = {"lines": req["lines"], **req.get("extra", {})}
            async with slots:  # latency is measured from when the request is really sent
                start = time.monotonic()
                try:
                    r = await self.http.post(f"/issues/{issue}/applications", json=body,
                                             headers=self.auth(req["code"], req["key"]))
                    status, data = r.status_code, r.json()
                    replay = r.headers.get("idempotent-replay") == "true"
                except NET_ERRORS as e:
                    status, data, replay = 0, {"reason": f"transport:{type(e).__name__}"}, False
                end = time.monotonic()
            results.append({**req, "status": status, "data": data, "replay": replay, "start": start, "end": end})
            done += 1
            if done == close_at and not close_started.is_set():
                close_started.set()
                asyncio.create_task(do_close())

        poll_task = asyncio.create_task(poller())
        t0 = time.monotonic()
        await asyncio.gather(*(one(r) for r in reqs))
        while "returned" not in close_info:
            if not close_started.is_set():
                close_started.set()
                asyncio.create_task(do_close())
            await asyncio.sleep(0.05)
        elapsed = time.monotonic() - t0
        stop_poll.set()
        await poll_task
        print(f"burst finished in {elapsed:.1f}s ({n / elapsed:.0f} req/s)", flush=True)
        await self.analyse(results, close_info, polls, elapsed)

    # --------------------------------------------------------------- analyse
    async def analyse(self, results, close_info, polls, elapsed):
        issue = self.issue
        final = (await self.http.get(f"/issues/{issue}")).json()
        metrics_text = (await self.http.get("/metrics")).text

        outcome = Counter()
        for r in results:
            if r["status"] == 201:
                outcome["201 accepted"] += 1
            elif r["status"] == 200 and r["replay"]:
                outcome["200 idempotent_replay"] += 1
            else:
                outcome[f"{r['status']} {r['data'].get('reason', '?')}"] += 1
        lat = [(r["end"] - r["start"]) * 1000 for r in results]

        accepted = {}  # app_id -> result (from 201s and replays)
        for r in results:  # replays first, then originals overwrite them (we want the 201's timing)
            if r["status"] == 200 and "application_id" in r["data"]:
                accepted[r["data"]["application_id"]] = r
        for r in results:
            if r["status"] == 201:
                accepted[r["data"]["application_id"]] = r
        cat = {c["code"]: c for c in final["categories"]}
        ser = {s["code"]: s for s in final["series"]}
        iv = cat["IV"]

        # 1. no over-allotment + leftover rule (all-or-nothing)
        over = [c for c in final["categories"] if c["accepted_units"] > c["quota_units"]] + \
               [s for s in final["series"] if s["accepted_units"] > s["cap_units"]]
        exhausted_sizes = [sum(l["units"] for l in r["lines"]) for r in results
                           if r["status"] == 409 and r["data"].get("reason") == "category_exhausted"]
        leftover_ok = True
        detail = f"IV accepted {iv['accepted_units']}/{iv['quota_units']}"
        if exhausted_sizes:
            leftover_ok = iv["available_units"] < min(exhausted_sizes)
            detail += f", left over {iv['available_units']} < smallest category_exhausted request {min(exhausted_sizes)}"
        self.check("1. no over-allotment (and no stranded units)", not over and leftover_ok, detail)

        # 2. zero 5xx / transport errors
        bad = [r for r in results if r["status"] >= 500 or r["status"] == 0]
        self.check("2. zero 5xx and zero timeouts", not bad and close_info.get("status") == 200,
                   f"{len(bad)} bad of {len(results)}; close -> {close_info.get('status')}")

        # 3. reconciliation during and after
        units_seen = defaultdict(int)
        for r in accepted.values():
            units_seen[r["data"]["category"]] += r["data"]["total_units"]
        recon_ok = (not polls["violations"] and final["reconciliation"]["ok"]
                    and units_seen["IV"] == iv["accepted_units"])
        self.check("3. reconciliation holds during and after", recon_ok,
                   f"{polls['n']} polls, {len(polls['violations'])} violations; "
                   f"units in accepted responses {units_seen['IV']} vs counter {iv['accepted_units']}")

        # 4. idempotency
        per_key = defaultdict(set)
        for r in results:
            if "application_id" in r["data"]:
                per_key[(r["code"], r["key"])].add(r["data"]["application_id"])
        storm_ids = {r["data"].get("application_id") for r in results if r["kind"] == "storm" and r["status"] in (200, 201)}
        storm_ok = len(storm_ids) == 1
        storm_reasons = Counter(r["data"].get("reason", r["status"]) for r in results if r["kind"] == "storm")
        multi = [k for k, v in per_key.items() if len(v) > 1]
        conflict_ok = True
        conflict_detail = "no accepted key to probe"
        probes = [r for r in accepted.values() if r["kind"] == "normal"][:5]
        if probes:
            # same key, different lines (after the issue closed, the key check still answers first)
            replies = await asyncio.gather(*[
                self.http.post(f"/issues/{issue}/applications", headers=self.auth(p["code"], p["key"]),
                               json={"lines": [{"series": "S3", "units": 11}]}) for p in probes])
            reasons = [x.json().get("reason") for x in replies]
            conflict_ok = all(x.status_code == 409 and rs == "idempotency_conflict" for x, rs in zip(replies, reasons))
            conflict_detail = f"same key + different body -> {Counter(reasons)}"
        self.check("4. idempotent retries move nothing", storm_ok and not multi and conflict_ok,
                   f"50x same key -> {len(storm_ids)} application(s) {dict(storm_reasons)}; keys with >1 application: {len(multi)}; {conflict_detail}")

        # 5. PAN limit across client codes
        pan_amount = defaultdict(int)
        for r in accepted.values():
            pan_amount[self.pan_of[r["code"]]] += r["data"]["amount_paise"]
        shared_pans = {pan for pan, _ in self.shared}
        worst = max((pan_amount[p] for p in shared_pans), default=0)
        self.check("5b. PAN limit holds during the burst",
                   all(v <= PAN_LIMIT_PAISE for v in pan_amount.values()),
                   f"highest shared-PAN total Rs {worst / 100:,.0f} (limit Rs {PAN_LIMIT_PAISE / 100:,.0f})")

        # 6. identity from token
        spoof = [r for r in results if r["kind"] == "spoof"]
        spoof_ok = all(r["status"] not in (200, 201) or (r["data"]["client_code"] == r["code"] and r["data"]["category"] == "IV")
                       for r in spoof)
        self.check("6. identity comes from the token (body spoof ignored)", spoof_ok,
                   f"spoof request -> {[(r['status'], r['data'].get('client_code', r['data'].get('reason'))) for r in spoof]}")

        # 8. close is a hard line
        late = [r for r in results if r["start"] > close_info["returned"] and r["status"] == 201]
        seq_after = final["last_sequence_no"] != close_info.get("last_seq_at_close")
        self.check("8. close is a hard line", not late and not seq_after and final["status"] == "closed",
                   f"accepted after close response: {len(late)}; last seq at close {close_info.get('last_seq_at_close')}, "
                   f"final {final['last_sequence_no']}")

        # 9. sequence numbers unique (and consistent with response timing)
        seqs = [r["data"]["sequence_no"] for r in accepted.values()]
        ordered = sorted(accepted.values(), key=lambda r: r["data"]["sequence_no"])
        inversions = sum(1 for x, y in zip(ordered, ordered[1:]) if y["end"] < x["start"])
        self.check("9. sequence numbers unique and in commit order", len(seqs) == len(set(seqs)) and inversions == 0,
                   f"{len(seqs)} accepted, {len(seqs) - len(set(seqs))} duplicates, "
                   f"{inversions} cases of a higher number finishing before a lower one started")

        # 10. multi-series: whole or nothing, caps respected
        partial = [r for r in accepted.values()
                   if sorted((l["series"], l["units"]) for l in r["data"]["lines"]) != sorted((l["series"], l["units"]) for l in r["lines"])]
        s1_sold = ser["S1"]["available_units"] < 10
        self.check("10. multi-series never half-applies, caps hold", not partial and not over,
                   f"{len(partial)} partial; S1 {ser['S1']['accepted_units']}/{ser['S1']['cap_units']}"
                   f"{' (sold out mid-burst)' if s1_sold else ''}")

        # metrics reconcile with the API and with what we saw
        def metric(name, **labels):
            want = ",".join(f'{k}="{v}"' for k, v in labels.items())
            for line in metrics_text.splitlines():
                if line.startswith(name + "{") and all(f'{k}="{v}"' in line for k, v in labels.items()):
                    return float(line.rsplit(" ", 1)[1])
            return 0.0

        m_acc = metric("ncd_applications_accepted_total", issue=issue, category="IV")
        m_avail = metric("ncd_units_available", issue=issue, category="IV")
        seen_reasons = Counter(r["data"].get("reason") for r in results if r["status"] == 409)
        seen_reasons["idempotent_replay"] = sum(1 for r in results if r["replay"])
        m_reasons = {k: metric("ncd_applications_declined_total", issue=issue, reason=k) for k in seen_reasons}
        metrics_ok = (m_acc == len(accepted) and m_avail == iv["available_units"]
                      and all(m_reasons[k] == v for k, v in seen_reasons.items()))
        self.check("M. metrics match the API and this tool", metrics_ok,
                   f"accepted_total {m_acc:.0f} vs {len(accepted)} seen; available gauge {m_avail:.0f} vs {iv['available_units']}; "
                   f"declines {dict(seen_reasons)} vs metrics {{{', '.join(f'{k}: {v:.0f}' for k, v in m_reasons.items())}}}")

        # ---------------------------------------------------------- report
        print("\n=== Outcomes ===")
        for k, v in sorted(outcome.items(), key=lambda kv: -kv[1]):
            print(f"  {k:32s} {v}")
        firsts = [r for r in results if r["status"] == 201]
        if firsts:
            span = max(r["end"] for r in firsts) - min(r["start"] for r in firsts)
            print(f"\n=== Hot row ===\n  {len(firsts)} applications accepted in {span:.2f}s "
                  f"(~{len(firsts) / max(span, 1e-9):.0f} accepts/s on the Category IV row)")
        print(f"\n=== Latency (application requests) ===\n  p50 {pct(lat, 50):.0f} ms   p99 {pct(lat, 99):.0f} ms   "
              f"max {max(lat):.0f} ms   mean {statistics.mean(lat):.0f} ms")
        print("\n=== Final reconciliation ===")
        for c in final["categories"]:
            print(f"  category {c['code']:3s} quota {c['quota_units']:6d}  accepted {c['accepted_units']:6d}  "
                  f"available {c['available_units']:6d}  lines {final['reconciliation']['category_line_units'][c['code']]:6d}  "
                  f"{'OK' if c['accepted_units'] + c['available_units'] == c['quota_units'] else 'BROKEN'}")
        for s in final["series"]:
            print(f"  series   {s['code']:3s} cap   {s['cap_units']:6d}  accepted {s['accepted_units']:6d}  "
                  f"available {s['available_units']:6d}  lines {final['reconciliation']['series_line_units'][s['code']]:6d}")
        print("\n=== Correctness bar ===")
        for name, ok, detail in self.checks:
            print(f"  [{'PASS' if ok else 'FAIL'}] {name}\n         {detail}")
        report = {"issue": issue, "outcomes": dict(outcome), "p50_ms": pct(lat, 50), "p99_ms": pct(lat, 99),
                  "requests": len(results), "elapsed_s": elapsed, "final": final,
                  "checks": [{"name": n, "ok": o, "detail": d} for n, o, d in self.checks]}
        with open(f"burst-report-{self.tag}.json", "w") as f:
            json.dump(report, f, indent=2)
        print(f"\nfull report: burst-report-{self.tag}.json")
        self.failed = not all(ok for _, ok, _ in self.checks)

    async def main(self):
        try:
            await self.wait_ready()
            await self.seed()
            await self.withdraw_drill()
            await self.pan_drill()
            await self.run_burst()
        finally:
            await self.http.aclose()
        return 1 if self.failed else 0


def parse():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("base_url")
    p.add_argument("--admin-key", default=os.environ.get("ADMIN_KEY", ""))
    p.add_argument("--clients", type=int, default=20000, help="investors in the stampede")
    p.add_argument("--shared-pans", type=int, default=40, help="PANs with two client codes each")
    p.add_argument("--quota", type=int, default=20000, help="Category IV quota in units")
    p.add_argument("--s1-cap", type=int, default=4000, help="S1 cap (small, so it sells out mid-burst)")
    p.add_argument("--retry-pct", type=float, default=10, help="percent of clients that send duplicates")
    p.add_argument("--close-at", type=float, default=0.7, help="close after this fraction of requests finish")
    p.add_argument("--concurrency", type=int, default=500, help="max open connections")
    p.add_argument("--seed-concurrency", type=int, default=100)
    p.add_argument("--timeout", type=float, default=120)
    p.add_argument("--poll-interval", type=float, default=0.25)
    a = p.parse_args()
    if not a.admin_key:
        p.error("admin key needed: --admin-key or ADMIN_KEY env var")
    return a


if __name__ == "__main__":
    sys.exit(asyncio.run(Burst(parse()).main()))
