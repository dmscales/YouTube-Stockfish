"""Minimal YouTube Data API v3 client (stdlib only).

Quota costs (default daily quota is 10,000 units per project):
  search.list         100 units per page (up to 50 results)
  channels.list         1 unit per call (up to 50 channels)
  playlistItems.list    1 unit per call
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Iterator

API_BASE = "https://www.googleapis.com/youtube/v3/"

SEARCH_COST = 100
LIST_COST = 1


class YouTubeError(RuntimeError):
    pass


class QuotaExceeded(YouTubeError):
    pass


def _default_fetch_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode("utf-8"))
        except Exception:
            body = {}
        err = body.get("error", {})
        reasons = {x.get("reason") for x in err.get("errors", [])}
        msg = err.get("message") or str(e)
        if reasons & {"quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded"}:
            raise QuotaExceeded(msg) from None
        raise YouTubeError(f"HTTP {e.code}: {msg}") from None


class YouTube:
    def __init__(self, api_key: str, fetch_json: Callable[[str], dict] | None = None):
        if not api_key:
            raise ValueError("A YouTube Data API key is required (set YOUTUBE_API_KEY).")
        self.api_key = api_key
        self.fetch_json = fetch_json or _default_fetch_json
        self.units_used = 0

    def _get(self, endpoint: str, params: dict, cost: int) -> dict:
        clean = {k: v for k, v in params.items() if v not in (None, "")}
        clean["key"] = self.api_key
        url = API_BASE + endpoint + "?" + urllib.parse.urlencode(clean)
        data = self.fetch_json(url)
        self.units_used += cost
        return data

    def search_channel_ids(
        self,
        query: str,
        via: str = "videos",
        region: str | None = None,
        language: str | None = None,
        published_after: str | None = None,
        max_pages: int = 5,
    ) -> Iterator[list[str]]:
        """Yield batches (one per search page) of new channel IDs for a query.

        via="channels" searches channels directly. via="videos" searches recent
        videos and takes their channels, which tends to surface smaller, active
        creators rather than only the biggest names.
        """
        seen: set[str] = set()
        page_token = None
        for _ in range(max_pages):
            params = {
                "part": "snippet",
                "q": query,
                "type": "channel" if via == "channels" else "video",
                "maxResults": 50,
                "regionCode": region,
                "relevanceLanguage": language,
                "pageToken": page_token,
            }
            if via != "channels":
                params["publishedAfter"] = published_after
            data = self._get("search", params, SEARCH_COST)
            batch = []
            for item in data.get("items", []):
                cid = item.get("snippet", {}).get("channelId") or item.get("id", {}).get("channelId")
                if cid and cid not in seen:
                    seen.add(cid)
                    batch.append(cid)
            if batch:
                yield batch
            page_token = data.get("nextPageToken")
            if not page_token:
                return

    def channels(self, ids: list[str]) -> list[dict]:
        out = []
        for i in range(0, len(ids), 50):
            chunk = ids[i : i + 50]
            data = self._get(
                "channels",
                {"part": "snippet,statistics,contentDetails,brandingSettings", "id": ",".join(chunk), "maxResults": 50},
                LIST_COST,
            )
            out.extend(data.get("items", []))
        return out

    def recent_uploads(self, uploads_playlist_id: str, n: int = 5) -> list[dict]:
        if not uploads_playlist_id:
            return []
        try:
            data = self._get(
                "playlistItems",
                {"part": "snippet", "playlistId": uploads_playlist_id, "maxResults": max(1, min(n, 50))},
                LIST_COST,
            )
        except QuotaExceeded:
            raise
        except YouTubeError:
            return []  # e.g. channel with no public uploads playlist
        return [it.get("snippet", {}) for it in data.get("items", [])]

    def videos(self, ids: list[str]) -> list[dict]:
        """Stats + duration for up to 50 videos per call (1 unit)."""
        out = []
        for i in range(0, len(ids), 50):
            data = self._get("videos", {"part": "snippet,statistics,contentDetails",
                                        "id": ",".join(ids[i : i + 50]), "maxResults": 50}, LIST_COST)
            out.extend(data.get("items", []))
        return out


def parse_duration(iso: str) -> int:
    """ISO 8601 'PT1H2M3S' -> seconds."""
    import re
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", iso or "")
    if not m:
        return 0
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + s
