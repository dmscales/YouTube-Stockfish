import datetime as dt
import tempfile
import unittest
import urllib.parse
from pathlib import Path
import csv

from leadfinder.cli import build_parser, run
from leadfinder.extract import classify_links, find_emails, find_emails_in_html, find_urls, rank_emails
from leadfinder.website import SiteCrawler
from leadfinder.youtube import QuotaExceeded, YouTube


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

    def test_html_mailto_and_cloudflare(self):
        # cfemail for "a@b.co" with key 0x42
        key = 0x42
        cf = f"{key:02x}" + "".join(f"{ord(c) ^ key:02x}" for c in "a@b.co")
        html = f'<a href="mailto:Hi%40Studio.com?subject=x">mail</a><span data-cfemail="{cf}"></span>'
        self.assertEqual(sorted(find_emails_in_html(html)), ["a@b.co", "hi@studio.com"])

    def test_links(self):
        urls = find_urls("Site: www.mysite.com. IG https://instagram.com/me https://linktr.ee/me "
                         "meet https://teams.microsoft.com/l/abc gear https://amzn.to/x https://mysite.com/shop https://youtu.be/abc")
        sites, socials = classify_links(urls)
        self.assertEqual(sites, ["https://www.mysite.com", "https://linktr.ee/me"])
        self.assertEqual(socials, {"instagram": "https://instagram.com/me"})

    def test_rank(self):
        self.assertEqual(rank_emails(["support@x.com", "joe@gmail.com", "business@mysite.com"], ["mysite.com"])[0],
                         "business@mysite.com")


class FakeYouTubeAPI:
    def __init__(self, channels, uploads, quota_after=None):
        self.channels, self.uploads, self.calls, self.quota_after = channels, uploads, 0, quota_after

    def __call__(self, url):
        self.calls += 1
        if self.quota_after is not None and self.calls > self.quota_after:
            raise QuotaExceeded("quota")
        parsed = urllib.parse.urlparse(url)
        q = dict(urllib.parse.parse_qsl(parsed.query))
        endpoint = parsed.path.rsplit("/", 1)[-1]
        if endpoint == "search":
            return {"items": [{"snippet": {"channelId": cid}} for cid in self.channels]}
        if endpoint == "channels":
            return {"items": [self.channels[c] for c in q["id"].split(",")]}
        if endpoint == "playlistItems":
            return {"items": [{"snippet": s} for s in self.uploads.get(q["playlistId"], [])]}
        raise AssertionError(endpoint)


def _channel(cid, subs, desc, uploads_id):
    return {
        "id": cid,
        "snippet": {"title": f"Channel {cid}", "description": desc, "customUrl": f"@{cid.lower()}", "country": "US"},
        "statistics": {"subscriberCount": str(subs), "viewCount": "1000", "videoCount": "20"},
        "contentDetails": {"relatedPlaylists": {"uploads": uploads_id}},
    }


class PipelineTests(unittest.TestCase):
    def test_end_to_end(self):
        recent = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        old = "2019-01-01T00:00:00Z"
        channels = {
            "A": _channel("A", 12000, "Biz: a@brand-a.com", "UUA"),
            "B": _channel("B", 30000, "Just vibes", "UUB"),
            "C": _channel("C", 40000, "More at https://creator-c.com", "UUC"),
            "D": _channel("D", 9_000_000, "too big d@d.com", "UUD"),
            "E": _channel("E", 20000, "inactive e@e.com", "UUE"),
        }
        uploads = {
            "UUA": [{"publishedAt": recent, "description": ""}],
            "UUB": [{"publishedAt": recent, "description": "Sponsorships: deals@bmedia.io",
                     "resourceId": {"videoId": "vid1"}}],
            "UUC": [{"publishedAt": recent, "description": "new video"}],
            "UUD": [{"publishedAt": recent, "description": ""}],
            "UUE": [{"publishedAt": old, "description": ""}],
        }
        pages = {
            "https://creator-c.com/robots.txt": "User-agent: *\nDisallow: /private\n",
            "https://creator-c.com": '<a href="/contact-us">Contact</a><a href="/private/x">contact</a>',
            "https://creator-c.com/contact-us": "<p>Email: work [at] creator-c [dot] com</p>",
        }
        crawler = SiteCrawler(fetch=lambda u: (u, pages[u]) if u in pages else None, delay=0)
        yt = YouTube("k", fetch_json=FakeYouTubeAPI(channels, uploads))

        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "leads.csv"
            args = build_parser().parse_args(["fitness", "--out", str(out), "--max-subs", "1000000"])
            n = run(args, yt, crawler, log=lambda *_: None)
            rows = {r["channel_id"]: r for r in csv.DictReader(out.open())}
            self.assertEqual(n, 3)
            self.assertEqual(set(rows), {"A", "B", "C"})
            self.assertEqual(rows["A"]["best_email"], "a@brand-a.com")
            self.assertEqual(rows["B"]["best_email"], "deals@bmedia.io")
            self.assertIn("watch?v=vid1", rows["B"]["email_source"])
            self.assertEqual(rows["C"]["best_email"], "work@creator-c.com")
            self.assertEqual(rows["C"]["email_source"], "website: https://creator-c.com/contact-us")

            # Second run skips channels already in the file.
            self.assertEqual(run(args, YouTube("k", fetch_json=FakeYouTubeAPI(channels, uploads)), crawler,
                                 log=lambda *_: None), 0)

    def test_quota_exhaustion_keeps_results(self):
        recent = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        channels = {"A": _channel("A", 1, "x@a.com", "UUA"), "B": _channel("B", 1, "y@b.com", "UUB")}
        uploads = {"UUA": [{"publishedAt": recent}], "UUB": [{"publishedAt": recent}]}
        yt = YouTube("k", fetch_json=FakeYouTubeAPI(channels, uploads, quota_after=3))
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "leads.csv"
            args = build_parser().parse_args(["q", "--out", str(out), "--no-website"])
            self.assertEqual(run(args, yt, None, log=lambda *_: None), 1)
            self.assertEqual(len(list(csv.DictReader(out.open()))), 1)

    def test_suppression(self):
        recent = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        channels = {"A": _channel("A", 1, "x@agency.com", "UUA")}
        uploads = {"UUA": [{"publishedAt": recent}]}
        with tempfile.TemporaryDirectory() as d:
            sup = Path(d) / "suppress.txt"
            sup.write_text("@agency.com\n")
            out = Path(d) / "leads.csv"
            args = build_parser().parse_args(["q", "--out", str(out), "--suppress", str(sup), "--require-email"])
            self.assertEqual(run(args, YouTube("k", fetch_json=FakeYouTubeAPI(channels, uploads)), None,
                                 log=lambda *_: None), 0)


if __name__ == "__main__":
    unittest.main()
