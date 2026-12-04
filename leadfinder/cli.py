"""Find YouTube creators that match a plain-English brief and collect their published contact emails.

Examples:
  python -m leadfinder --describe "Solo house flippers in the US who teach on YouTube, 2k-100k subs, sell coaching" --max-channels 100
  python -m leadfinder "home workout" "calisthenics" --min-subs 5000 --max-subs 250000 --out leads/fitness.csv
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import os
import re
import statistics
import sys
from pathlib import Path

from .extract import classify_links, detect_offers, domain_of, find_emails, find_urls, rank_emails
from .website import SiteCrawler
from .youtube import QuotaExceeded, YouTube, YouTubeError, parse_duration

COLUMNS = [
    "channel_id", "channel_title", "channel_url", "handle", "subscribers", "total_views", "video_count",
    "country", "last_upload", "niche_query", "best_email", "all_emails", "email_source", "websites",
    "socials", "description_snippet", "found_at",
    # matching + profile
    "fit_score", "fit_reason", "summary", "audience", "offers", "pitch_angle",
    "median_views", "engagement_rate", "uploads_per_week", "short_form_share", "views_per_sub",
    "channel_created", "latest_video", "youtube_about_url",
]
MAX_PLAN_ROUNDS = 6          # times the AI may invent new search terms when the first set runs dry
JUDGE_BATCH = 10             # channels per AI call


def _load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip("'\""))


def _read_csv(out: Path) -> tuple[list[str], list[dict]]:
    if not out.exists() or out.stat().st_size == 0:
        return [], []
    with out.open(newline="", encoding="utf-8") as f:
        r = csv.DictReader(f)
        return list(r.fieldnames or []), list(r)


def _prepare_output(out: Path) -> set[str]:
    """Upgrade an older list to the current columns and return channel IDs already in it."""
    header, rows = _read_csv(out)
    if header and header != COLUMNS:
        with out.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
    return {r["channel_id"] for r in rows if r.get("channel_id")}


def _load_suppression(path: str | None) -> set[str]:
    """Emails or whole domains (e.g. '@bigagency.com') you must never contact."""
    if not path or not Path(path).exists():
        return set()
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    return {l.strip().lower() for l in text.splitlines() if l.strip() and not l.startswith("#")}


def _suppressed(email: str, suppress: set[str]) -> bool:
    return email in suppress or ("@" + email.rsplit("@", 1)[-1]) in suppress


def _int(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _iso(ts: str) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


def passes_filters(ch: dict, args) -> bool:
    stats = ch.get("statistics", {})
    subs = None if stats.get("hiddenSubscriberCount") else _int(stats.get("subscriberCount"))
    if args.min_subs is not None and (subs is None or subs < args.min_subs):
        return False
    if args.max_subs is not None and (subs is None or subs > args.max_subs):
        return False
    if (_int(stats.get("videoCount")) or 0) < args.min_videos:
        return False
    if args.country:
        country = ch.get("snippet", {}).get("country") or ch.get("brandingSettings", {}).get("channel", {}).get("country")
        if (country or "").upper() not in args.country:
            return False
    return True


# ---------------------------------------------------------------- stage 1: profile

def profile(ch: dict, yt: YouTube, args) -> dict | None:
    """Recent uploads + their stats. None if the channel hasn't posted recently enough. ~2 quota units."""
    snippet, stats = ch.get("snippet", {}), ch.get("statistics", {})
    uploads_id = ch.get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads", "")
    recent = yt.recent_uploads(uploads_id, n=10)
    dates = sorted((d for d in (_iso(v.get("publishedAt", "")) for v in recent) if d), reverse=True)
    if args.active_days:
        cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=args.active_days)
        if not dates or dates[0] < cutoff:
            return None

    vid_ids = [v.get("resourceId", {}).get("videoId") for v in recent if v.get("resourceId", {}).get("videoId")]
    vids = yt.videos(vid_ids) if vid_ids else []
    now = dt.datetime.now(dt.timezone.utc)
    settled = [v for v in vids if (d := _iso(v.get("snippet", {}).get("publishedAt", ""))) and (now - d).days >= 2] or vids
    views = [_int(v.get("statistics", {}).get("viewCount")) or 0 for v in settled]
    eng = [((_int(v["statistics"].get("likeCount")) or 0) + (_int(v["statistics"].get("commentCount")) or 0))
           / max(1, _int(v["statistics"].get("viewCount")) or 0) for v in settled if v.get("statistics")]
    durations = [parse_duration(v.get("contentDetails", {}).get("duration", "")) for v in vids]
    subs = None if stats.get("hiddenSubscriberCount") else _int(stats.get("subscriberCount"))
    median_views = int(statistics.median(views)) if views else None
    per_week = None
    if len(dates) >= 2:
        span_days = max(1.0, (dates[0] - dates[-1]).total_seconds() / 86400)
        per_week = round((len(dates) - 1) / span_days * 7, 1)

    description = snippet.get("description", "")
    video_texts = [v.get("description", "") for v in recent]
    urls = find_urls(description) + [u for t in video_texts for u in find_urls(t)]
    websites, socials = classify_links(urls)
    latest = recent[0] if recent else {}
    latest_id = latest.get("resourceId", {}).get("videoId", "")
    return {
        "ch": ch, "recent": recent, "description": description, "video_texts": video_texts,
        "urls": urls, "websites": websites, "socials": socials,
        "offers": detect_offers(urls, [description] + video_texts),
        "last_upload": dates[0].strftime("%Y-%m-%d") if dates else "",
        "subs": subs, "median_views": median_views,
        "engagement": round(statistics.median(eng) * 100, 1) if eng else None,
        "per_week": per_week,
        "short_share": round(sum(1 for d in durations if 0 < d <= 180) / len(durations) * 100) if durations else None,
        "views_per_sub": round(median_views / subs, 2) if median_views is not None and subs else None,
        "latest_video": f"{latest.get('title', '')} | https://www.youtube.com/watch?v={latest_id}" if latest_id else "",
    }


