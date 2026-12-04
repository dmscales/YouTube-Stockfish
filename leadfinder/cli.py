"""Find YouTube creators in a niche and collect their publicly listed contact emails.

Example:
  python -m leadfinder "home workout" "calisthenics" --min-subs 5000 --max-subs 250000 \
      --active-days 60 --max-channels 100 --out leads/fitness.csv
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import os
import sys
from pathlib import Path

from .extract import classify_links, domain_of, find_emails, find_urls, rank_emails
from .website import SiteCrawler
from .youtube import QuotaExceeded, YouTube, YouTubeError

COLUMNS = [
    "channel_id", "channel_title", "channel_url", "handle", "subscribers", "total_views", "video_count",
    "country", "last_upload", "niche_query", "best_email", "all_emails", "email_source", "websites",
    "socials", "description_snippet", "found_at",
]


def _load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip("'\""))


def _existing_ids(out: Path) -> set[str]:
    if not out.exists():
        return set()
    with out.open(newline="", encoding="utf-8") as f:
        return {row["channel_id"] for row in csv.DictReader(f) if row.get("channel_id")}


def _load_suppression(path: str | None) -> set[str]:
    """Emails or whole domains (e.g. '@bigagency.com') you must never contact."""
    if not path:
        return set()
    return {l.strip().lower() for l in Path(path).read_text().splitlines() if l.strip() and not l.startswith("#")}


def _suppressed(email: str, suppress: set[str]) -> bool:
    return email in suppress or ("@" + email.rsplit("@", 1)[-1]) in suppress


def _int(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def passes_filters(ch: dict, args) -> bool:
    stats = ch.get("statistics", {})
    subs = None if stats.get("hiddenSubscriberCount") else _int(stats.get("subscriberCount"))
    if args.min_subs is not None and (subs is None or subs < args.min_subs):
        return False
    if args.max_subs is not None and (subs is None or subs > args.max_subs):
        return False
    vids = _int(stats.get("videoCount")) or 0
    if vids < args.min_videos:
        return False
    if args.country:
        country = ch.get("snippet", {}).get("country") or ch.get("brandingSettings", {}).get("channel", {}).get("country")
        if (country or "").upper() not in args.country:
            return False
    return True


def enrich(ch: dict, yt: YouTube, crawler: SiteCrawler | None, args, suppress: set[str]) -> dict | None:
    """Build a lead row. Returns None if the channel fails the activity filter."""
    snippet = ch.get("snippet", {})
    stats = ch.get("statistics", {})
    description = snippet.get("description", "")
    uploads_id = ch.get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads", "")

    recent = yt.recent_uploads(uploads_id, n=args.video_descriptions or 1)
    last_upload = max((v.get("publishedAt", "") for v in recent), default="")
    if args.active_days and last_upload:
        cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=args.active_days)
        if dt.datetime.fromisoformat(last_upload.replace("Z", "+00:00")) < cutoff:
            return None
    elif args.active_days and not last_upload:
        return None

    emails, source = find_emails(description), "channel description"
    texts_for_links = [description]
    if args.video_descriptions:
        video_texts = [v.get("description", "") for v in recent[: args.video_descriptions]]
        texts_for_links += video_texts
        if not emails:
            for v in recent[: args.video_descriptions]:
                emails = find_emails(v.get("description", ""))
                if emails:
                    source = f"video description: https://www.youtube.com/watch?v={v.get('resourceId', {}).get('videoId', '')}"
                    break

    urls: list[str] = []
    for t in texts_for_links:
        urls += find_urls(t)
    websites, socials = classify_links(urls)

    if not emails and crawler and websites:
        for site in websites[: args.max_sites]:
            emails, page = crawler.find_emails(site)
            if emails:
                source = f"website: {page}"
                break

    emails = [e for e in emails if not _suppressed(e, suppress)]
    emails = rank_emails(emails, [domain_of(w) for w in websites])
    if not emails:
        source = ""

    cid = ch["id"]
    handle = snippet.get("customUrl", "")
    return {
        "channel_id": cid,
        "channel_title": snippet.get("title", ""),
        "channel_url": f"https://www.youtube.com/channel/{cid}",
        "handle": handle,
        "subscribers": "" if stats.get("hiddenSubscriberCount") else stats.get("subscriberCount", ""),
        "total_views": stats.get("viewCount", ""),
        "video_count": stats.get("videoCount", ""),
        "country": snippet.get("country", ""),
        "last_upload": last_upload[:10],
        "niche_query": "",
        "best_email": emails[0] if emails else "",
        "all_emails": "; ".join(emails),
        "email_source": source,
        "websites": " ".join(websites[:5]),
        "socials": " ".join(f"{k}:{v}" for k, v in socials.items()),
        "description_snippet": " ".join(description.split())[:200],
        "found_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d"),
    }


class _Done(Exception):
    pass


def run(args, yt: YouTube, crawler: SiteCrawler | None, log=print, on_row=None, should_stop=None) -> int:
    """on_row(row) is called for each lead written; should_stop() ends the run early (results kept)."""
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    done = _existing_ids(out)
    suppress = _load_suppression(args.suppress)
    published_after = None
    if args.via == "videos" and args.active_days:
        published_after = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=args.active_days)).strftime("%Y-%m-%dT%H:%M:%SZ")

    new_file = not out.exists() or out.stat().st_size == 0
    written = with_email = 0
    with out.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        if new_file:
            writer.writeheader()
        try:
            for query in args.queries:
                log(f"\n== Searching: {query!r}")
                for batch in yt.search_channel_ids(query, via=args.via, region=args.region,
                                                   language=args.language, published_after=published_after,
                                                   max_pages=args.max_search_pages):
                    batch = [c for c in batch if c not in done]
                    if not batch:
                        continue
                    for ch in yt.channels(batch):
                        if should_stop and should_stop():
                            log("\nStopped by user.")
                            raise _Done
                        done.add(ch["id"])
                        if not passes_filters(ch, args):
                            continue
                        row = enrich(ch, yt, crawler, args, suppress)
                        if row is None:
                            continue
                        if args.require_email and not row["best_email"]:
                            continue
                        row["niche_query"] = query
                        writer.writerow(row)
                        f.flush()
                        written += 1
                        with_email += bool(row["best_email"])
                        if on_row:
                            on_row(row)
                        log(f"  + {row['channel_title'][:40]:40} subs={row['subscribers'] or '?':>9}  "
                            f"{row['best_email'] or '(no public email)'}")
                        if written >= args.max_channels:
                            raise _Done
        except _Done:
            pass
        except QuotaExceeded as e:
            log(f"\n! YouTube API quota exhausted ({e}). Results so far are saved; it resets at midnight Pacific.")

    log(f"\nDone. {written} new channels written to {out} ({with_email} with an email). "
        f"API quota used this run: ~{yt.units_used} units.")
    return written


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="leadfinder", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("queries", nargs="+", help="Niche search terms, e.g. 'real estate investing' 'dropshipping'")
    p.add_argument("--out", default="leads/leads.csv", help="CSV to append to. Channels already in it are skipped.")
    p.add_argument("--max-channels", type=int, default=50, help="Stop after this many new channels (default 50)")
    p.add_argument("--min-subs", type=int, help="Minimum subscribers")
    p.add_argument("--max-subs", type=int, help="Maximum subscribers")
    p.add_argument("--min-videos", type=int, default=3, help="Minimum uploaded videos (default 3)")
    p.add_argument("--active-days", type=int, default=90, help="Must have uploaded within N days (0 = no limit; default 90)")
    p.add_argument("--country", type=lambda s: {c.strip().upper() for c in s.split(",")},
                   help="Comma-separated channel countries to keep, e.g. US,CA,GB")
    p.add_argument("--region", help="Bias search to a region code, e.g. US")
    p.add_argument("--language", help="Bias search to a language, e.g. en")
    p.add_argument("--via", choices=["videos", "channels"], default="videos",
                   help="Search recent videos (finds active, smaller creators; default) or channels directly")
    p.add_argument("--max-search-pages", type=int, default=4,
                   help="Search pages per query, 50 results and 100 quota units each (default 4)")
    p.add_argument("--video-descriptions", type=int, default=5,
                   help="Recent video descriptions to scan for emails/links (default 5, 0 = off)")
    p.add_argument("--no-website", action="store_true", help="Don't visit creators' linked websites")
    p.add_argument("--max-sites", type=int, default=2, help="Linked sites to check per channel (default 2)")
    p.add_argument("--require-email", action="store_true", help="Only write channels where an email was found")
    p.add_argument("--suppress", help="File of emails or @domains to never output (unsubscribes, opt-outs)")
    p.add_argument("--api-key", help="YouTube Data API key (or set YOUTUBE_API_KEY)")
    return p


def main(argv: list[str] | None = None) -> int:
    _load_env_file(Path(".env.local"))
    _load_env_file(Path(".env"))
    args = build_parser().parse_args(argv)
    key = args.api_key or os.environ.get("YOUTUBE_API_KEY", "")
    if not key:
        print("Set YOUTUBE_API_KEY (in .env.local or your shell) or pass --api-key.", file=sys.stderr)
        return 2
    yt = YouTube(key)
    crawler = None if args.no_website else SiteCrawler()
    try:
        run(args, yt, crawler)
    except YouTubeError as e:
        print(f"YouTube API error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nStopped. Everything found so far is saved.", file=sys.stderr)
        return 130
    return 0
