#!/usr/bin/env python3
"""Tiny async load tester for pybookapi.

Usage:
    python scripts/bench.py --requests 2000 --concurrency 100
"""

from __future__ import annotations

import argparse
import asyncio
import statistics
import time
from dataclasses import dataclass, field

import httpx


@dataclass
class Stats:
    latencies: list[float] = field(default_factory=list)
    errors: int = 0


async def worker(
    client: httpx.AsyncClient,
    base: str,
    query: str,
    stats: Stats,
    counter: list[int],
    total: int,
    lock: asyncio.Lock,
) -> None:
    while True:
        async with lock:
            if counter[0] >= total:
                return
            counter[0] += 1
        started = time.perf_counter()
        try:
            response = await client.get(f"{base}/api/v1/search", params={"q": query})
            if response.status_code >= 400:
                stats.errors += 1
        except httpx.HTTPError:
            stats.errors += 1
        else:
            stats.latencies.append((time.perf_counter() - started) * 1000)


def percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, round(fraction * (len(ordered) - 1)))
    return ordered[index]


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--q", default="frankenstein")
    parser.add_argument("--requests", type=int, default=1000)
    parser.add_argument("--concurrency", type=int, default=50)
    args = parser.parse_args()

    stats = Stats()
    counter = [0]
    lock = asyncio.Lock()
    limits = httpx.Limits(
        max_connections=args.concurrency, max_keepalive_connections=args.concurrency
    )
    started = time.perf_counter()
    async with httpx.AsyncClient(timeout=30, limits=limits) as client:
        await asyncio.gather(
            *(
                worker(client, args.url, args.q, stats, counter, args.requests, lock)
                for _ in range(args.concurrency)
            )
        )
    elapsed = time.perf_counter() - started
    latencies = stats.latencies
    print(f"requests       {args.requests} in {elapsed:.2f}s")
    print(f"throughput     {args.requests / elapsed:.1f} req/s")
    print(f"errors         {stats.errors}")
    print(f"latency p50    {percentile(latencies, 0.50):.1f} ms")
    print(f"latency p95    {percentile(latencies, 0.95):.1f} ms")
    print(f"latency p99    {percentile(latencies, 0.99):.1f} ms")
    if latencies:
        print(f"latency mean   {statistics.fmean(latencies):.1f} ms")


if __name__ == "__main__":
    asyncio.run(main())