def for_ai(p: dict) -> dict:
    """Compact, factual view of a channel for the judge."""
    sn = p["ch"].get("snippet", {})
    return {
        "channel_id": p["ch"]["id"], "title": sn.get("title", ""), "handle": sn.get("customUrl", ""),
        "country": sn.get("country", ""), "subscribers": p["subs"],
        "videos_total": _int(p["ch"].get("statistics", {}).get("videoCount")),
        "channel_created": (sn.get("publishedAt") or "")[:10],
        "description": p["description"][:1500],
        "recent_video_titles": [v.get("title", "") for v in p["recent"]],
        "latest_video_description": (p["video_texts"][0] if p["video_texts"] else "")[:800],
        "median_recent_views": p["median_views"], "uploads_per_week": p["per_week"],
        "short_form_percent": p["short_share"],
        "link_domains": sorted({domain_of(u) for u in p["urls"]})[:20],
        "detected_offers": p["offers"],
    }


def keyword_fit(p: dict, words: list[str]) -> bool:
    """No-AI fallback: at least one meaningful word of the brief appears in the channel's own text."""
    if not words:
        return True
    blob = " ".join([p["ch"]["snippet"].get("title", ""), p["description"]] + [v.get("title", "") for v in p["recent"]]).lower()
    return any(w in blob for w in words)


# ---------------------------------------------------------------- stage 2: contact

def find_contact(p: dict, crawler: SiteCrawler | None, args, suppress: set[str]) -> tuple[list[str], str]:
    emails, source = find_emails(p["description"]), "channel description"
    if not emails:
        for v in p["recent"]:
            emails = find_emails(v.get("description", ""))
            if emails:
                source = f"video description: https://www.youtube.com/watch?v={v.get('resourceId', {}).get('videoId', '')}"
                break
    if not emails and crawler:
        for site in p["websites"][: args.max_sites]:
            emails, page = crawler.find_emails(site)
            if emails:
                source = f"website: {page}"
                break
    emails = rank_emails([e for e in emails if not _suppressed(e, suppress)], [domain_of(w) for w in p["websites"]])
    return emails, (source if emails else "")


