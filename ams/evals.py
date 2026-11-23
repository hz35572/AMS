"""Replay labeled retrieval queries against an AMS trial tenant."""

import argparse
import asyncio
import json
import math
import os
import time
from pathlib import Path
from statistics import fmean

import httpx

from .contracts import Identifier, Input, Search
from .sdk import MemoryClient


class Case(Input):
    name: Identifier
    request: Search
    expected_ids: list[Identifier]
    forbidden_ids: list[Identifier] = []
    expected_status: int = 200


async def replay(client, cases):
    latencies, recall, precision, failures = [], [], [], []
    for case in cases:
        started = time.perf_counter()
        try:
            result = await client.request("POST", "/memories/search", body=case.request.model_dump(mode="json"))
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != case.expected_status:
                failures.append({"name": case.name, "status": exc.response.status_code})
            continue
        except (httpx.RequestError, TimeoutError):
            failures.append({"name": case.name, "status": "unavailable"})
            continue
        latencies.append((time.perf_counter() - started) * 1000)
        found = {item["memory_id"] for item in result["items"]}
        expected, forbidden = set(case.expected_ids), set(case.forbidden_ids)
        if case.expected_status != 200 or not expected <= found or (found & forbidden):
            failures.append({"name": case.name, "missing_ids": sorted(expected - found),
                             "forbidden_ids": sorted(found & forbidden), "status": 200})
        if case.expected_status == 200:
            recall.append(len(found & expected) / len(expected) if expected else float(not found))
            precision.append(len(found & expected) / len(found) if found else float(not expected))
    latencies.sort()
    return {
        "cases": len(cases), "failed_cases": failures,
        "recall_at_requested_limit": fmean(recall) if recall else None,
        "precision_at_requested_limit": fmean(precision) if precision else None,
        "search_latency_p95_ms": round(latencies[math.ceil(len(latencies) * 0.95) - 1], 2) if latencies else None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", type=Path, help="JSON array of labeled queries")
    parser.add_argument("--base-url", default="http://127.0.0.1:8080/v1")
    args = parser.parse_args()
    cases = [Case.model_validate(item) for item in json.loads(args.cases.read_text(encoding="utf-8"))]
    if not cases:
        parser.error("The replay set cannot be empty")
    token = os.environ.get("AMS_EVAL_TOKEN")
    if not token:
        parser.error("Set AMS_EVAL_TOKEN to an authorized bearer token")

    async def run():
        async with httpx.AsyncClient() as http:
            return await replay(MemoryClient(args.base_url, token, http, timeout=3), cases)

    report = asyncio.run(run())
    print(json.dumps(report, indent=2))
    raise SystemExit(bool(report["failed_cases"]))
