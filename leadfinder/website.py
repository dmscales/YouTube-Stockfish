"""Polite crawl of a creator's own website for a published contact email.

Fetches the page linked from YouTube plus up to a few contact/about pages on the
same host. Obeys robots.txt, sends an identifying User-Agent, caps page size,
and never submits forms.
"""

from __future__ import annotations

import re
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from typing import Callable

from .extract import LINK_IN_BIO, _matches, domain_of, find_emails_in_html

USER_AGENT = "Mozilla/5.0 (compatible; LeadFinder/0.1; +contact-page-lookup)"
MAX_BYTES = 1_500_000
CONTACT_WORDS = ("contact", "about", "collab", "work-with", "workwith", "partner", "sponsor",
                 "press", "business", "advertis", "media-kit", "mediakit", "booking", "hire")

Fetcher = Callable[[str], "tuple[str, str] | None"]  # url -> (final_url, html) or None


def default_fetch(url: str) -> tuple[str, str] | None:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html,*/*;q=0.5"})
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            ctype = resp.headers.get("Content-Type", "")
            if "html" not in ctype and "text" not in ctype:
                return None
            raw = resp.read(MAX_BYTES)
            charset = resp.headers.get_content_charset() or "utf-8"
            return resp.geturl(), raw.decode(charset, errors="replace")
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return None


class SiteCrawler:
    def __init__(self, fetch: Fetcher | None = None, respect_robots: bool = True, delay: float = 0.5):
        self.fetch = fetch or default_fetch
        self.respect_robots = respect_robots
        self.delay = delay
        self._robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}

    def _allowed(self, url: str) -> bool:
        if not self.respect_robots:
            return True
        parts = urllib.parse.urlparse(url)
        base = f"{parts.scheme}://{parts.netloc}"
        if base not in self._robots:
            rp = urllib.robotparser.RobotFileParser()
            got = self.fetch(base + "/robots.txt")
            if got is None:
                self._robots[base] = None  # no robots.txt reachable -> allowed
            else:
                rp.parse(got[1].splitlines())
                self._robots[base] = rp
        rp = self._robots[base]
        return rp is None or rp.can_fetch(USER_AGENT, url)

    def _get(self, url: str) -> tuple[str, str] | None:
        if not self._allowed(url):
            return None
        got = self.fetch(url)
        if self.delay:
            time.sleep(self.delay)
        return got

    @staticmethod
    def contact_links(base_url: str, page: str, limit: int = 3) -> list[str]:
        host = domain_of(base_url)
        out: list[str] = []
        for m in re.finditer(r"<a\b[^>]*href=[\"']([^\"'#]+)[\"'][^>]*>(.*?)</a>", page, re.I | re.S):
            href, label = m.group(1), re.sub(r"<[^>]+>", " ", m.group(2)).lower()
            if href.lower().startswith(("mailto:", "tel:", "javascript:")):
                continue
            absolute = urllib.parse.urljoin(base_url, href)
            if domain_of(absolute) != host:
                continue
            haystack = href.lower() + " " + label
            if any(w in haystack for w in CONTACT_WORDS) and absolute not in out and absolute.rstrip("/") != base_url.rstrip("/"):
                out.append(absolute)
            if len(out) >= limit:
                break
        return out

    def find_emails(self, url: str, max_pages: int = 4) -> tuple[list[str], str]:
        """Return (emails, page_url_where_found). Stops at the first page that has one."""
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        got = self._get(url)
        if not got:
            return [], ""
        final_url, page = got
        emails = find_emails_in_html(page)
        if emails:
            return emails, final_url
        if _matches(domain_of(final_url), LINK_IN_BIO):
            return [], ""  # link-in-bio pages are a single page
        for link in self.contact_links(final_url, page, limit=max_pages - 1):
            got = self._get(link)
            if not got:
                continue
            emails = find_emails_in_html(got[1])
            if emails:
                return emails, got[0]
        return [], ""