def make_row(p: dict, emails: list[str], source: str, query: str, judged: dict | None) -> dict:
    ch, sn, st = p["ch"], p["ch"].get("snippet", {}), p["ch"].get("statistics", {})
    cid = ch["id"]
    j = judged or {}
    fmt = lambda v, suffix="": "" if v is None else f"{v}{suffix}"
    return {
        "channel_id": cid, "channel_title": sn.get("title", ""),
        "channel_url": f"https://www.youtube.com/channel/{cid}", "handle": sn.get("customUrl", ""),
        "subscribers": "" if st.get("hiddenSubscriberCount") else st.get("subscriberCount", ""),
        "total_views": st.get("viewCount", ""), "video_count": st.get("videoCount", ""),
        "country": sn.get("country", ""), "last_upload": p["last_upload"], "niche_query": query,
        "best_email": emails[0] if emails else "", "all_emails": "; ".join(emails), "email_source": source,
        "websites": " ".join(p["websites"][:5]),
        "socials": " ".join(f"{k}:{v}" for k, v in p["socials"].items()),
        "description_snippet": " ".join(p["description"].split())[:300],
        "found_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d"),
        "fit_score": fmt(j.get("fit_score")), "fit_reason": j.get("fit_reason", ""),
        "summary": j.get("summary", ""), "audience": j.get("audience", ""),
        "offers": j.get("offers") or ", ".join(p["offers"]), "pitch_angle": j.get("pitch_angle", ""),
        "median_views": fmt(p["median_views"]), "engagement_rate": fmt(p["engagement"], "%"),
        "uploads_per_week": fmt(p["per_week"]), "short_form_share": fmt(p["short_share"], "%"),
        "views_per_sub": fmt(p["views_per_sub"]), "channel_created": (sn.get("publishedAt") or "")[:10],
        "latest_video": p["latest_video"],
        "youtube_about_url": f"https://www.youtube.com/channel/{cid}/about",
    }


# ---------------------------------------------------------------- the run

class _Done(Exception):
    pass


_STOP = set("a an and or the of in on for to with who that are is be at by from as their they them it its "
            "not no any all more less than about into over under per k subs subscribers channel channels "
            "youtube youtuber youtubers creator creators video videos people want looking".split())


