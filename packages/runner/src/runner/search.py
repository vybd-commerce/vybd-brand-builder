"""Web search providers and per-query cache for research phases.

`FakeSearch` stays the default for tests and CI (`SEARCH_PROVIDER=fake`).
`TavilySearch` calls Tavily's REST API over plain httpx (`SEARCH_PROVIDER=tavily`).
`CachedSearch` caches normalized queries in a dict (persisted in run checkpoints) and
optionally on disk with a TTL.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import random
import time
from collections.abc import Callable
from typing import Any, Protocol
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel

RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}
TAVILY_DEFAULT_BASE_URL = "https://api.tavily.com"
TAVILY_DEPTH_COSTS_USD = {
    "basic": 0.008,
    "advanced": 0.016,
}


class SearchError(RuntimeError):
    """Raised when a search provider is misconfigured or fails."""


class SearchResult(BaseModel):
    title: str
    url: str
    snippet: str


class Search(Protocol):
    name: str

    def query(self, q: str) -> list[SearchResult]: ...


def is_valid_http_url(url: str) -> bool:
    """Return True if url is a well-formed http:// or https:// URL."""
    if not isinstance(url, str):
        return False
    parsed = urlparse(url.strip())
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def normalize_query(q: str) -> str:
    """Canonical form used for per-query cache keys."""
    return " ".join(q.strip().lower().split())


def query_cost_usd(search: Search) -> float:
    """Per-query cost estimate for a Search provider (0.0 if unspecified)."""
    return max(0.0, float(getattr(search, "cost_per_query_usd", 0.0)))


class FakeSearch:
    """Deterministic, clearly-labelled fake results (no network)."""

    name = "fake"
    cost_per_query_usd: float = 0.0

    def query(self, q: str) -> list[SearchResult]:
        h = hashlib.sha256(q.encode()).hexdigest()[:6]
        return [
            SearchResult(
                title=f"[fake result {i + 1}] {q}",
                url=f"https://example.com/fake-search/{h}/{i + 1}",
                snippet=f"Placeholder snippet {i + 1} for '{q}'. No real search was run.",
            )
            for i in range(3)
        ]


class TavilySearch:
    """Tavily Search REST adapter over plain httpx (no vendor SDK)."""

    name = "tavily"

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = TAVILY_DEFAULT_BASE_URL,
        search_depth: str = "basic",
        max_results: int = 5,
        cost_per_query_usd: float | None = None,
        timeout: float = 30.0,
        max_retries: int = 3,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        if not api_key or not api_key.strip():
            raise SearchError("Tavily API key is empty (set SEARCH_API_KEY or TAVILY_API_KEY)")
        if search_depth not in TAVILY_DEPTH_COSTS_USD:
            raise SearchError(
                f"Invalid TAVILY_SEARCH_DEPTH={search_depth!r}; expected 'basic' or 'advanced'"
            )
        self.api_key = api_key.strip()
        self.base_url = base_url.rstrip("/")
        self.search_depth = search_depth
        self.max_results = max(1, int(max_results))
        self.cost_per_query_usd = (
            float(cost_per_query_usd)
            if cost_per_query_usd is not None
            else TAVILY_DEPTH_COSTS_USD[search_depth]
        )
        self.max_retries = max(0, int(max_retries))
        self.client = client or httpx.Client(timeout=timeout)
        self.sleep = sleep
        self.headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    def _post_search(self, payload: dict[str, Any]) -> dict[str, Any]:
        last = ""
        url = f"{self.base_url}/search"
        for attempt in range(self.max_retries + 1):
            if attempt:
                self.sleep(min(30.0, 2.0**attempt) + random.random())
            try:
                resp = self.client.post(url, json=payload, headers=self.headers)
            except httpx.TransportError as e:
                last = f"transport error: {e}"
                continue
            if resp.status_code in RETRY_STATUS:
                last = f"HTTP {resp.status_code}: {resp.text[:300]}"
                retry_after = resp.headers.get("retry-after")
                if retry_after and retry_after.isdigit() and attempt < self.max_retries:
                    self.sleep(min(60.0, float(retry_after)))
                continue
            if resp.status_code >= 400:
                raise SearchError(f"Tavily HTTP {resp.status_code}: {resp.text[:500]}")
            try:
                data = resp.json()
            except ValueError as e:
                raise SearchError(f"Tavily returned invalid JSON: {resp.text[:300]}") from e
            if not isinstance(data, dict):
                raise SearchError(f"Tavily returned unexpected payload: {str(data)[:300]}")
            return data
        raise SearchError(
            f"Tavily search failed after {self.max_retries + 1} attempts; last: {last}"
        )

    def query(self, q: str) -> list[SearchResult]:
        q_clean = q.strip()
        if not q_clean:
            return []
        payload = {
            "query": q_clean,
            "search_depth": self.search_depth,
            "max_results": self.max_results,
            "include_answer": False,
            "include_raw_content": False,
        }
        data = self._post_search(payload)
        seen: set[str] = set()
        results: list[SearchResult] = []
        for item in data.get("results") or []:
            if not isinstance(item, dict):
                continue
            raw_url = str(item.get("url") or "").strip()
            if not is_valid_http_url(raw_url) or raw_url in seen:
                continue
            seen.add(raw_url)
            title = str(item.get("title") or raw_url).strip()[:300]
            snippet = str(item.get("content") or item.get("snippet") or "").strip()[:1000]
            results.append(SearchResult(title=title, url=raw_url, snippet=snippet))
        return results


