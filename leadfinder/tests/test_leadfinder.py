import csv
import datetime as dt
import tempfile
import unittest
import urllib.parse
from pathlib import Path

from leadfinder.cli import COLUMNS, build_parser, finalize_args, run
from leadfinder.extract import (classify_links, detect_offers, find_emails, find_emails_in_html, find_urls,
                                rank_emails, registrable_domain)
from leadfinder.website import SiteCrawler
from leadfinder.youtube import QuotaExceeded, YouTube

NOW = dt.datetime.now(dt.timezone.utc)
RECENT = (NOW - dt.timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
OLD = "2019-01-01T00:00:00Z"
quiet = lambda *_: None


def args_for(*argv):
    return finalize_args(build_parser().parse_args(list(argv)))


class ExtractTests(unittest.TestCase):
    def test_plain_and_obfuscated(self):
        text = """Business inquiries: Jane.Doe+yt@GymBrand.co
        or collabs [at] gymbrand [dot] com, also team(at)gymbrand(dot)io
        and hello at lifting dot co dot uk. Look at this dot com style sentence.
        logo@2x.png you@example.com 2113cfd1-d524-4284-ba60-55bb17803d01_2c1e@unq.gbl.spaces"""
        self.assertEqual(
            find_emails(text),
            ["jane.doe+yt@gymbrand.co", "collabs@gymbrand.com", "team@gymbrand.io", "hello@lifting.co.uk"],
        )

    def test_escaped_and_platform_addresses(self):
        # The two wrong results from a real run: a JSON-escaped Skool page and an Amazon page.
        self.assertEqual(find_emails(r'{"t":">help@skool.com"} api-services-support@amazon.com'), [])
        self.assertEqual(find_emails(r'">ross@solohouseflipper.com<"'), ["ross@solohouseflipper.com"])
        self.assertEqual(find_emails("u003ehello@me.com"), ["hello@me.com"])

    def test_html_mailto_and_cloudflare(self):
        key = 0x42
        cf = f"{key:02x}" + "".join(f"{ord(c) ^ key:02x}" for c in "a@b.co")
        html = f'<a href="mailto:Hi%40Studio.com?subject=x">mail</a><span data-cfemail="{cf}"></span>'
        self.assertEqual(sorted(find_emails_in_html(html)), ["a@b.co", "hi@studio.com"])

    def test_links(self):
        urls = find_urls("Site: www.mysite.com. IG https://instagram.com/me https://linktr.ee/me "
                         "meet https://teams.microsoft.com/l/abc gear https://amzn.to/x https://mysite.com/shop "
                         "https://shop.mysite.com/a https://youtu.be/abc")
        sites, socials = classify_links(urls)
        self.assertEqual(sites, ["https://www.mysite.com", "https://linktr.ee/me"])  # one entry per site
        self.assertEqual(socials, {"instagram": "https://instagram.com/me"})

    def test_domains_and_offers(self):
        self.assertEqual(registrable_domain("shop.example.co.uk"), "example.co.uk")
        self.assertEqual(registrable_domain("https://www.solohouseflipper.com/x"), "solohouseflipper.com")
        self.assertEqual(detect_offers(["https://www.skool.com/war-room"], ["Book a call with me"]),
                         ["paid community (Skool)", "coaching/calls"])

    def test_rank(self):
        self.assertEqual(rank_emails(["support@x.com", "joe@gmail.com", "business@mysite.com"], ["mysite.com"])[0],
                         "business@mysite.com")


def fake_web(pages: dict, redirects: dict | None = None):
    redirects = redirects or {}

    def fetch(url):
        final = redirects.get(url, url)
        for candidate in (final, final.rstrip("/"), final.rstrip("/") + "/"):
            if candidate in pages:
                return final, pages[candidate]
        return None
    return fetch


class CrawlerTests(unittest.TestCase):
    def test_link_redirecting_to_platform_falls_back_to_own_site(self):
        pages = {
            "https://www.skool.com/war-room": r'<script>{"x":">help@skool.com"}</script>',
            "https://solohouseflipper.com/": '<a href="/contact">Get in touch</a> <a href="https://skool.com/x">Join</a>',
            "https://solohouseflipper.com/contact": "<p>Email ross@solohouseflipper.com</p>",
        }
        crawler = SiteCrawler(fetch=fake_web(pages, {"https://solohouseflipper.com/skool-ytb": "https://www.skool.com/war-room"}), delay=0)
        emails, page = crawler.find_emails("https://solohouseflipper.com/skool-ytb")
        self.assertEqual(emails, ["ross@solohouseflipper.com"])
        self.assertEqual(page, "https://solohouseflipper.com/contact")

    def test_guessed_contact_page_and_robots(self):
        pages = {
            "https://site.com/robots.txt": "User-agent: *\nDisallow: /contact\n",
            "https://site.com/": "<p>Home</p>",
            "https://site.com/contact": "<p>a@site.com</p>",   # disallowed by robots
            "https://site.com/about": "<p>Write to me: me@gmail.com</p>",
        }
        crawler = SiteCrawler(fetch=fake_web(pages), delay=0)
        self.assertEqual(crawler.find_emails("https://site.com"), (["me@gmail.com"], "https://site.com/about"))

    def test_shortener_to_amazon_is_ignored(self):
        pages = {"https://www.amazon.com/shop/x": "contact api-services-support@amazon.com seller@brand.com"}
        crawler = SiteCrawler(fetch=fake_web(pages, {"https://bit.ly/x": "https://www.amazon.com/shop/x"}), delay=0)
        self.assertEqual(crawler.find_emails("https://bit.ly/x"), ([], ""))


class FakeYouTubeAPI:
    """Serves search/channels/playlistItems/videos from dicts. `search` maps query -> channel IDs."""

    def __init__(self, channels, uploads, search=None, quota_after=None):
        self.channels, self.uploads, self.search = channels, uploads, search
        self.calls, self.quota_after = 0, quota_after

    def __call__(self, url):
        self.calls += 1
        if self.quota_after is not None and self.calls > self.quota_after:
            raise QuotaExceeded("quota")
        parsed = urllib.parse.urlparse(url)
        q = dict(urllib.parse.parse_qsl(parsed.query))
        endpoint = parsed.path.rsplit("/", 1)[-1]
        if endpoint == "search":
            ids = self.search.get(q["q"], []) if self.search is not None else list(self.channels)
            return {"items": [{"snippet": {"channelId": cid}} for cid in ids]}
        if endpoint == "channels":
            return {"items": [self.channels[c] for c in q["id"].split(",")]}
        if endpoint == "playlistItems":
            return {"items": [{"snippet": s} for s in self.uploads.get(q["playlistId"], [])]}
        if endpoint == "videos":
            return {"items": [{"id": v, "snippet": {"publishedAt": RECENT},
                               "statistics": {"viewCount": "1000", "likeCount": "40", "commentCount": "10"},
                               "contentDetails": {"duration": "PT8M"}} for v in q["id"].split(",")]}
        raise AssertionError(endpoint)


def _channel(cid, subs, desc, title=None):
    return {
        "id": cid,
        "snippet": {"title": title or f"Channel {cid}", "description": desc, "customUrl": f"@{cid.lower()}",
                    "country": "US", "publishedAt": "2020-01-01T00:00:00Z"},
        "statistics": {"subscriberCount": str(subs), "viewCount": "100000", "videoCount": "20"},
        "contentDetails": {"relatedPlaylists": {"uploads": "UU" + cid}},
    }


def _upload(desc="", when=RECENT, vid="v1", title="A video"):
    return {"publishedAt": when, "description": desc, "title": title, "resourceId": {"videoId": vid}}


class FakeAI:
    def __init__(self, scores, plans):
        self.scores, self.plans, self.calls, self.planned = scores, list(plans), 0, []

    def plan(self, description, offer="", avoid=None, found=None):
        self.calls += 1
        self.planned.append(list(avoid or []))
        q = self.plans.pop(0) if self.plans else []
        return {"ideal_lead": "x", "queries": q, "min_subs": 1000, "max_subs": None, "countries": [],
                "language": None, "active_days": None}

    def judge(self, description, offer, channels):
        self.calls += 1
        return {c["channel_id"]: {"channel_id": c["channel_id"], "fit_score": self.scores.get(c["channel_id"], 0),
                                  "fit_reason": "because", "summary": f"About {c['title']}.", "audience": "investors",
                                  "offers": "coaching", "pitch_angle": "angle"} for c in channels}


class PipelineTests(unittest.TestCase):
    def test_keyword_mode_end_to_end(self):
        channels = {
            "A": _channel("A", 12000, "Biz: a@brand-a.com"),
            "B": _channel("B", 30000, "Just vibes"),
            "C": _channel("C", 40000, "More at https://creator-c.com"),
            "D": _channel("D", 9_000_000, "too big d@d.com"),
            "E": _channel("E", 20000, "inactive e@e.com"),
        }
        uploads = {
            "UUA": [_upload()], "UUB": [_upload("Sponsorships: deals@bmedia.io", vid="vid1")],
            "UUC": [_upload("new video")], "UUD": [_upload()], "UUE": [_upload(when=OLD)],
        }
        pages = {"https://creator-c.com/": '<a href="/contact-us">Contact</a>',
                 "https://creator-c.com/contact-us": "<p>Email: work [at] creator-c [dot] com</p>"}
        crawler = SiteCrawler(fetch=fake_web(pages), delay=0)
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "leads.csv"
            args = args_for("fitness", "--out", str(out), "--max-subs", "1000000")
            n = run(args, YouTube("k", fetch_json=FakeYouTubeAPI(channels, uploads)), crawler, log=quiet)
            with out.open() as f:
                rows = {r["channel_id"]: r for r in csv.DictReader(f)}
            self.assertEqual(n, 3)
            self.assertEqual(set(rows), {"A", "B", "C"})
            self.assertEqual(rows["A"]["best_email"], "a@brand-a.com")
            self.assertIn("watch?v=vid1", rows["B"]["email_source"])
            self.assertEqual(rows["C"]["best_email"], "work@creator-c.com")
            self.assertEqual(rows["A"]["median_views"], "1000")
            self.assertEqual(rows["A"]["engagement_rate"], "5.0%")
            # Second run skips channels already in the file.
            self.assertEqual(run(args, YouTube("k", fetch_json=FakeYouTubeAPI(channels, uploads)), crawler, log=quiet), 0)

    def test_ai_mode_filters_by_fit_and_keeps_searching_until_target(self):
        channels = {c: _channel(c, 5000, f"contact {c.lower()}@mail{c.lower()}.com") for c in "ABCDEF"}
        uploads = {"UU" + c: [_upload()] for c in "ABCDEF"}
        search = {"q1": ["A", "B"], "q2": ["C"], "q3": ["D", "E", "F"]}
        ai = FakeAI(scores={"A": 90, "B": 40, "C": 75, "D": 88, "E": 95, "F": 91}, plans=[["q1", "q2"], ["q3"]])
        stats = {}
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "leads.csv"
            args = args_for("--describe", "solo house flippers", "--out", str(out), "--max-channels", "4", "--no-website")
            n = run(args, YouTube("k", fetch_json=FakeYouTubeAPI(channels, uploads, search)), None,
                    log=quiet, ai=ai, stats=stats)
            with out.open() as f:
                rows = list(csv.DictReader(f))
        self.assertEqual(n, 4)
        self.assertEqual([r["channel_id"] for r in rows], ["A", "C", "D", "E"])  # B rejected (40), stops at 4
        self.assertEqual(stats["not_fit"], 1)
        self.assertEqual(ai.planned[1], ["q1", "q2"])        # re-planned with used queries to avoid
        self.assertEqual(rows[0]["summary"], "About Channel A.")
        self.assertEqual(rows[0]["fit_score"], "90")
        self.assertEqual(args.min_subs, 1000)                # filled from the description

    def test_quota_exhaustion_keeps_results(self):
        channels = {"A": _channel("A", 1, "x@a.com"), "B": _channel("B", 1, "y@b.com")}
        uploads = {"UUA": [_upload()], "UUB": [_upload()]}
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "leads.csv"
            args = args_for("q", "--out", str(out), "--no-website", "--min-videos", "0")
            # search, channels, A(playlist, videos), B(playlist) -> quota
            n = run(args, YouTube("k", fetch_json=FakeYouTubeAPI(channels, uploads, quota_after=5)), None, log=quiet)
            self.assertEqual(n, 1)  # A was fully checked before the quota ran out, so it's kept
            with out.open() as f:
                self.assertEqual([r["channel_id"] for r in csv.DictReader(f)], ["A"])

    def test_suppression_and_old_csv_upgrade(self):
        channels = {"A": _channel("A", 1, "x@agency.com"), "B": _channel("B", 1, "ok@b.com")}
        uploads = {"UUA": [_upload()], "UUB": [_upload()]}
        with tempfile.TemporaryDirectory() as d:
            sup = Path(d) / "suppress.txt"
            sup.write_text("@agency.com\n")
            out = Path(d) / "leads.csv"
            out.write_text("channel_id,channel_title,best_email\nOLD,Old one,old@x.com\n")  # pre-upgrade list
            args = args_for("q", "--out", str(out), "--suppress", str(sup), "--require-email", "--min-videos", "0")
            self.assertEqual(run(args, YouTube("k", fetch_json=FakeYouTubeAPI(channels, uploads)), None, log=quiet), 1)
            with out.open() as f:
                r = csv.DictReader(f)
                self.assertEqual(r.fieldnames, COLUMNS)
                self.assertEqual([x["channel_id"] for x in r], ["OLD", "B"])


if __name__ == "__main__":
    unittest.main()
