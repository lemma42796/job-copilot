"""Run with .venv/bin/python loadtest/quota.py against a disposable Redis only."""
import asyncio
import math
import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from contextlib import AsyncExitStack
from uuid import uuid4

from jobcopilot_api.llm import quota
from jobcopilot_api.settings import settings

URL = "redis://127.0.0.1:16389/0"
CONTAINER = "jc-quota-lab-1227"


class Measured(quota.Quota):
    def __init__(self):
        super().__init__()
        self.costs = []
        self.disconnect = None
        self.failures = 0

    async def run(self, *args):
        start = time.monotonic()
        if self.disconnect and 2 <= start - self.disconnect < 6 and args[2] == "reserve":
            self.failures += 1
            raise quota.RedisError("simulated partition")
        try:
            result = await super().run(*args)
        except (quota.RedisError, OSError):
            if args[2] == "reserve":
                self.failures += 1
            raise
        self.costs.append((time.monotonic() - start) * 1000)
        return result


async def simulate(account, mode, start, seconds, index):
    settings.llm_redis_url = URL
    settings.llm_quota_account = account
    settings.llm_rpm = 600
    settings.llm_tpm = 60000 if mode == "tokens" else 5000000
    settings.llm_warmup_seconds = 30 if mode == "warm" else 0
    q = Measured()
    if mode == "partial" and index < 2:
        q.disconnect = start
    rows = []
    try:
        await q.redis.ping()
        await asyncio.sleep(max(0, start - time.monotonic()))
        while time.monotonic() < start + seconds:
            async with AsyncExitStack() as stack:
                async with asyncio.timeout(10):
                    ticket = await q.acquire("mock", 100, stack, None)
                now = time.monotonic() - start
                # Only shared approvals are valid. Count any grant during an
                # injected partition independently of Redis timestamp sampling.
                try:
                    stamp = int(await q.redis.hget(ticket.key, "last"))
                except (quota.RedisError, OSError, TypeError):
                    if mode != "fault":
                        raise
                    stamp = None
                rows.append((now, stamp))
                ticket.actual = 250  # simulated 100 input + 150 output
                await ticket.settle()
            if mode == "idle":
                await asyncio.sleep(0.15)
        return rows, q.costs, q.failures
    finally:
        await q.redis.aclose()


def worker(*args):
    return asyncio.run(simulate(*args))


def stage(n, mode, seconds):
    account = uuid4().hex
    with ProcessPoolExecutor(n) as pool:
        start = time.monotonic() + 1.5
        jobs = [pool.submit(worker, account, mode, start, seconds, i) for i in range(n)]
        if mode == "fault":
            time.sleep(max(0, start + 2 - time.monotonic()))
            subprocess.run(["docker", "stop", CONTAINER], check=True)
            try:
                stopped = time.monotonic() - start
                time.sleep(4)
                outage = stopped, time.monotonic() - start
            finally:
                subprocess.run(["docker", "start", CONTAINER], check=True)
        results = [job.result() for job in jobs]
    rows = sorted(row for group, _, _ in results for row in group if row[0] < seconds)
    costs = sorted(cost for _, group, _ in results for cost in group)
    stamps = sorted(stamp for _, stamp in rows if stamp)
    gap = min(b-a for a, b in zip(stamps, stamps[1:]))
    rate = (len(stamps)-1)*1000/(stamps[-1]-stamps[0])
    passed = gap >= 100
    if mode == "warm":
        steady = [stamp for t, stamp in rows if t >= 30.5]
        rate = (len(steady)-1)*1000/(steady[-1]-steady[0])
        print("first grant seconds", rows[0][0], "steady grants", len(steady))
        passed &= rows[0][0] >= math.sqrt(2*30*100/(5000000/60)) and rate >= 9.5
    elif mode in ("fault", "partial"):
        affected = results if mode == "fault" else results[:2]
        failures = [errors for _, _, errors in affected]
        # For a real stop, exclude time spent shutting the container down.
        blocked_from, blocked_until = outage if mode == "fault" else (2, 6)
        recovered = sum(any(blocked_until <= t < seconds for t, _ in group)
                        for group, _, _ in affected)
        leaked = sum(blocked_from <= t < blocked_until
                     for group, _, _ in affected for t, _ in group)
        print("failed reservations", failures, "unexpected grants", leaked, "recovered", recovered)
        passed &= all(failures) and leaked == 0 and recovered == len(affected)
        if mode == "partial":
            print("partition requests/s", sum(2.5 <= t < 5.5 for t, _ in rows)/3)
            passed &= rate >= 9.5
    elif mode == "tokens":
        passed &= 3.8 <= rate <= 4.1
    elif mode == "idle":
        passed &= costs[math.ceil(len(costs)*0.95)-1] <= 10
    else:
        passed &= rate >= 9.5
    print(mode, n, "requests", len(rows), "min gap ms", gap,
          "shared req/s incl downtime", round(rate, 3), "Lua P95 ms",
          round(costs[math.ceil(len(costs)*0.95)-1], 3), "pass", passed, flush=True)
    return passed


if __name__ == "__main__":
    stages = [(1, "idle", 8), (1, "warm", 37), (2, "rpm", 6), (4, "rpm", 6),
              (4, "tokens", 8), (4, "fault", 12), (4, "partial", 11)]
    if len(sys.argv) > 1:
        stages = [s for s in stages if s[1] in sys.argv[1:]]
        if not stages:
            raise SystemExit("unknown stage")
    raise SystemExit(int(not all([stage(*args) for args in stages])))
