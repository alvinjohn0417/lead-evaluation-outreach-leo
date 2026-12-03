"""Web search for the research loop, via the Tavily API.

The rest of the project only calls web_search() and gets back plain dicts, so
switching to another provider (e.g. Serper) means rewriting this file only.
"""

from __future__ import annotations

import os

import httpx
from dotenv import load_dotenv

load_dotenv()

TAVILY_URL = "https://api.tavily.com/search"
MAX_RESULTS = 5
TIMEOUT_S = 10
SNIPPET_CHARS = 500  # keep each snippet short: it all goes into the prompt


def web_search(query: str) -> list[dict[str, str]]:
    """Search the web. Returns up to 5 [{title, url, snippet}].

    Raises on a missing key or a failed request; the agent loop turns
    exceptions into a tool error the model can see.
    """
    key = os.getenv("TAVILY_API_KEY")
    if not key:
        raise RuntimeError("TAVILY_API_KEY is not set in .env")

    resp = httpx.post(
        TAVILY_URL,
        headers={"Authorization": f"Bearer {key}"},
        json={
            "query": query,
            "max_results": MAX_RESULTS,
            # "basic" costs 1 credit per search; "advanced" costs 2.
            "search_depth": "basic",
        },
        timeout=TIMEOUT_S,
    )
    resp.raise_for_status()
    # Tavily calls the snippet "content". We rename it so callers don't
    # depend on Tavily's field names.
    return [
        {
            "title": r.get("title", ""),
            "url": r.get("url", ""),
            "snippet": (r.get("content") or "")[:SNIPPET_CHARS],
        }
        for r in resp.json().get("results", [])
    ]