def run(args, yt: YouTube, crawler: SiteCrawler | None, log=print, on_row=None, should_stop=None,
        ai=None, stats: dict | None = None, on_plan=None) -> int:
    """Search until args.max_channels matching leads are written, results run out, quota ends or should_stop().

    on_row(row) is called for each lead written. `stats` (a dict) is updated live with counters.
    """
    stats = stats if stats is not None else {}
    stats.update(screened=0, filtered=0, not_fit=0, no_email=0, written=0, with_email=0, queries=[], ai_calls=0)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    done = _prepare_output(out)
    suppress = _load_suppression(args.suppress)
    describe = (args.describe or "").strip()
    offer = (args.offer or "").strip()

    queries: list[str] = list(args.queries or [])
    if ai and describe:
        log("Reading your description and planning searches…")
        plan = ai.plan(describe, offer, avoid=queries)
        queries = list(dict.fromkeys(queries + plan["queries"]))
        # Fill filters the user left blank with what the description implies.
        if args.min_subs is None and plan.get("min_subs") is not None:
            args.min_subs = plan["min_subs"]
        if args.max_subs is None and plan.get("max_subs") is not None:
            args.max_subs = plan["max_subs"]
        if not args.country and plan.get("countries"):
            args.country = set(plan["countries"])
        if not args.language and plan.get("language"):
            args.language = plan["language"]
        if args.active_days_auto and plan.get("active_days"):
            args.active_days = plan["active_days"]
        stats["plan"] = {"ideal_lead": plan.get("ideal_lead", ""), "min_subs": args.min_subs, "max_subs": args.max_subs,
                         "country": sorted(args.country or []), "language": args.language, "active_days": args.active_days}
        if on_plan:
            on_plan(stats["plan"])
    elif describe and not queries:
        lines = [l.strip(" -•") for l in describe.splitlines() if l.strip()]
        queries = lines if all(len(l) <= 60 for l in lines) else [" ".join(describe.split()[:8])]
    if not queries:
        raise ValueError("Describe the leads you want, or give at least one search term.")
    keywords = [w for w in re.findall(r"[a-z][a-z'-]{3,}", describe.lower()) if w not in _STOP][:25] if describe and not ai else []

    published_after = None
    if args.via == "videos" and args.active_days:
        published_after = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=args.active_days)).strftime("%Y-%m-%dT%H:%M:%SZ")

    new_file = not out.exists() or out.stat().st_size == 0
    used: list[str] = []
    accepted_titles: list[str] = []
    rounds = 0
    with out.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
        if new_file:
            writer.writeheader()

        def handle(cands: list[dict], query: str) -> None:
            judged: dict[str, dict] = {}
            if ai and describe:
                for i in range(0, len(cands), JUDGE_BATCH):
                    if should_stop and should_stop():
                        raise _Done
                    chunk = cands[i : i + JUDGE_BATCH]
                    log(f"Checking {len(chunk)} channels against your description…")
                    judged.update(ai.judge(describe, offer, [for_ai(p) for p in chunk]))
                    stats["ai_calls"] = ai.calls
            for p in cands:
                if should_stop and should_stop():
                    raise _Done
                cid = p["ch"]["id"]
                j = judged.get(cid)
                if ai and describe:
                    if not j or j.get("fit_score", 0) < args.min_fit:
                        stats["not_fit"] += 1
                        continue
                elif not keyword_fit(p, keywords):
                    stats["not_fit"] += 1
                    continue
                log(f"Looking for {p['ch']['snippet'].get('title', '')[:40]}'s email…")
                emails, source = find_contact(p, crawler, args, suppress)
                if args.require_email and not emails:
                    stats["no_email"] += 1
                    continue
                row = make_row(p, emails, source, query, j)
                writer.writerow(row)
                f.flush()
                stats["written"] += 1
                stats["with_email"] += bool(emails)
                accepted_titles.append(row["channel_title"])
                if on_row:
                    on_row(row)
                log(f"+ {row['channel_title'][:40]}  {row['best_email'] or '(no public email)'}")
                if stats["written"] >= args.max_channels:
                    raise _Done

        try:
            while True:
                while queries:
                    query = queries.pop(0)
                    used.append(query)
                    stats["queries"] = list(used)
                    log(f"Searching YouTube: “{query}”")
                    for batch in yt.search_channel_ids(query, via=args.via, region=args.region, language=args.language,
                                                       published_after=published_after, max_pages=args.max_search_pages):
                        if should_stop and should_stop():
                            raise _Done
                        batch = [c for c in batch if c not in done]
                        if not batch:
                            continue
                        cands = []
                        try:
                            for ch in yt.channels(batch):
                                stats["screened"] += 1
                                if not passes_filters(ch, args):
                                    done.add(ch["id"])
                                    stats["filtered"] += 1
                                    continue
                                p = profile(ch, yt, args)
                                done.add(ch["id"])
                                if p is None:
                                    stats["filtered"] += 1
                                    continue
                                cands.append(p)
                        except QuotaExceeded:
                            handle(cands, query)  # keep what was already checked, then stop
                            raise
                        handle(cands, query)
                if not (ai and describe) or rounds >= MAX_PLAN_ROUNDS:
                    break
                rounds += 1
                log("Searches used up. Asking for new search angles to find more…")
                more = [q for q in ai.plan(describe, offer, avoid=used, found=accepted_titles)["queries"] if q not in used]
                stats["ai_calls"] = ai.calls
                if not more:
                    break
                queries = more
        except _Done:
            if should_stop and should_stop():
                log("Stopped by you.")
        except QuotaExceeded as e:
            stats["quota_exhausted"] = True
            log(f"YouTube API quota used up for today ({e}). Results so far are saved; it resets at midnight Pacific.")

    log(f"Done. {stats['written']} new leads saved ({stats['with_email']} with an email). "
        f"Screened {stats['screened']} channels; {stats['filtered']} outside your filters, "
        f"{stats['not_fit']} not a fit, {stats['no_email']} fits without a public email. "
        f"YouTube quota used: ~{yt.units_used} units.")
    return stats["written"]


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="leadfinder", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("queries", nargs="*", help="Optional search terms, e.g. 'real estate investing' 'house flipping'")
    p.add_argument("--describe", help="Plain-English description of the leads you want (uses AI matching if set up)")
    p.add_argument("--offer", help="What you sell, to tailor the pitch notes")
    p.add_argument("--no-ai", action="store_true", help="Don't use Claude even if a key is set")
    p.add_argument("--min-fit", type=int, default=70, help="Minimum AI fit score 0-100 to keep a lead (default 70)")
    p.add_argument("--out", default="leads/leads.csv", help="CSV to append to. Channels already in it are skipped.")
    p.add_argument("--max-channels", type=int, default=50, help="Stop after this many new leads (default 50)")
    p.add_argument("--min-subs", type=int, help="Minimum subscribers")
    p.add_argument("--max-subs", type=int, help="Maximum subscribers")
    p.add_argument("--min-videos", type=int, default=3, help="Minimum uploaded videos (default 3)")
    p.add_argument("--active-days", type=int, default=None, help="Must have uploaded within N days (0 = any; default 90)")
    p.add_argument("--country", type=lambda s: {c.strip().upper() for c in s.split(",") if c.strip()},
                   help="Comma-separated channel countries to keep, e.g. US,CA,GB")
    p.add_argument("--region", help="Bias search to a region code, e.g. US")
    p.add_argument("--language", help="Bias search to a language, e.g. en")
    p.add_argument("--via", choices=["videos", "channels"], default="videos",
                   help="Search recent videos (finds active, smaller creators; default) or channels directly")
    p.add_argument("--max-search-pages", type=int, default=10,
                   help="Pages per search term, 50 results and 100 quota units each (YouTube stops at ~10)")
    p.add_argument("--no-website", action="store_true", help="Don't visit creators' linked websites")
    p.add_argument("--max-sites", type=int, default=3, help="Linked sites to check per channel (default 3)")
    p.add_argument("--require-email", action="store_true", help="Only keep channels where an email was found")
    p.add_argument("--suppress", help="File of emails or @domains to never output (unsubscribes, opt-outs)")
    p.add_argument("--api-key", help="YouTube Data API key (or set YOUTUBE_API_KEY)")
    return p