class CachedSearch:
    """Per-query cache wrapping any Search provider.

    Stores results in `store` (keyed by `<provider>:<normalized_query>`, JSON-serializable so it
    can live directly inside `runs.checkpoint["search_cache"]`) and optionally mirrors them to a
    TTL disk cache when `cache_dir` is provided.
    """

    def __init__(
        self,
        inner: Search,
        *,
        store: dict[str, list[dict[str, Any]]] | None = None,
        cache_dir: pathlib.Path | str | None = None,
        ttl_seconds: float = 86400.0,
        clock: Callable[[], float] = time.time,
    ):
        self.inner = inner
        self.name = inner.name
        self.cost_per_query_usd = query_cost_usd(inner)
        self.store: dict[str, list[dict[str, Any]]] = store if store is not None else {}
        self.cache_dir = pathlib.Path(cache_dir) if cache_dir else None
        self.ttl_seconds = float(ttl_seconds)
        self._clock = clock
        self.hits = 0
        self.misses = 0
        self.last_cached = False

    def _key(self, q: str) -> str:
        return f"{self.name}:{normalize_query(q)}"

    def _disk_path(self, key: str) -> pathlib.Path | None:
        if self.cache_dir is None:
            return None
        digest = hashlib.sha256(key.encode()).hexdigest()
        return self.cache_dir / f"{digest}.json"

    def _read_disk(self, key: str) -> list[dict[str, Any]] | None:
        path = self._disk_path(key)
        if path is None or not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None
        ts = float(payload.get("ts", 0.0))
        if self.ttl_seconds > 0 and (self._clock() - ts) > self.ttl_seconds:
            return None
        items = payload.get("results")
        return items if isinstance(items, list) else None

    def _write_disk(self, key: str, q: str, items: list[dict[str, Any]]) -> None:
        path = self._disk_path(key)
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "ts": self._clock(),
                "provider": self.name,
                "query": q,
                "results": items,
            }
            path.write_text(json.dumps(payload), encoding="utf-8")
        except OSError:
            pass

    def peek(self, q: str) -> list[SearchResult] | None:
        """Return cached results if present (memory or unexpired disk), else None."""
        key = self._key(q)
        if key in self.store:
            return [SearchResult.model_validate(r) for r in self.store[key]]
        disk_items = self._read_disk(key)
        if disk_items is not None:
            self.store[key] = disk_items
            return [SearchResult.model_validate(r) for r in disk_items]
        return None

    def query(self, q: str) -> list[SearchResult]:
        cached = self.peek(q)
        if cached is not None:
            self.hits += 1
            self.last_cached = True
            return cached
        results = self.inner.query(q)
        dumped = [r.model_dump() for r in results]
        key = self._key(q)
        self.store[key] = dumped
        self._write_disk(key, q, dumped)
        self.misses += 1
        self.last_cached = False
        return results


def get_search() -> Search:
    provider = os.environ.get("SEARCH_PROVIDER", "fake").strip().lower()
    if provider == "fake":
        return FakeSearch()
    if provider == "tavily":
        api_key = (
            os.environ.get("SEARCH_API_KEY")
            or os.environ.get("TAVILY_API_KEY")
            or os.environ.get("TAVILY_KEY")
            or ""
        )
        cost_env = os.environ.get("SEARCH_COST_PER_QUERY_USD", "").strip()
        return TavilySearch(
            api_key=api_key,
            base_url=os.environ.get("TAVILY_BASE_URL", TAVILY_DEFAULT_BASE_URL),
            search_depth=os.environ.get("TAVILY_SEARCH_DEPTH", "basic").strip().lower(),
            max_results=int(os.environ.get("SEARCH_MAX_RESULTS", "5")),
            cost_per_query_usd=float(cost_env) if cost_env else None,
        )
    raise ValueError(f"Unknown SEARCH_PROVIDER={provider!r}. Valid: 'fake', 'tavily'.")
