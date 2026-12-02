"""Small authenticated client for the internal akl-feed service."""
from __future__ import annotations

import asyncio
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

import httpx

TIMEOUT_S = 8
_cache: dict[str, tuple[float, Any]] = {}


def enabled() -> bool:
    return bool((os.environ.get("AKL_FEED_URL") or "").strip()
                and (os.environ.get("AKL_FEED_TOKEN") or "").strip())


def _url(path: str) -> str:
    return (os.environ["AKL_FEED_URL"].strip().rstrip("/")
            + "/v1/" + path.lstrip("/"))


def _headers() -> dict[str, str]:
    return {"Authorization": "Bearer " + os.environ["AKL_FEED_TOKEN"].strip(),
            "Accept": "application/json"}


def _unwrap(body: dict) -> tuple[Any, float, bool]:
    return body.get("data"), float(body.get("age_s") or 0), bool(body.get("stale"))


def get_sync(path: str) -> tuple[Any, float, bool]:
    """Return (data, age_s, stale), reusing the last good response on failure."""
    key = path
    try:
        req = urllib.request.Request(_url(path), headers=_headers())
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as response:
            body = json.loads(response.read())
        data, age, stale = _unwrap(body)
        _cache[key] = (time.time(), (data, age, stale))
        return data, age, stale
    except Exception:
        hit = _cache.get(key)
        if hit:
            data, age, stale = hit[1]
            return data, age + max(0, time.time() - hit[0]), True
        raise


async def get(path: str) -> tuple[Any, float, bool]:
    key = path
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_S) as client:
            response = await client.get(_url(path), headers=_headers())
            response.raise_for_status()
            data, age, stale = _unwrap(response.json())
        _cache[key] = (time.time(), (data, age, stale))
        return data, age, stale
    except Exception:
        hit = _cache.get(key)
        if hit:
            data, age, stale = hit[1]
            return data, age + max(0, time.time() - hit[0]), True
        raise


async def get_many(paths: list[str]) -> dict[str, tuple[Any, float, bool]]:
    values = await asyncio.gather(*(get(path) for path in paths))
    return dict(zip(paths, values))


def clear_cache() -> None:
    _cache.clear()