def finalize_args(args) -> argparse.Namespace:
    args.active_days_auto = args.active_days is None
    if args.active_days is None:
        args.active_days = 90
    args.max_search_pages = max(1, min(args.max_search_pages, 10))
    return args


def main(argv: list[str] | None = None) -> int:
    root = Path(__file__).resolve().parent.parent
    for env in (Path(".env.local"), root / ".env.local", root / ".env"):
        _load_env_file(env)
    args = finalize_args(build_parser().parse_args(argv))
    if not args.queries and not args.describe:
        print("Give search terms or --describe \"...\".", file=sys.stderr)
        return 2
    key = args.api_key or os.environ.get("YOUTUBE_API_KEY", "")
    if not key:
        print("Set YOUTUBE_API_KEY (in .env.local or your shell) or pass --api-key.", file=sys.stderr)
        return 2
    ai = None
    if args.describe and not args.no_ai:
        from . import ai as ai_mod
        ok, why = ai_mod.available()
        if ok:
            ai = ai_mod.AI()
        else:
            print(f"Note: AI matching is off ({why}) Falling back to keyword matching.", file=sys.stderr)
    crawler = None if args.no_website else SiteCrawler()
    try:
        run(args, YouTube(key), crawler, ai=ai)
    except YouTubeError as e:
        print(f"YouTube API error: {e}", file=sys.stderr)
        return 1
    except Exception as e:  # AIError etc.
        print(f"Error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nStopped. Everything found so far is saved.", file=sys.stderr)
        return 130
    return 0
